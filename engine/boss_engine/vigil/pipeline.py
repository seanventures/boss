"""The Vigil pipeline's work, step by step, on a run folder (DESIGN §7).

    scope ─► [ per region: collect ─► profile ─► detect ] ─► fan-in (peers, group, health)
          ─► validate ─► impact ─► render

Each function reads and writes the run's folder on the Vigil store (``store.RunFolder``) and
nothing else: metric aggregates, findings, problems, health, validation and reports are files,
never rows (THE DATA RULE, ``vigil/__init__``). The workflow capabilities (``vigil.capabilities``)
call these; tests call them directly on a local store.

Run folder layout (DESIGN §4.2):

    scope.json
    collect/<region>/<signal>.parquet             report-period 5-minute aggregates
    collect/<region>/<signal>.baseline.parquet    the baseline weeks, re-pulled every run
    coverage/<region>.json                        what was collected, gaps, push-down, failures
    findings/<region>.jsonl                       per-region findings (collect step)
    findings.jsonl                                every finding after peers (fan-in)
    problems.json  health.json                    grouped problems; health and the heatmap
    validation.jsonl  impact.json                 verdicts per finding; matched tickets
    report/v<N>.json .html .md .confluence.xml    the report, version N

The period is ``(start, end]``: the grid's points are ``start + step .. end``. The baseline is the
``baseline_weeks`` weeks before ``start``, pulled from the source on every run (nothing older
than the retention period is kept in BOSS).
"""
from __future__ import annotations

from . import runlog

import hashlib
import json
import math
import re
import time
from dataclasses import replace
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

import numpy as np

STEP_S = 300
WEEK_S = 7 * 86400
DAY_S = 86400
COLLECT_ATTEMPTS = 3          # the first try and two retries (DESIGN §3.3)
#: A query refused for now (``busy``) is tried this many times, backing off 1, 2, 4, 8, 8 s.
BUSY_ATTEMPTS = 6
SPARK_PAD_S = 6 * 3600
SPARK_POINTS = 240
DRY_RUN_SAMPLE = 3
SLOW_S = 12 * 3600            # a finding this long is a slow problem (leak, drift), grouped apart

_RATE_FN = re.compile(r"\b(rate|irate|increase)\s*\(", re.I)
_SAFE = re.compile(r"[^A-Za-z0-9._-]")


class PipelineError(RuntimeError):
    """The step cannot do its work, in words for the operator."""


# ── names and JSON ────────────────────────────────────────────────────────────────────────────

def fs_name(name: str) -> str:
    """A region or signal id as one store path part (``[A-Za-z0-9_][A-Za-z0-9._-]*``): ids that
    are not already safe get a short hash so two never collide."""
    text = str(name or "")
    clean = _SAFE.sub("_", text).strip(".") or "x"
    if clean[0] in "-.":
        clean = "_" + clean
    clean = clean.replace("..", "_")
    if clean != text:
        clean = f"{clean[:100]}_{hashlib.sha256(text.encode()).hexdigest()[:8]}"
    return clean[:120]


def dumps(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=_json_default).encode()


def _json_default(x: Any) -> Any:
    if isinstance(x, (np.integer,)):
        return int(x)
    if isinstance(x, (np.floating,)):
        f = float(x)
        return f if math.isfinite(f) else None
    if isinstance(x, np.ndarray):
        return x.tolist()
    raise TypeError(f"not JSON: {type(x).__name__}")


def read_json(folder: Any, path: str, default: Any = None) -> Any:
    from .store import NotFound, join

    try:
        return json.loads(folder.store.read(join(folder.prefix, path)))
    except NotFound:
        return default


def read_jsonl(folder: Any, path: str) -> list[dict]:
    from .store import NotFound, join

    try:
        raw = folder.store.read(join(folder.prefix, path))
    except NotFound:
        return []
    return [json.loads(line) for line in raw.decode().splitlines() if line.strip()]


def jsonl(rows: Iterable[Mapping[str, Any]]) -> bytes:
    return b"".join(dumps(r) + b"\n" for r in rows)


# ── period and concurrency ────────────────────────────────────────────────────────────────────

def period_ending(end_ts: int, length_s: int, step_s: int = STEP_S) -> tuple[int, int]:
    """The period of ``length_s`` ending at ``end_ts`` (floored to the step)."""
    end = int(end_ts) - int(end_ts) % step_s
    return end - int(length_s), end


def plan_concurrency(*, cap: int, cpu_reserve: int, rate_limit_per_s: float,
                     host: Any = None, hard_max: int = 20) -> dict[str, Any]:
    """How many regions run at once: ``min(task cap, free cores - reserve, source rate limit)``
    (DESIGN §3.3). ``host`` is ``services.build_streams.read_host()`` (cores, load per core)."""
    if host is None:
        from ..services.build_streams import read_host

        host = read_host()
    cores = float(getattr(host, "cores", 1) or 1)
    busy = float(getattr(host, "load_per_core", 0.0) or 0.0) * cores
    free = int(math.floor(max(0.0, cores - busy))) - int(cpu_reserve)
    by_rate = max(1, int(math.floor(float(rate_limit_per_s or 1))))
    limits = {"cap": int(cap), "free_cores": max(1, free), "source_rate_limit": by_rate,
              "hard_max": int(hard_max)}
    n = max(1, min(limits.values()))
    why = min(limits, key=lambda k: (limits[k], k))
    return {"n": n, "limited_by": why, "cores": round(cores, 2), "busy_cores": round(busy, 2),
            "cpu_reserve": int(cpu_reserve), **limits}


# ── scope ─────────────────────────────────────────────────────────────────────────────────────

def scope_regions(resolved: Mapping[str, Any], *, dry_run: bool = False,
                  sample: int = DRY_RUN_SAMPLE) -> list[dict[str, Any]]:
    """The regions in run order (S1's selector already ordered them by tier, then traffic). A
    dry run takes the first ``sample`` (the most important ones)."""
    regions = list(resolved.get("regions") or [])
    return regions[:max(1, int(sample))] if dry_run else regions


#: The preview's ranking pre-pass reads each region's lined signals at this coarse step.
PREVIEW_RANK_STEP_S = 900
#: ... over at most this many regions (in run order) and lined signals, so it stays cheap.
PREVIEW_RANK_MAX_REGIONS = 40
PREVIEW_RANK_MAX_SIGNALS = 10


def region_breach_score(source: Any, scope: Mapping[str, Any], region: str,
                        start: int, end: int) -> float:
    """How far a region's signals crossed their own Sev2/Sev3 lines over the period, at a coarse
    step: a point past the Sev2 line counts 2, past only the Sev3 line 1. Signals without lines
    add nothing. A query that fails counts nothing (the ranking is a hint, never a failure)."""
    import numpy as np

    from .detect.threshold import Lines

    step = max(PREVIEW_RANK_STEP_S, int(getattr(source.capabilities(), "min_step_s", 60)))
    score = 0.0
    lined = 0
    for sig in scope.get("signals") or []:
        _draft, meta = _meta_of(sig)
        if meta.sev2 is None and meta.sev3 is None:
            continue
        lined += 1
        if lined > PREVIEW_RANK_MAX_SIGNALS:
            break
        d = meta.threshold_direction or ("down" if meta.direction == "down_bad" else "up")
        lines = Lines(sev2=meta.sev2, sev3=meta.sev3, direction=d)
        try:
            got = source.query_range(signal_query(sig, region, scope), int(start), int(end), step,
                                     {sig.get("region_label") or scope.get("region_label")
                                      or "region": region})
        except Exception:  # noqa: BLE001
            continue
        for s in got or []:
            x = np.asarray(s.v, dtype=float)
            past2 = lines.past(x, lines.sev2)
            past3 = lines.past(x, lines.sev3) & ~past2
            score += 2.0 * float(past2.sum()) + float(past3.sum())
    return score


