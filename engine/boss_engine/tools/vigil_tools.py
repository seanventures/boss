"""Operation Vigil's read-only metric tools (S5), offered to Vigil's agents through the
``vigil.read`` skill (agent_baseline.VIGIL_READ_TOOLS):

  vigil_series    one finding's series (or a signal/region/service's) around a window, from the
                  run's own folder: points, the expected band, the baseline at the same time
                  last weeks; downsampled, at most MAX_POINTS points
  vigil_requery   the same signal re-queried from the task's metric source at a finer step
                  (1 minute where it serves one) for a window of at most 6 hours

Both are READS: nothing is written to the store, the source or the database. The run must belong
to the caller's project (the org's Operations project); a run in another project is refused.
"""
from __future__ import annotations

import math
from typing import Any

from .registry import Exposure, ToolSpec

READ_TOOLS = ("vigil_series", "vigil_requery")
#: Results are SHORT ON PURPOSE (re-test of #546: a Claude root cause stopped reading a large
#: series result the runtime had offloaded to a file it could not open). At most MAX_POINTS
#: points, plus a summary (min, max, median, the window's own median), well under the agent
#: loop's offload threshold.
MAX_POINTS = 96
MAX_RESULT_CHARS = 8000
REQUERY_MAX_S = 6 * 3600

_EXPOSURE = Exposure(tags=("vigil", "observability", "metrics"),
                     surfaces=("agent_step", "chat", "mcp"),
                     search_hint="vigil metric series finding window requery finer step "
                                 "anomaly validate root cause")

_KEY_PROPS = {
    "run_id": {"type": "string", "description": "the Vigil run (vr_...)"},
    "finding_id": {"type": "string", "description": "a finding of that run; or name the series"},
    "signal": {"type": "string"}, "region": {"type": "string"}, "service": {"type": "string"},
    "start": {"type": "integer", "description": "epoch seconds"},
    "end": {"type": "integer", "description": "epoch seconds"},
}
_SERIES = {"type": "object", "properties": {**_KEY_PROPS,
                                            "pad_s": {"type": "integer", "minimum": 0,
                                                      "maximum": 86400}},
           "required": ["run_id"], "additionalProperties": False}
_REQUERY = {"type": "object", "properties": {**_KEY_PROPS,
                                             "step_s": {"type": "integer", "minimum": 15,
                                                        "maximum": 3600}},
            "required": ["run_id"], "additionalProperties": False}


def _num(x: Any) -> Any:
    try:
        f = float(x)
    except (TypeError, ValueError):
        return None
    return round(f, 6) if math.isfinite(f) else None


def summary_of(t: Any, v: Any, start: int, end: int) -> dict[str, Any]:
    import numpy as np

    v = np.asarray(v, dtype=float)
    t = np.asarray(t)
    ok = ~np.isnan(v)
    inside = ok & (t >= start) & (t < end)
    outside = ok & ~((t >= start) & (t < end))

    def med(m: Any) -> Any:
        return _num(np.median(v[m])) if m.any() else None

    return {"points": int(len(v)), "missing": int((~ok).sum()),
            "min": _num(np.min(v[ok])) if ok.any() else None,
            "max": _num(np.max(v[ok])) if ok.any() else None,
            "median_in_window": med(inside), "median_around": med(outside)}


def _capped(out: dict[str, Any]) -> dict[str, Any]:
    """Halve the points until the result fits MAX_RESULT_CHARS (the summary always stays)."""
    import json as _json

    while len(_json.dumps(out, default=str)) > MAX_RESULT_CHARS and len(out.get("t") or []) > 8:
        for k in ("t", "v", "band_lo", "band_hi"):
            if isinstance(out.get(k), list):
                out[k] = out[k][::2]
        out["thinned"] = True
    return out


def _thin(t: Any, v: Any) -> tuple[list, list]:
    n = len(t)
    stride = max(1, math.ceil(n / MAX_POINTS))
    return ([int(x) for x in t[::stride]], [_num(x) for x in v[::stride]])


def _open(ctx: Any, project_id: str, run_id: str):
    """(connection-free) the run's folder and scope, refusing a run of another project."""
    from ..vigil import pipeline as pl
    from ..vigil import runs
    from ..vigil.store import RunFolder

    with ctx.begin() as c:
        row = runs.row(c, run_id)
    if row is None or str(row.get("project_id")) != str(project_id):
        raise LookupError("no such Vigil run in this project")
    store, prefix = runs.folder_of(ctx.settings, row)
    folder = RunFolder(store, prefix, run_id=row["run_id"], org_id=row["org_id"],
                       task_id=row["task_id"], period=prefix.split("/")[2],
                       created_at=row["created_at"], expires_at=row["expires_at"])
    scope = pl.read_json(folder, "scope.json") or {}
    return folder, scope