def preview_regions(regions: Sequence[Mapping[str, Any]], *, sample: int,
                    asked: Sequence[str] = (), source: Any = None,
                    scope: Optional[Mapping[str, Any]] = None, private: Iterable[str] = ()
                    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """A dry run's regions (P1 acceptance B2): the ones the person picked (in the task's scope),
    else the regions whose signals crossed their own lines most this period (a cheap pre-pass),
    else the first ``sample`` in run order (tier, then traffic). Returns the regions and how they
    were picked, for the preview to say.

    ``private``: region keys in a restricted group. They are never scored, picked
    automatically or named in what is returned (the preview lands in an unrestricted run's
    report); a person may still pick one by name, which makes the run restricted."""
    regions = [dict(r) for r in regions]
    n = max(1, int(sample))
    hidden = {str(k) for k in private}
    by_key = {str(r.get("key")): r for r in regions}
    keys = [k for k in (str(r.get("key")) for r in regions) if k not in hidden]
    picked = [by_key[k] for k in dict.fromkeys(str(a) for a in asked) if k in by_key]
    if picked:
        return picked, {"picked_by": "you", "candidates": keys, "scores": {}}
    if not keys:                     # every region is restricted: the run is restricted anyway
        return regions[:n], {"picked_by": "traffic", "candidates": [], "scores": {}}
    scores: dict[str, float] = {}
    if source is not None and scope is not None:
        period = scope.get("period") or {}
        for k in keys[:PREVIEW_RANK_MAX_REGIONS]:
            scores[k] = region_breach_score(source, scope, k, int(period.get("start") or 0),
                                            int(period.get("end") or 0))
    hot = sorted((k for k in keys if scores.get(k, 0) > 0), key=lambda k: -scores[k])
    order = hot + [k for k in keys if k not in hot]
    return ([by_key[k] for k in order[:n]],
            {"picked_by": "breaches" if hot else "traffic", "candidates": keys,
             "scores": {k: round(v, 1) for k, v in scores.items() if v}})


def public_scope(scope: Mapping[str, Any], hidden_groups: Iterable[str],
                 private: Iterable[str]) -> dict[str, Any]:
    """An UNRESTRICTED run's scope without a trace of the restricted regions (#557 review): its
    scope.json and report go to anyone with run_content:read. Drops the restricted groups from
    ``by_group`` and ``group_tiers`` and the restricted region keys from the preview's
    ``candidates`` and ``scores``. A restricted run keeps everything (it is hidden whole)."""
    hidden, keys = set(hidden_groups), {str(k) for k in private}
    out = dict(scope)
    out["by_group"] = {g: n for g, n in (scope.get("by_group") or {}).items() if g not in hidden}
    out["group_tiers"] = {g: t for g, t in (scope.get("group_tiers") or {}).items()
                          if g not in hidden}
    if isinstance(scope.get("dashboard"), Mapping):
        # The report links' region aliases: never a restricted region's (enterprise review).
        dash = dict(scope["dashboard"])
        dash["regions"] = {k: v for k, v in (dash.get("regions") or {}).items()
                           if str(k) not in keys}
        out["dashboard"] = dash
    if isinstance(scope.get("preview"), Mapping):
        pv = dict(scope["preview"])
        pv["candidates"] = [k for k in pv.get("candidates") or [] if str(k) not in keys]
        pv["scores"] = {k: v for k, v in (pv.get("scores") or {}).items() if str(k) not in keys}
        out["preview"] = pv
    return out


def groups_of(regions: Sequence[Mapping[str, Any]]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for r in regions:
        for g in r.get("groups") or []:
            out.setdefault(g, []).append(r["key"])
    return {g: sorted(v) for g, v in sorted(out.items())}


def topology_of(skills: Sequence[Mapping[str, Any]]) -> dict[str, list[str]]:
    """Service dependencies from the health skills (``dependencies: {svc: [deps]}``). Empty when
    no skill declares any: grouping then links findings by service label and signal."""
    topo: dict[str, set[str]] = {}
    for sk in skills or ():
        for svc, deps in (sk.get("dependencies") or {}).items():
            for d in deps or ():
                topo.setdefault(str(svc), set()).add(str(d))
                topo.setdefault(str(d), set()).add(str(svc))
    return {k: sorted(v) for k, v in sorted(topo.items())}


# ── collect, profile, detect (one region) ─────────────────────────────────────────────────────

def _meta_of(sig: Mapping[str, Any]):
    from .grafana_import import SignalDraft

    draft = SignalDraft.from_dict(dict(sig))
    meta = draft.to_meta()
    # A PromQL query that already applies rate() returns rates, not a counter: the profile must
    # not take the rate again (a 5xx RATIO read as a counter is noise).
    if meta.counter and _RATE_FN.search(draft.query or ""):
        meta = replace(meta, counter=False)
    return draft, meta


def signal_query(sig: Mapping[str, Any], region: str, scope: Mapping[str, Any]):
    from .sources.base import SignalQuery

    draft, meta = _meta_of(sig)
    variables: dict[str, Any] = {k: "$__all" for k in scope.get("variables") or {}}
    variables.update({k: v for k, v in (scope.get("variables") or {}).items()
                      if isinstance(v, (str, list)) and v not in ("", [])})
    # A task over several dashboards: each signal keeps its own set's region variable.
    region_var = sig.get("region_variable") or scope.get("region_variable") or "region"
    variables[region_var] = region
    for name in scope.get("service_variables") or ("service",):
        variables.setdefault(name, "$__all")
    return SignalQuery(id=draft.id, query=draft.query, meta=meta,
                       datasource=dict(draft.datasource or {}) or None,
                       target=getattr(draft, "target", None), variables=variables,
                       region_label=sig.get("region_label") or scope.get("region_label")
                       or "region",
                       service_label=scope.get("service_label") or "service",
                       drop_labels=tuple(scope.get("drop_labels") or ("vigil_demo", "project")))


def _split(series: Sequence[Any], start: int) -> tuple[list[Any], list[Any]]:
    from .series import Series

    rep, base = [], []
    for s in series:
        m = s.t > start
        vol = s.volume
        rep.append(Series(s.key, s.meta, s.step_s, s.t[m].copy(), s.v[m].copy(),
                          None if vol is None else vol[m].copy()))
        if (~m).any():
            base.append(Series(s.key, s.meta, s.step_s, s.t[~m].copy(), s.v[~m].copy(),
                               None if vol is None else vol[~m].copy()))
    return rep, base


def attach_volume(series: Sequence[Any], step_s: int) -> list[Any]:
    """Give error, latency and availability series the request count per bucket from the
    traffic series of the same region, service and plane, so the detectors' count tests and
    volume floors apply (a 5xx ratio over three requests is not an incident)."""
    traffic: dict[tuple, Any] = {}
    for s in series:
        if s.meta.kind == "traffic":
            traffic[(s.key.region, s.key.service, s.meta.plane)] = s
    out = []
    for s in series:
        if s.volume is None and s.meta.kind in ("errors", "latency", "availability"):
            tr = traffic.get((s.key.region, s.key.service, s.meta.plane))
            if tr is not None and len(tr.t) == len(s.t) and np.array_equal(tr.t, s.t):
                s = s.copy(volume=np.clip(tr.v, 0, None) * float(tr.step_s))
        out.append(s)
    return out


_JOIN = re.compile(r"\bgroup_(?:left|right)\b")


def collect_region(region: Mapping[str, Any], scope: Mapping[str, Any], source: Any,
                   *, sleep: Callable[[float], None] = time.sleep,
                   attempts: int = COLLECT_ATTEMPTS) -> dict[str, Any]:
    """Pull every signal for one region: the report period plus the baseline weeks, at the
    step, through push-down when the source supports it. Each signal is tried ``attempts``
    times; a signal that still fails is listed, and a region where every signal failed is
    ``not_collected``. Returns {series, baseline, coverage}."""
    from .sources.base import SourceError, SourceReconnectRequired
    from .sources.pushdown import query_pushdown

    key = region["key"]
    step = int(scope.get("step_s") or STEP_S)
    p_start, p_end = int(scope["period"]["start"]), int(scope["period"]["end"])
    weeks = int(scope.get("baseline_weeks") or 4)
    q_start = p_start - weeks * WEEK_S + step
    dims = {scope.get("region_label") or "region": key}
    got: list[Any] = []
    failed: list[dict[str, str]] = []
    pushed = 0
    t0 = time.monotonic()
    event_ids = set()
    event_check = getattr(source, "is_positive_event", None)
    from .series import canonical_signal_id

    skipped_signals: list[dict[str, str]] = []
    empty_signals: list[dict[str, str]] = []
    capped_signals: list[dict[str, str]] = []
    signals = scope.get("signals") or []
    for index, sig in enumerate(signals, 1):
        # A scope written before duplicate ids became label-safe says "x~2": collect as "x__2"
        sig = dict(sig, id=canonical_signal_id(sig.get("id")))
        if sig.get("not_region_scopable"):
            # Marked at import: the query cannot be pinned to one region, so it is skipped
            # (and said so in coverage), never sent unscoped and never counted as a failure.
            skipped_signals.append({"signal": str(sig.get("id")), "reason": "not_region_scopable",
                                    "detail": str(sig["not_region_scopable"])[:300]})
            continue
        dims = {sig.get("region_label") or scope.get("region_label") or "region": key}
        sq = signal_query(sig, key, scope)
        log = runlog.current()
        if log is not None:
            log.line(f"Reading signal {index}/{len(signals)} · {sq.id}", region=key)
            log.flush()  # A single paged read can take several minutes.
        if event_check and event_check(sq):
            event_ids.add(sq.id)
        last: Optional[BaseException] = None
        tries = max(1, attempts)
        attempt = 0
        while attempt < tries:
            try:
                res = query_pushdown(source, sq, q_start, p_end, step, dims, weekly=False)
                mine = [s.copy(meta=sq.meta) for s in res.level if (s.key.region in (None, key))]
                got += mine
                if not mine and _JOIN.search(sq.query or ""):
                    # Pinning the region on both sides of a group_left/right join empties it
                    # when the joined (info) metric carries no region label: say so.
                    empty_signals.append({"signal": sq.id, "reason": "join_without_region",
                                          "detail": "no series: the join's right side has no "
                                                    "region label"})
                pushed += int(res.pushed_down)
                last = None
                runlog.say(f"query {sq.id} · {len(mine)} series", region=key)
                break
            except SourceError as error:
                last = error
                if error.reason in ("auth", "bad_query"):
                    break               # retrying cannot fix a refused credential or a bad query
                if error.reason == "busy":
                    # REFUSED FOR NOW (a budget admission another transaction holds, a
                    # per-minute cap): it clears by itself, so it gets more tries, backing off.
                    tries = max(tries, BUSY_ATTEMPTS)
            except Exception as error:  # noqa: BLE001 — one signal never stops the region
                last = error
            attempt += 1
            if attempt < tries:
                sleep(min(2.0 ** (attempt - 1), 8.0))
        capped = (getattr(source, "capped", None) or {}).get(sq.id)
        if capped and last is None:
            # Read until the request cap: kept, and said so in coverage (signals_capped).
            capped_signals.append({"signal": sq.id, "region": key, "reason": capped})
            runlog.say(f"query {sq.id} · {capped}: the rest of its window was not read",
                       level="warn", region=key)
        if last is not None:
            reason = getattr(last, "reason", "error")
            receipt = str(getattr(last, "receipt", "") or "")
            # EVERY FAILED QUERY HAS A RECEIPT in the run log and the report's coverage: the
            # signal, the region, the error in words and the invocation it was.
            from .redact import line as _redact

            # The run log keeps the error in words, redacted; the report (which can be
            # published) shows only its class and the receipt id (#569 review).
            detail = _redact(str(getattr(last, "message", last)))
            runlog.say(f"query {sq.id} failed in {key} after {attempt} "
                       f"tr{'y' if attempt == 1 else 'ies'} · {reason} · "
                       f"{runlog.clip(detail, 240)}"
                       + (f" · receipt {receipt}" if receipt else ""), level="warn", region=key)
            failed.append({"signal": sq.id, "region": key, "reason": reason,
                           "detail": detail[:300],
                           "attempts": attempt, **({"receipt": receipt} if receipt else {})})
            if isinstance(last, SourceReconnectRequired):
                # The rest use the same connector account: each is SKIPPED, and said so.
                server = str(getattr(source, "name", "") or "the connector")
                for rest in signals[index:]:
                    skipped_signals.append({
                        "signal": canonical_signal_id(rest.get("id")),
                        "reason": f"reconnect required: {server}",
                        "detail": "not read: the connector account must be reconnected"})
                break  # Subsequent signals use the same connector account.
    # Pin the region on every series (a source that does not label it still answered for it).
    got = [s if s.key.region == key else replace_key(s, region=key) for s in got]
    got = attach_volume(got, step)
    rep, base = _split(got, p_start)
    from .weekly_trends import compare
    trends = compare(got, got, p_start, p_end)
    events = observed_events(got, event_ids, p_start, p_end)
    gap_buckets = int(sum(int(np.isnan(s.v).sum()) for s in rep))
    observed = sum(int(np.isfinite(s.v).sum()) for s in rep)
    measured = {s.key.signal for s in rep if np.isfinite(s.v).any()}
    status = "collected" if observed else "not_collected"
    reason = None
    if rep and not observed:
        reason = "no finite metric samples in the report period"
    elif not rep:
        reason = (failed[0]["detail"] if failed else "the source returned no series for this "
                  "region")
    coverage = {"region": key, "status": status, "reason": reason, "series": len(rep),
                "observed_events": events, "weekly_trends": trends, "baseline_series": len(base), "signals": len(scope.get("signals") or []),
                "signals_failed": failed, "signals_skipped": skipped_signals,
                "signals_capped": capped_signals,
                "signals_empty": empty_signals,
                "gap_buckets": gap_buckets,
                "observed_samples": observed, "observed_signals": len(measured),
                "signals_without_samples": [sig["id"] for sig in scope.get("signals", [])
                                            if canonical_signal_id(sig["id"]) not in measured],
                "pushed_down": pushed > 0, "pushed_down_signals": pushed,
                "seconds": round(time.monotonic() - t0, 2), "tier": region.get("tier"),
                "groups": list(region.get("groups") or [])}
    return {"series": rep, "baseline": base, "coverage": coverage}


def observed_events(series, event_ids, start, end):
    """Summarize explicit event queries independently of statistical baseline coverage."""
    groups = {}
    for s in series:
        if s.key.signal not in event_ids:
            continue
        mask = (s.t >= start) & (s.t < end) & np.isfinite(s.v) & (s.v > 0)
        times, values = s.t[mask], s.v[mask]
        if not times.size:
            continue
        key = (s.key.region, s.key.signal)
        row = groups.setdefault(key, {"times": set(), "peak": 0.0, "peak_ts": int(times[0])})
        row["times"].update(map(int, times))
        i = int(np.argmax(values))
        if values[i] > row["peak"] or (values[i] == row["peak"] and times[i] < row["peak_ts"]):
            row["peak"], row["peak_ts"] = float(values[i]), int(times[i])
    return [{"region": region, "signal": signal, "positive_buckets": len(row["times"]),
             "first_ts": min(row["times"]), "last_ts": max(row["times"]),
             "peak": row["peak"], "peak_ts": row["peak_ts"],
             "start_ts": max(start, row["peak_ts"] - 1800), "end_ts": min(end, row["peak_ts"] + 1800)}
            for (region, signal), row in sorted(groups.items())]


def replace_key(s: Any, **changes: Any) -> Any:
    return s.copy(key=replace(s.key, **changes))


def detect_region(region: Mapping[str, Any], series: Sequence[Any], baseline: Sequence[Any],
                  settings: Any) -> dict[str, Any]:
    """Profile and detect one region's series (FDR within the region). Returns the findings,
    the profiles, the series detection skipped (with why), and the per-series peer summaries
    the fan-in compares across regions (``detect.suite.peers_fan_in``) without the raw data."""
    from .detect.suite import detect
    from .profile import profile_series

    tier = region.get("tier")
    tiers = {region["key"]: int(tier)} if tier is not None else {}
    tz = region.get("timezone")
    summaries: list[Any] = []
    skipped: list[dict] = []
    notices: list[dict] = []
    findings = detect(list(series), settings, baseline=list(baseline), tiers=tiers,
                      timezones={region["key"]: tz} if tz else None, skipped=skipped,
                      summaries=summaries, notices=notices)
    bmap = {b.key: b for b in baseline}
    profiles = []
    for s in sorted(series, key=lambda s: s.key.sort_tuple()):
        rs = settings.resolve(s.key, s.meta.kind, tiers.get(s.key.region))
        try:
            prof = profile_series(s, bmap.get(s.key), rs)
        except Exception as error:  # noqa: BLE001 — detection already recorded why it skipped it
            profiles.append({"key": s.key.to_dict(), "kind": s.meta.kind,
                             "error": f"{type(error).__name__}: {error}"[:300]})
            continue
        profiles.append({"key": s.key.to_dict(), "kind": s.meta.kind, **prof.to_dict()})
    return {"findings": findings, "profiles": profiles, "summaries": summaries,
            "notices": [_notice(n) for n in notices],
            "skipped": [{"key": k["key"].to_dict() if hasattr(k["key"], "to_dict") else k["key"],
                         "reason": str(k["reason"])[:300]} for k in skipped]}


def _notice(n: Mapping[str, Any]) -> dict[str, Any]:
    """A region-level notice as structured fields (the console never parses note text)."""
    out = {"kind": str(n.get("kind") or "notice"), "region": n.get("region")}
    for k in ("suggested_timezone", "suggested_offset_h", "gain"):
        if k in n:
            v = n[k]
            out[k] = round(float(v), 4) if isinstance(v, float) else v
    return out


def write_region(folder: Any, region_key: str, collected: Mapping[str, Any],
                 detected: Mapping[str, Any],
                 health: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    """Parquet per (region, signal) for the period and the baseline, coverage, profiles, the
    region's findings and its peer summaries."""
    findings, profiles = detected["findings"], detected["profiles"]
    from .series import to_parquet_bytes

    rdir = f"collect/{fs_name(region_key)}"
    by_sig: dict[str, list[Any]] = {}
    for s in collected["series"]:
        by_sig.setdefault(s.key.signal, []).append(s)
    base_sig: dict[str, list[Any]] = {}
    for s in collected["baseline"]:
        base_sig.setdefault(s.key.signal, []).append(s)
    for sig, ss in sorted(by_sig.items()):
        folder.put(f"{rdir}/{fs_name(sig)}.parquet", to_parquet_bytes(ss))
    for sig, ss in sorted(base_sig.items()):
        folder.put(f"{rdir}/{fs_name(sig)}.baseline.parquet", to_parquet_bytes(ss))
    folder.put(f"{rdir}/profile.json", dumps(list(profiles)))
    if health is not None:
        folder.put(f"health/{fs_name(region_key)}.json", dumps(health))
    folder.put(f"peers/{fs_name(region_key)}.json",
               dumps([x.to_dict() for x in detected.get("summaries") or []]))
    cov = dict(collected["coverage"])
    cov["findings"] = len(findings)
    cov["skipped"] = list(detected.get("skipped") or [])
    cov["notices"] = list(detected.get("notices") or [])
    folder.put(f"coverage/{fs_name(region_key)}.json", dumps(cov))
    folder.put(f"findings/{fs_name(region_key)}.jsonl", jsonl(f.to_dict() for f in findings))
    return cov


def not_collected(folder: Any, region: Mapping[str, Any], reason: str) -> dict[str, Any]:
    cov = {"region": region["key"], "status": "not_collected", "reason": reason[:500],
           "series": 0, "baseline_series": 0, "signals_failed": [], "gap_buckets": 0,
           "pushed_down": False, "tier": region.get("tier"),
           "groups": list(region.get("groups") or []), "findings": 0}
    folder.put(f"coverage/{fs_name(region['key'])}.json", dumps(cov))
    return cov


def read_region_series(folder: Any, region_key: str) -> tuple[list[Any], list[Any]]:
    from .series import from_parquet_bytes
    from .store import join

    rdir = f"{folder.prefix}/collect/{fs_name(region_key)}/"
    rep, base = [], []
    for item in folder.store.list(folder.prefix):
        if not item.key.startswith(rdir) or not item.key.endswith(".parquet"):
            continue
        rel = item.key[len(folder.prefix) + 1:]
        data = folder.store.read(join(folder.prefix, rel))
        (base if rel.endswith(".baseline.parquet") else rep).extend(from_parquet_bytes(data))
    key = lambda s: s.key.sort_tuple()  # noqa: E731
    return sorted(rep, key=key), sorted(base, key=key)


# ── fan-in: peers, group, health ──────────────────────────────────────────────────────────────

def region_health(series: Sequence[Any], baseline: Sequence[Any], findings: Sequence[Any],
                  settings: Any, scope: Mapping[str, Any]) -> dict[str, Any]:
    """What a region shard hands the fan-in for health, so the fan-in never reads raw series:
    the region's scored units for the period, for each day of it (the heatmap), and for each
    baseline week (availability history), plus the models that scored them."""
    from .health import compute_units

    skills = list((scope.get("health_model") or {}).get("skills") or [])
    start, end = int(scope["period"]["start"]), int(scope["period"]["end"])

    def units(part: Sequence[Any], fs: Sequence[Any]) -> list[dict]:
        if not part:
            return []
        got, _m = compute_units(list(part), list(fs), settings, skills=skills)
        return [_round_unit(u) for u in got]

    whole, models = compute_units(list(series), list(findings), settings, skills=skills) \
        if series else ([], [])
    days = []
    d0 = start
    while d0 < end:
        d1 = min(d0 + DAY_S, end)
        days.append({"start": d0, "end": d1,
                     "units": units(slice_series(series, d0, d1),
                                    [f for f in findings if f.start < d1 and f.end > d0])})
        d0 += DAY_S
    weeks = []
    for k in range(1, int(scope.get("baseline_weeks") or 4) + 1):
        a, b = start - k * WEEK_S, start - (k - 1) * WEEK_S
        weeks.append({"week": k, "units": units(slice_series(baseline, a, b), [])})
    return {"units": [_round_unit(u) for u in whole], "models": models, "days": days,
            "weeks": weeks}


def _round_unit(u: Any) -> dict:
    from .health import _round

    return _round(dict(u.__dict__))


def load_keys(folder: Any, keys: Iterable[Any], *, baseline: bool = True,
              siblings: bool = False) -> tuple[dict, dict]:
    """The report and baseline series of just these keys, reading only the (region, signal)
    files they live in. ``siblings``: also the other replicas/zones of a key that carries a
    replica or zone label (the validator's peers within a region)."""
    from .series import from_parquet_bytes
    from .store import NotFound, join

    want: dict[tuple[str, str], set] = {}
    for k in keys:
        if k.region:
            want.setdefault((k.region, k.signal), set()).add(k)
    smap, bmap = {}, {}
    for (region, signal), ks in sorted(want.items()):
        base = f"collect/{fs_name(region)}/{fs_name(signal)}"
        for path, target in ((f"{base}.parquet", smap),
                             *(((f"{base}.baseline.parquet", bmap),) if baseline else ())):
            try:
                data = folder.store.read(join(folder.prefix, path))
            except NotFound:
                continue
            for s in from_parquet_bytes(data):
                if s.key in ks or (siblings and any(_sibling(s.key, k) for k in ks)):
                    target[s.key] = s
    return smap, bmap


def _sibling(a: Any, b: Any) -> bool:
    """Same series but for a replica or zone label (verify.REPLICA_LABELS)."""
    from .verify import REPLICA_LABELS

    if (a.signal, a.region, a.service) != (b.signal, b.region, b.service):
        return False
    names = {k for k, _v in b.labels if k in REPLICA_LABELS}
    if not names:
        return False
    return (tuple(p for p in a.labels if p[0] not in names)
            == tuple(p for p in b.labels if p[0] not in names))


def _peer_keys(findings: Sequence[Any], groups: Mapping[str, Sequence[str]]) -> set:
    """Each finding's series and the same series in every region of the finding's groups."""
    from .series import SeriesKey

    out = set()
    for f in findings:
        out.add(f.key)
        for rs in groups.values():
            if f.key.region in rs:
                out |= {SeriesKey(f.key.signal, r, f.key.service, f.key.labels) for r in rs}
    return out


def peers_from_summaries(folder: Any, regions: Sequence[Mapping[str, Any]], settings: Any,
                         groups: Mapping[str, Sequence[str]], tiers: Mapping[str, int]
                         ) -> list[Any]:
    """Peer comparison across every region of each group, once, at fan-in (DESIGN §3.4), from
    the summaries each region shard wrote (observed and expected, report period only)."""
    from .detect.peers import PeerSummary
    from .detect.suite import peers_fan_in

    if not groups:
        return []
    summaries = [PeerSummary.from_dict(d) for r in regions
                 for d in read_json(folder, f"peers/{fs_name(r['key'])}.json") or []]
    if not summaries:
        return []
    return peers_fan_in(summaries, dict(groups), settings, tiers=dict(tiers))


def _health_regions(regions: Sequence[Mapping[str, Any]]):
    from .health import RegionInfo

    # Catalogue weights are shares of the fleet. Once any region has one, every region is
    # weighted by its share (a 0 weighs nothing); a region is never weighted by the run's own
    # measured volume beside others weighted by share (two scales in one roll-up).
    weighted = any(float(r.get("traffic_weight") or 0) > 0 for r in regions)
    return {r["key"]: RegionInfo(tier=int(r.get("tier", 2)), groups=tuple(r.get("groups") or ()),
                                 traffic_weight=float(r.get("traffic_weight") or 0)
                                 if weighted else None)
            for r in regions}


def slice_series(series: Sequence[Any], start: int, end: int) -> list[Any]:
    """Each series cut to ``(start, end]``."""
    from .series import Series

    out = []
    for s in series:
        m = (s.t > start) & (s.t <= end)
        if not m.any():
            continue
        out.append(Series(s.key, s.meta, s.step_s, s.t[m].copy(), s.v[m].copy(),
                          None if s.volume is None else s.volume[m].copy()))
    return out


def health_for(series: Sequence[Any], findings: Sequence[Any], settings: Any,
               regions: Sequence[Mapping[str, Any]], skills: Sequence[Mapping],
               period: tuple[int, int]) -> dict[str, Any]:
    from .health import compute_health

    return compute_health(list(series), list(findings), settings,
                          regions=_health_regions(regions),
                          skills=list(skills or ())).to_dict()


def band_for(s: Any, base: Optional[Any], z: float = 3.0) -> tuple[list, list]:
    """The normal range at each point: the same 5 minutes of the week in the baseline weeks,
    median +/- z robust spreads."""
    if base is None or not len(base.t):
        return [None] * len(s.t), [None] * len(s.t)
    idx = {int(t): i for i, t in enumerate(base.t)}
    lo, hi = [], []
    for t in s.t:
        vals = [base.v[idx[int(t) - k * WEEK_S]] for k in range(1, 9)
                if int(t) - k * WEEK_S in idx]
        vals = [v for v in vals if math.isfinite(v)]
        if not vals:
            lo.append(None)
            hi.append(None)
            continue
        med = float(np.median(vals))
        spread = max(float(np.median(np.abs(np.array(vals) - med))) * 1.4826, abs(med) * 0.02)
        lo.append(med - z * spread)
        hi.append(med + z * spread)
    return lo, hi


def sparkline_for(f: Any, series: Mapping[Any, Any], baseline: Mapping[Any, Any],
                  period: tuple[int, int]) -> Optional[dict[str, Any]]:
    from .render.sparkline import downsample
    from .series import Series

    s = series.get(f.key)
    if s is None:
        return None
    a, b = max(period[0], f.start - SPARK_PAD_S), min(period[1], f.end + SPARK_PAD_S)
    if f.kind in ("leak", "pattern_shift") or f.end - f.start > 2 * DAY_S:
        a, b = period
    m = (s.t > a) & (s.t <= b)
    part = Series(s.key, s.meta, s.step_s, s.t[m], s.v[m])
    lo, hi = band_for(part, baseline.get(f.key))
    t, v = downsample(part.t.tolist(), part.v.tolist(), SPARK_POINTS)
    _t, lo_d = downsample(part.t.tolist(), lo, SPARK_POINTS)
    _t, hi_d = downsample(part.t.tolist(), hi, SPARK_POINTS)
    return {"finding_id": f.id, "t": t, "v": _rounded(v), "band_lo": _rounded(lo_d),
            "band_hi": _rounded(hi_d), "window": [int(f.start), int(f.end)],
            "unit": s.meta.unit, "signal": s.key.signal}


def _rounded(xs: Sequence[Optional[float]]) -> list[Optional[float]]:
    return [None if x is None or not math.isfinite(x) else float(f"{x:.6g}") for x in xs]


def apply_annotations(folder: Any, scope: Mapping[str, Any], findings: Sequence[Any]
                      ) -> int:
    """Planned-maintenance windows (``annotations.json``, read by the fan-in step) mark the
    findings inside them on their scope as context (vigil/annotations.mark), before grouping:
    they never form a problem. Records what each window folded. Returns how many."""
    from . import annotations as an

    doc = read_json(folder, "annotations.json")
    if not doc or not doc.get("windows"):
        return 0
    wins = [dict(w, folded=[]) for w in doc["windows"]]
    got = an.mark(findings, wins, scope)
    folder.put("annotations.json", dumps({**doc, "windows": wins}))
    return sum(len(v) for v in got.values())


def fan_in(folder: Any, scope: Mapping[str, Any], settings: Any, *,
           previous: Optional[Sequence[Mapping]] = None) -> dict[str, Any]:
    """Peers across each group, every finding into problems, health with its heatmap and
    history. Writes findings.jsonl, problems.json and health.json."""
    from .detect.windows import Finding, sort_findings
    from .group import group

    regions = list(scope.get("regions") or [])
    coverage = {r["key"]: read_json(folder, f"coverage/{fs_name(r['key'])}.json") or {}
                for r in regions}
    collected = [r for r in regions if coverage[r["key"]].get("status") == "collected"]
    # A preview returns its coverage diagnostics even when its sampled window is empty.
    if regions and not collected and not scope.get("dry_run"):
        reasons = dict.fromkeys(c.get("reason") or "Missing regional coverage" for c in coverage.values())
        detail = " / ".join(reasons)[:450]
        raise PipelineError(f"No metric samples collected in any of {len(regions)} regions. {detail}")
    findings = []
    for r in collected:
        findings += [Finding.from_dict(d)
                     for d in read_jsonl(folder, f"findings/{fs_name(r['key'])}.jsonl")]
    tiers = {r["key"]: int(r.get("tier", 2)) for r in regions}
    groups = {g: [k for k in ks if k in {r["key"] for r in collected}]
              for g, ks in (scope.get("groups") or {}).items()}
    groups = {g: ks for g, ks in groups.items() if len(ks) >= 2}
    peers = peers_from_summaries(folder, collected, settings, groups, tiers)
    findings = sort_findings(findings + peers)
    maint = apply_annotations(folder, scope, findings)
    folder.put("findings.jsonl", jsonl(f.to_dict() for f in findings))

    # Only the series findings sit on are read (for who-moved-first), never the whole fleet.
    smap, _b = load_keys(folder, {f.key for f in findings}, baseline=False)
    gs = settings.group
    # SLOW AND ACUTE APART. A window that lasts days (a leak, a drift) overlaps every short
    # incident of the same service in its time, so grouping them together chains unrelated
    # incidents into one problem. Slow findings are grouped among themselves (a leak rolled out
    # to four regions is one problem), acute ones among themselves.
    # A short finding on the very series a slow one sits on (same signal, service and region,
    # inside its window: a peer outlier during a leak) is part of that slow problem.
    long_ = [f for f in findings if f.end - f.start >= SLOW_S]
    slow_keys = [((f.key.signal, f.key.service, f.key.region), f.start, f.end) for f in long_]

    def on_slow(f: Any) -> bool:
        k = (f.key.signal, f.key.service, f.key.region)
        return any(k == sk and f.start < e and s < f.end for sk, s, e in slow_keys)

    slow = [f for f in findings if f.end - f.start >= SLOW_S or on_slow(f)]
    fast = [f for f in findings if f.end - f.start < SLOW_S and not on_slow(f)]
    prev = list(previous or [])
    parts = [group(part, scope.get("topology") or None, tau_s=gs.tau_s, series=smap,
                   previous=prev, ongoing_gap_s=gs.ongoing_gap_s, match_jaccard=gs.match_jaccard)
             for part in (slow, fast)]
    problems = sorted((p.to_dict() for g in parts for p in g.problems),
                      key=lambda p: (-p["severity"], p["start"], p["id"]))
    matched = {p.get("previous_id") for p in problems if p.get("previous_id")}
    resolved = [{"id": q.get("id"), "signature": q.get("signature"), "end": q.get("end"),
                 "status": "resolved"} for q in prev if q.get("id") not in matched]
    folder.put("problems.json", dumps({"problems": problems, "resolved": resolved}))

    health = health_from_summaries(folder, scope, collected, regions, settings)
    folder.put("health.json", dumps(health))
    return {"findings": len(findings), "peer_findings": len(peers), "maintenance_folded": maint,
            "problems": len(problems),
            "resolved": len(resolved), "regions_collected": len(collected),
            "regions_not_collected": len(regions) - len(collected),
            "traffic": region_traffic(folder, scope, collected),
            "fleet_grade": (health.get("fleet") or {}).get("grade"),
            "fleet_score": (health.get("fleet") or {}).get("score")}


def region_traffic(folder: Any, scope: Mapping[str, Any],
                   collected: Sequence[Mapping[str, Any]]) -> dict[str, float]:
    """Each collected region's measured traffic over the period: the mean requests per second
    of its traffic signals, summed over its services (from the shards' health summaries). This
    is what refreshes the catalogue's traffic weights (Top N by traffic, traffic-weighted
    roll-ups)."""
    steps = max(1, (int(scope["period"]["end"]) - int(scope["period"]["start"]))
                // int(scope.get("step_s") or STEP_S))
    out: dict[str, float] = {}
    for r in collected:
        units = (read_json(folder, f"health/{fs_name(r['key'])}.json") or {}).get("units") or []
        total = sum(float(u.get("traffic") or 0.0) for u in units)
        if total > 0:
            out[r["key"]] = round(total / steps, 6)
    return out


def health_from_summaries(folder: Any, scope: Mapping[str, Any],
                          collected: Sequence[Mapping[str, Any]],
                          regions: Sequence[Mapping[str, Any]], settings: Any) -> dict[str, Any]:
    """Fleet health, the heatmap and the history, rolled up from the shards' health summaries
    (health.rollup), with no raw series."""
    from .health import rollup, unit_from_dict
    from .report import iso

    info = _health_regions(regions)
    sums = [read_json(folder, f"health/{fs_name(r['key'])}.json") or {} for r in collected]
    units = [unit_from_dict(u) for s in sums for u in s.get("units") or []]
    models = [m for s in sums for m in s.get("models") or []]
    if units:
        health = rollup(units, models, settings, regions=info).to_dict()
    else:
        health = {"fleet": {"name": "fleet", "grade": "Unknown", "score": None,
                            "availability": None}, "groups": [], "regions": [], "units": [],
                  "models": []}
    start, end = int(scope["period"]["start"]), int(scope["period"]["end"])
    day_starts = list(range(start, end, DAY_S))
    cells: dict[str, list[dict]] = {r["key"]: [] for r in regions}
    for i, d0 in enumerate(day_starts):
        day_units = [unit_from_dict(u) for s in sums
                     for u in ((s.get("days") or [])[i:i + 1] or [{}])[0].get("units") or []]
        by = {r.name: r for r in rollup(day_units, models, settings, regions=info).regions} \
            if day_units else {}
        for r in regions:
            got = by.get(r["key"])
            cells[r["key"]].append({"day": (iso(d0) or "")[:10],
                                    "grade": got.grade if got else "Unknown",
                                    "score": None if got is None or got.score is None
                                    else round(float(got.score), 6)})
    health["heatmap"] = {"days": [(iso(d) or "")[:10] for d in day_starts],
                         "rows": [{"region": r["key"], "tier": r.get("tier"),
                                   "groups": list(r.get("groups") or []),
                                   "cells": cells[r["key"]]} for r in regions]}
    per_week = []
    for k in range(1, int(scope.get("baseline_weeks") or 4) + 1):
        wk = [unit_from_dict(u) for s in sums for w in s.get("weeks") or []
              if w.get("week") == k for u in w.get("units") or []]
        if not wk:
            continue
        av = rollup(wk, models, settings, regions=info).fleet.availability
        if av is not None:
            per_week.append({"week": k, "availability": float(av)})
    vals = [w["availability"] for w in per_week]
    health["history"] = {"weeks": per_week,
                         "last_week": vals[0] if per_week and per_week[0]["week"] == 1 else None,
                         "avg_4w": float(np.mean(vals[:4])) if vals else None}
    return health


# ── validate, impact, render ──────────────────────────────────────────────────────────────────

def load_all(folder: Any, scope: Mapping[str, Any]) -> tuple[list, list, list]:
    from .detect.windows import Finding

    series, baseline = [], []
    for r in scope.get("regions") or []:
        cov = read_json(folder, f"coverage/{fs_name(r['key'])}.json") or {}
        if cov.get("status") != "collected":
            continue
        rep, base = read_region_series(folder, r["key"])
        series += rep
        baseline += base
    findings = [Finding.from_dict(d) for d in read_jsonl(folder, "findings.jsonl")]
    return series, baseline, findings


def validate(folder: Any, scope: Mapping[str, Any], settings: Any, *,
             requery: Optional[Callable] = None, alternate: Optional[Callable] = None,
             adjudicate: Optional[Callable] = None, up: Optional[Callable] = None,
             resets: Optional[Callable] = None,
             changes: Optional[Sequence[Mapping[str, Any]]] = None,
             changes_configured: Optional[bool] = None) -> dict[str, Any]:
    """The deterministic checks on every finding (``verify``); disagreements go to the validator
    agent (``adjudicate``) when the org has it on, else stay inconclusive. ``changes`` is the
    change feed (``vigil.changes``), written to ``changes.json`` for the report and root cause."""
    from . import verify as vf

    from .detect.windows import Finding

    findings = [Finding.from_dict(d) for d in read_jsonl(folder, "findings.jsonl")]
    smap, bmap = load_keys(folder, _peer_keys(findings, scope.get("groups") or {}),
                           siblings=True)
    feed = list(changes or [])
    folder.put("changes.json", dumps({"changes": feed, **(
        {"configured": bool(changes_configured)} if changes_configured is not None else {})}))
    ctx = vf.Context(series=smap, baseline=bmap,
                     settings=settings,
                     tiers={r["key"]: int(r.get("tier", 2)) for r in scope.get("regions") or []},
                     groups=scope.get("groups") or {}, requery=requery, alternate=alternate,
                     baseline_weeks_pulled=int(scope.get("baseline_weeks") or 4),
                     up=up, resets=resets, changes=feed,
                     holidays=tuple(getattr(settings, "holidays", ()) or ()))
    # THE CHECKS RUN ONCE PER RUN: a step that waits on the validator agents re-enters here on
    # every tick, and re-querying every finding each time would be minutes of source calls.
    cached = read_jsonl(folder, "validation.checks.jsonl")
    if cached and {c.get("finding_id") for c in cached} == {f.id for f in findings}:
        verdicts = [vf.Verdict.from_dict(c) for c in cached]
    else:
        verdicts = vf.verify(findings, ctx)
        folder.put("validation.checks.jsonl", jsonl(v.as_dict() for v in verdicts))
    open_ = vf.disagreements(verdicts)
    # A SEV LINE ALREADY SAYS IT IS REAL: a disagreement whose series a confirmed threshold
    # breach covers in the same window is confirmed here, never put to the agent.
    from .validator import confirmed_by_threshold

    for v in confirmed_by_threshold(open_, findings, verdicts):
        verdicts = [v if cur.finding_id == v.finding_id else cur for cur in verdicts]
    open_ = vf.disagreements(verdicts)
    adjudicated = 0
    tokens, usd = 0, 0.0
    preview = bool(scope.get("dry_run"))
    if open_ and adjudicate is not None and settings.validator.adjudicate and not preview:
        for v in adjudicate(open_, findings, scope):
            for i, cur in enumerate(verdicts):
                if cur.finding_id == v.finding_id:
                    verdicts[i] = v
                    if v.adjudicated_by:
                        adjudicated += 1
                    if v.cost:
                        tokens += int(v.cost.get("tokens") or 0)
                        usd += float(v.cost.get("usd") or 0)
    else:
        for v in open_:
            v.note = (PREVIEW_NOTE if preview else
                      "checks disagree; adjudication by the validator agent is "
                      + ("off in Vigil settings" if not settings.validator.adjudicate
                         else "not connected"))
    folder.put("validation.jsonl", jsonl(v.as_dict() for v in verdicts))
    tally = {k: sum(1 for v in verdicts if v.verdict == k)
             for k in ("confirmed", "inconclusive", "rejected", "context")}
    from .validator import NOT_AGENT_CHECKED

    return {"validated": len(verdicts), "adjudicated": adjudicated, **tally,
            "validator_tokens": tokens, "validator_usd": round(usd, 6),
            # THE RUN'S VALIDATION BUDGET, shown on the step (v1.5.3).
            "validator_budget_usd": round(float(settings.validator.budget_usd), 2),
            "not_agent_checked": sum(1 for v in verdicts if v.label == NOT_AGENT_CHECKED),
            "settled_without_agent": sum(1 for v in verdicts if not v.adjudicated_by and (
                v.verdict == "context" or v.note.startswith(("rejected without the agent",
                                                             "confirmed without the agent")))),
            "changes": len(feed)}


#: A dry run (a preview) validates with the deterministic checks only: no agent call, no
#: spend, seconds not minutes. A finding the checks cannot settle says so.
PREVIEW_NOTE = "agent check skipped in preview"

#: Log summaries are mined for at most this many problems per run (most severe first).
LOGS_MAX_PROBLEMS = 10


def impact(folder: Any, scope: Mapping[str, Any],
           context: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    """Customer impact (``vigil.impact``). With a database ``context`` the problems' windows are
    first summarised from the health skills' log sources (``logs/<problem>.json``: templates and
    at most 20 redacted samples, never raw lines), whose templates are the error signatures the
    tickets are matched on."""
    from . import impact as im
    from . import logs as lg

    problems = (read_json(folder, "problems.json") or {}).get("problems") or []
    ctx = dict(context or {})
    skills = list((scope.get("health_model") or {}).get("skills") or [])
    templates: dict[str, list] = {}
    mined = 0
    from .redact import name_hashes, skill_names
    from .settings import VigilSettings

    # Tickets first: their requesters' names are redacted from the log samples too.
    follow = int(VigilSettings.from_dict(scope.get("settings") or {}).impact.follow_s)
    lo = min([int(scope["period"]["start"])] + [int(p["start"]) for p in problems])
    hi = max([int(scope["period"]["end"])] + [int(p["end"]) for p in problems]) + follow
    srcs = list(ctx.get("sources") or im.sources_for({**ctx, "scope": scope}))
    ctx["completed_severity_searches"] = []
    tickets, notes = im.fetch({**ctx, "scope": scope}, srcs, lo, hi,
                            VigilSettings.from_dict(scope.get("settings") or {}).impact.max_tickets)
    # An unrestricted run never shows a ticket about a restricted region (enterprise review).
    if ctx.get("restricted_regions") is None and not scope.get("restricted") \
            and ctx.get("connection") is not None and scope.get("org_id"):
        ctx["restricted_regions"] = im.restricted_regions(ctx["connection"], str(scope["org_id"]))
    tickets = im.drop_restricted(tickets, ctx.get("restricted_regions") or (),
                                 im.mapping_of(skills))
    ctx.update(tickets=tickets, ticket_notes=notes, sources=srcs)
    hashes = name_hashes([n for t in tickets for n in t.people()] + skill_names(skills))
    if ctx.get("connection") is not None and skills:
        ranked = sorted(problems, key=lambda p: (-int(p.get("severity") or 0), p["id"]))
        for p in ranked[:LOGS_MAX_PROBLEMS]:
            try:
                got_logs = lg.for_problem(ctx["connection"], str(scope.get("project_id") or ""),
                                          skills, p, name_hashes=hashes)
            except Exception as error:  # noqa: BLE001 — logs are context, never a failure
                got_logs = {"errors": [str(error)[:200]], "templates": [], "samples": []}
            if got_logs is not None:
                folder.put(f"logs/{fs_name(p['id'])}.json", dumps(got_logs))
                templates[p["id"]] = list(got_logs.get("templates") or [])
                mined += 1
    ctx.update(scope=scope, templates=templates)
    got = im.match(problems, (int(scope["period"]["start"]), int(scope["period"]["end"])), ctx)
    from .weekly_incidents import attributed_upstream
    # A successful empty severity-scoped inventory can report zero. The built-in
    # connector adapters can also return an empty list when no source is configured.
    got["severity_search_complete"] = bool(ctx["completed_severity_searches"]
                                           and not (got.get("notes") or notes))
    got["upstream_review"] = attributed_upstream(ctx, scope, tickets, hashes)
    from .incident_evidence import compare_windows
    compare_windows(folder, scope, got.get("incidents", []))
    from . import incident_metrics
    incident_metrics.attach(ctx, scope, got.get("incidents", []))
    from .ticket_validation import reconcile
    observed = []
    for region in scope.get("regions", []):
        cov = read_json(folder, f"coverage/{fs_name(region['key'])}.json") or {}
        observed.extend(cov.get("observed_events", []))
    audit = reconcile({"incidents": got.get("incidents", []), "observed_events": observed,
                       "ticket_coverage": {"notes": got.get("notes", [])}}, got.get("unresolved_scope", []))
    folder.put("ticket-validation.json", dumps(audit))
    folder.put("impact.json", dumps(got))
    return {"eligible_tickets_checked": audit["eligible_tickets"], "tickets": len(got.get("tickets") or []), "tickets_matched": int(got.get("matched")
                                                                             or 0),
            "ticket_spikes": len(got.get("unmatched_spikes") or []), "log_summaries": mined}


def cost_rows(step_costs: Optional[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The report appendix's cost-by-step table: every workflow step, its agent calls, tokens in
    and out and dollars; a step that called no model says "statistics only"."""
    from .runs import STEP_COSTS

    out = []
    for step, prefix in STEP_COSTS:
        c = dict((step_costs or {}).get(step) or {})
        calls = int(c.get("calls") or 0)
        out.append({"step": step, "calls": calls, "tokens_in": int(c.get("tokens_in") or 0),
                    "tokens_out": int(c.get("tokens_out") or 0),
                    "usd": round(float(c.get("usd") or 0), 6),
                    "note": "" if calls else ("statistics only" if prefix is None
                                              else "no agent call this run")})
    return out


def render(folder: Any, scope: Mapping[str, Any], *, version: int, expires_at: str,
           generated_at: Optional[int] = None, run: Optional[Mapping[str, Any]] = None,
           review_week=None, spend: Optional[Callable[[], Any]] = None
           ) -> dict[str, Any]:
    """report/v<N>.json from the folder, then .html, .md and .confluence.xml from that JSON.
    ``spend``: the run's per-step model spend (runs.refresh_spend's ``step_costs``), read after
    the weekly review so its own spend is in the appendix's cost table."""
    from . import report as rp
    from .render import confluence, html, markdown

    from .detect.windows import Finding

    findings = [Finding.from_dict(d) for d in read_jsonl(folder, "findings.jsonl")]
    smap, bmap = load_keys(folder, {f.key for f in findings})
    period = (int(scope["period"]["start"]), int(scope["period"]["end"]))
    grouped = read_json(folder, "problems.json") or {}
    health = read_json(folder, "health.json") or {}
    verdicts = {v["finding_id"]: v for v in read_jsonl(folder, "validation.jsonl")}
    coverage = [read_json(folder, f"coverage/{fs_name(r['key'])}.json")
                or {"region": r["key"], "status": "not_collected", "reason": "no coverage"}
                for r in scope.get("regions") or []]
    from .render.sparkline import signal_lines

    # The Sev2/Sev3 lines each signal's thresholds give (DESIGN-team-packs §6), drawn on its
    # sparklines.
    lines_of = {str(s.get("id")): signal_lines(s)
                for s in scope.get("signals") or [] if isinstance(s, Mapping)}
    sparks = {}
    for f in findings:
        sp = sparkline_for(f, smap, bmap, period)
        if sp:
            if lines_of.get(f.key.signal):
                sp["threshold_lines"] = lines_of[f.key.signal]
            sparks[f.id] = sp
    rcas = {}
    for name in _rca_files(folder):
        got = read_json(folder, name)
        if isinstance(got, dict) and got.get("problem_id"):
            rcas[got["problem_id"]] = got
    # EVERY ATTEMPT'S REAL SPEND COUNTS (#549 final acceptance M2): the root-cause cost is every
    # attempt of every problem (the automatic ones, retries after a refusal, Investigates), from
    # their history — the same rule the run header and the run's agent_* totals follow — never
    # only the card the report happens to show.
    attempts = []
    for name in _rca_history_files(folder):
        got = read_json(folder, name)
        if isinstance(got, dict):
            attempts += [{**a, "problem_id": got.get("problem_id")}
                         for a in got.get("attempts") or [] if isinstance(a, dict)]
    cost = report_cost(verdicts.values(), attempts or list(rcas.values()))
    feed = (read_json(folder, "changes.json") or {}).get("changes")
    if feed is not None:
        scope = {**scope, "changes": [c for c in feed
                                      if int(scope["period"]["start"]) - 6 * 3600
                                      <= int(c.get("at") or 0) <= int(scope["period"]["end"])]}
    doc = rp.build(task=scope.get("task") or {}, period=period, version=version,
                   generated_at=int(generated_at or time.time()), expires_at=expires_at,
                   scope=scope, coverage=coverage, health=health, cost=cost,
                   heatmap=health.get("heatmap") or {}, availability_history=health.get("history")
                   or {}, problems=grouped.get("problems") or [],
                   resolved=grouped.get("resolved") or [],
                   findings=[f.to_dict() for f in findings], verdicts=verdicts,
                   sparklines=sparks, impact=read_json(folder, "impact.json") or {},
                   root_causes=rcas, dry_run=bool(scope.get("dry_run")), run=run,
                   maintenance=read_json(folder, "annotations.json") or {})
    analysis = read_json(folder, "weekly-analysis.json")
    if analysis is None and review_week:
        analysis = review_week(doc)
        if analysis:
            folder.put("weekly-analysis.json", dumps(analysis))
    if analysis:
        doc["weekly_analysis"] = analysis
        cost["weekly_analysis"] = {k: analysis.get(k, 0) for k in ("tokens", "usd")}
        cost["tokens"] += int(analysis.get("tokens") or 0)
        cost["usd"] += float(analysis.get("usd") or 0)
        doc["appendix"]["cost"] = cost
    doc["appendix"]["step_costs"] = cost_rows(spend() if spend is not None else None)
    if scope.get("dry_run"):
        # EVERY SIGNAL GETS A CHART IN THE PREVIEW (P1 acceptance B2c), not only those with a
        # problem: its region nearest its own line, with the Sev2/Sev3 lines drawn on it.
        doc["preview"] = {**dict(scope.get("preview") or {}),
                          "regions": [r.get("key") for r in scope.get("regions") or []],
                          "signals": signal_series(folder, scope, lines_of)}
    base = f"report/v{int(version)}"
    folder.put(f"{base}.json", dumps(doc))
    folder.put(f"{base}.html", html.render(doc).encode())
    folder.put(f"{base}.md", markdown.render(doc).encode())
    folder.put(f"{base}.confluence.xml", confluence.render(doc).encode())
    return {"report": f"{base}.json", "html": f"{base}.html", "markdown": f"{base}.md",
            "confluence": f"{base}.confluence.xml", "counts": rp.counts(doc),
            "fleet_grade": doc["fleet"]["grade"]}


def signal_series(folder: Any, scope: Mapping[str, Any],
                  lines_of: Mapping[str, list]) -> dict[str, dict[str, Any]]:
    """Per signal, the one series of the period to chart in the preview: the one that went
    furthest toward (or past) its own line, else the one furthest from its own median."""
    import numpy as np

    from .render.sparkline import downsample
    from .series import from_parquet_bytes
    from .store import NotFound, join

    out: dict[str, dict[str, Any]] = {}
    for sig in scope.get("signals") or []:
        sid = str(sig.get("id"))
        _draft, meta = _meta_of(sig)
        d = meta.threshold_direction or ("down" if meta.direction == "down_bad" else "up")
        line = meta.sev3 if meta.sev3 is not None else meta.sev2
        best, best_score = None, -np.inf
        for r in scope.get("regions") or []:
            path = f"collect/{fs_name(r['key'])}/{fs_name(sid)}.parquet"
            try:
                data = folder.store.read(join(folder.prefix, path))
            except NotFound:
                continue
            for s in from_parquet_bytes(data):
                x = np.asarray(s.v, dtype=float)
                x = x[np.isfinite(x)]
                if not x.size:
                    continue
                worst = float(x.max() if d == "up" else x.min())
                if line:
                    sc = worst / line if d == "up" else line / worst if worst else np.inf
                else:
                    med = float(np.median(x)) or 1e-12
                    sc = abs(worst - med) / abs(med)
                if sc > best_score:
                    best, best_score = s, sc
        if best is None:
            continue
        t, v = downsample(best.t.tolist(), best.v.tolist(), SPARK_POINTS)
        out[sid] = {"region": best.key.region, "service": best.key.service, "t": t,
                    "v": _rounded(v), "unit": best.meta.unit,
                    "threshold_lines": list(lines_of.get(sid) or [])}
    return out


def report_cost(verdicts: Iterable[Mapping[str, Any]], rcas: Iterable[Mapping[str, Any]]
                ) -> dict[str, Any]:
    """The run's model spend for the appendix: the validator's adjudications and the root
    causes, each with its tokens and dollars (zero when no agent ran)."""
    out = {"tokens": 0, "usd": 0.0, "validator": {"findings": 0, "tokens": 0, "usd": 0.0},
           "root_cause": {"problems": 0, "tokens": 0, "usd": 0.0}}
    for v in verdicts:
        c = v.get("cost") or {}
        if c:
            out["validator"]["findings"] += 1
            out["validator"]["tokens"] += int(c.get("tokens") or 0)
            out["validator"]["usd"] += float(c.get("usd") or 0)
    seen: set[Any] = set()
    for r in rcas:
        c = r.get("cost") or {}
        if c:
            pid = r.get("problem_id") or id(r)
            if pid not in seen:
                seen.add(pid)
                out["root_cause"]["problems"] += 1
            out["root_cause"]["tokens"] += int(c.get("tokens") or 0)
            out["root_cause"]["usd"] += float(c.get("usd") or 0)
    out["tokens"] = out["validator"]["tokens"] + out["root_cause"]["tokens"]
    out["usd"] = round(out["validator"]["usd"] + out["root_cause"]["usd"], 6)
    for k in ("validator", "root_cause"):
        out[k]["usd"] = round(out[k]["usd"], 6)
    return out


def _rca_history_files(folder: Any) -> list[str]:
    base = f"{folder.prefix}/rca/history/"
    return [i.key[len(folder.prefix) + 1:] for i in folder.store.list(folder.prefix)
            if i.key.startswith(base) and i.key.endswith(".json")]


def _rca_files(folder: Any) -> list[str]:
    base = f"{folder.prefix}/rca/"
    return [i.key[len(folder.prefix) + 1:] for i in folder.store.list(folder.prefix)
            if i.key.startswith(base) and i.key.endswith(".json")
            and "/" not in i.key[len(base):]]          # rca/attempts/* are not the cards