def _key_and_window(folder: Any, args: dict) -> tuple[Any, int, int, dict]:
    from ..vigil import pipeline as pl
    from ..vigil.series import SeriesKey

    if args.get("finding_id"):
        f = next((x for x in pl.read_jsonl(folder, "findings.jsonl")
                  if x["id"] == args["finding_id"]), None)
        if f is None:
            raise LookupError("no such finding in this run")
        key = SeriesKey.from_dict(f["key"])
        start = int(args.get("start") or f["start"])
        end = int(args.get("end") or f["end"])
        return key, start, end, f
    if not args.get("signal") or not args.get("region"):
        raise ValueError("name a finding_id, or a signal and a region")
    key = SeriesKey(str(args["signal"]), str(args["region"]), args.get("service") or None)
    if args.get("start") is None or args.get("end") is None:
        raise ValueError("with a signal and region, give start and end")
    return key, int(args["start"]), int(args["end"]), {}


def _series(ctx, *, project_id, actor, args):
    from ..vigil import pipeline as pl

    args = dict(args or {})
    try:
        folder, scope = _open(ctx, project_id, str(args.get("run_id") or ""))
        key, start, end, f = _key_and_window(folder, args)
    except (LookupError, ValueError) as error:
        return {"ok": False, "error": str(error)}
    pad = int(args.get("pad_s") if args.get("pad_s") is not None else 6 * 3600)
    rep, base = pl.read_region_series(folder, str(key.region))
    s = next((x for x in rep if x.key.signal == key.signal and x.key.service == key.service
              and (not key.labels or x.key.labels == key.labels)), None)
    if s is None:
        return {"ok": False, "error": "that series was not collected in this run"}
    b = next((x for x in base if x.key == s.key), None)
    m = (s.t >= start - pad) & (s.t < end + pad)
    t, v = _thin(s.t[m], s.v[m])
    out: dict[str, Any] = {"ok": True, "key": s.key.to_dict(), "step_s": s.step_s,
                           "unit": s.meta.unit, "kind": s.meta.kind, "window": [start, end],
                           "summary": summary_of(s.t[m], s.v[m], start, end), "t": t, "v": v}
    if b is not None:
        lo, hi = pl.band_for(s, b)
        lo_arr, hi_arr = (list(lo), list(hi)) if lo is not None else ([], [])
        if lo_arr:
            import numpy as np

            idx = np.nonzero(m)[0]
            stride = max(1, math.ceil(len(idx) / MAX_POINTS))
            out["band_lo"] = [_num(lo_arr[i]) for i in idx[::stride]]
            out["band_hi"] = [_num(hi_arr[i]) for i in idx[::stride]]
    if f:
        out["finding"] = {k: f.get(k) for k in ("kind", "direction", "start", "end", "observed",
                                                "expected", "severity")}
    return _capped(out)


def _requery(ctx, *, project_id, actor, args):
    from ..vigil import tasks

    args = dict(args or {})
    try:
        folder, scope = _open(ctx, project_id, str(args.get("run_id") or ""))
        key, start, end, _f = _key_and_window(folder, args)
    except (LookupError, ValueError) as error:
        return {"ok": False, "error": str(error)}
    if end - start > REQUERY_MAX_S:
        return {"ok": False, "error": f"a re-query covers at most {REQUERY_MAX_S // 3600} hours"}
    try:
        with ctx.begin() as c:
            fn = tasks.requery_for_scope(c, ctx.settings, scope)
            got = fn(key, start, end)
    except Exception as error:  # noqa: BLE001 — a source that fails says so
        return {"ok": False, "error": f"the source could not be re-queried: {str(error)[:200]}"}
    if got is None:
        return {"ok": False, "error": "the source returned nothing for that series"}
    t, v = _thin(got.t, got.v)
    return _capped({"ok": True, "key": got.key.to_dict(), "step_s": got.step_s,
                    "summary": summary_of(got.t, got.v, start, end), "t": t, "v": v})


def register_vigil_tools(reg) -> None:
    reg.register(ToolSpec(
        name="vigil_series",
        description="Read one Operation Vigil finding's series around its window from the run's "
                    "own data (or a signal/region/service with start and end): points, the "
                    "expected band, and the finding. Read-only; at most 400 points.",
        parameters=_SERIES, handler=_series, kind="read", permission="observability:read",
        exposure=_EXPOSURE))
    reg.register(ToolSpec(
        name="vigil_requery",
        description="Re-query one Operation Vigil series from the task's metric source at a "
                    "finer step (1 minute where served) for a window of at most 6 hours, to "
                    "check a finding. Read-only.",
        parameters=_REQUERY, handler=_requery, kind="read", permission="observability:read",
        exposure=_EXPOSURE))
