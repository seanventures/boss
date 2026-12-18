"""The run index (vigil_runs): ids, status, counts, the folder URI, checksum and expiry; never
content (BOSSAPP-1675; DESIGN §4.1).

    folder = runs.open_run(c, store, org_id=…, project_id=…, task_id=…, period_start=…, …)
    folder.put("findings.jsonl", …)          # files go to the store, not here
    runs.complete(c, folder, counts={"findings": 9, "problems": 2})

`counts` is numbers only (also a CHECK on the table). A run's period is its folder's `<period>`
level: `YYYYMMDDTHHMMZ-YYYYMMDDTHHMMZ`, so reruns of the same period sit side by side.
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Optional

from sqlalchemy import text

from . import settings_store
from .store import RunFolder, StoreError, VigilStore, part, run_prefix, store_for_uri

STATUSES = ("running", "complete", "failed", "deleted")
#: RESTRICTED AT READ TIME (#542 review): the flag written when the run was scoped, OR any region
#: group its scope covered (vigil_run_groups) being restricted NOW, so a group marked restricted
#: later hides its older runs too.
RESTRICTED_SQL = ("(vigil_runs.restricted OR EXISTS (SELECT 1 FROM vigil_run_groups rg_ "
                  "JOIN vigil_region_groups g_ ON g_.org_id = vigil_runs.org_id "
                  "AND g_.name = rg_.group_name WHERE rg_.run_id = vigil_runs.run_id "
                  "AND g_.restricted))")
#: STATUS AT READ TIME: a run still indexed "running" whose workflow run already ended (failed,
#: cancelled, dead-lettered) reads as "failed" at once, with no write; the leased close in
#: retention.tick seals its folder and records it later.
ENDED_WORKFLOW = ("failed", "cancelled", "canceled", "deadlettered", "stopped")
# Older workflows could render and seal a report after every regional collection failed.
# Surface the recorded coverage without rewriting their run folders or audit history.
STATUS_SQL = ("(CASE WHEN vigil_runs.status = 'complete' "
              "AND (vigil_runs.counts->>'regions_collected')::numeric = 0 "
              "AND (vigil_runs.counts->>'regions_not_collected')::numeric > 0 THEN 'failed' "
              "WHEN vigil_runs.status = 'running' AND EXISTS (SELECT 1 FROM "
              "vigil_task_runs tr_ JOIN workflow_runs wr_ ON wr_.id = tr_.workflow_run_id "
              "WHERE tr_.vigil_run_id = vigil_runs.run_id AND wr_.status IN ("
              + ", ".join(f"'{s}'" for s in ENDED_WORKFLOW) + ")) THEN 'failed' "
              "ELSE vigil_runs.status END)")
_COLUMNS = ("run_id, org_id, project_id, task_id, period_start, period_end, version, "
            f"{STATUS_SQL} AS status, "
            "store_uri, file_count, bytes, checksum, created_at, expires_at, deleted_at, "
            f"legal_hold, {RESTRICTED_SQL} AS restricted, counts")


class RunError(ValueError):
    def __init__(self, message: str, status: int = 422) -> None:
        super().__init__(message)
        self.status = status


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(
        timezone.utc)


def period_key(start: datetime, end: datetime) -> str:
    fmt = "%Y%m%dT%H%MZ"
    return f"{_utc(start).strftime(fmt)}-{_utc(end).strftime(fmt)}"


def clean_counts(counts: Optional[Mapping[str, Any]]) -> dict[str, float]:
    """Numbers only, under short id-like names: never a finding's text."""
    out: dict[str, float] = {}
    for name, value in (counts or {}).items():
        part(name, "count name")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise RunError(f"count {name!r} must be a number")
        out[str(name)] = value
    if len(out) > 64:
        raise RunError("at most 64 counts per run")
    return out


def open_run(connection: Any, store: VigilStore, *, org_id: str, project_id: str, task_id: str,
             period_start: datetime, period_end: datetime, version: int = 1,
             retention_days: Optional[int] = None, run_id: Optional[str] = None,
             restricted: bool = False, now: Optional[datetime] = None) -> RunFolder:
    """Index a new run (status running) and hand back its folder to write into. The expiry is
    fixed now, from the org's retention (a task's ask, at most the ceiling). `restricted`: the
    run's scope includes a restricted region group, so its content needs vigil:restricted_read."""
    if _utc(period_end) < _utc(period_start):
        raise RunError("the period ends before it starts")
    days = settings_store.retention_days(connection, org_id, retention_days)
    created = _utc(now or datetime.now(timezone.utc))
    expires = created + timedelta(days=days)
    rid = run_id or f"vr_{uuid.uuid4().hex[:20]}"
    prefix = run_prefix(org_id, task_id, period_key(period_start, period_end), rid)
    connection.execute(text(
        "INSERT INTO vigil_runs (run_id, org_id, project_id, task_id, period_start, period_end, "
        "version, status, store_uri, created_at, expires_at, restricted) VALUES (:r, :o, :p, :t, "
        ":ps, :pe, :v, 'running', :u, :c, :e, :x)"),
        {"r": rid, "o": org_id, "p": project_id, "t": task_id, "ps": _utc(period_start),
         "pe": _utc(period_end), "v": int(version), "u": store.uri(prefix), "c": created,
         "e": expires, "x": bool(restricted)})
    return RunFolder(store, prefix, run_id=rid, org_id=org_id, task_id=task_id,
                     period=period_key(period_start, period_end), created_at=created,
                     expires_at=expires)


def complete(connection: Any, folder: RunFolder, *, counts: Optional[Mapping[str, Any]] = None,
             status: str = "complete") -> dict[str, Any]:
    """Seal the folder (manifest.json) and record its file count, bytes, checksum and counts."""
    if status not in ("complete", "failed"):
        raise RunError("a run ends complete or failed")
    manifest = folder.manifest if folder.sealed else folder.seal()
    # No counts given: keep what the run's steps recorded while it ran (add_counts).
    done = connection.execute(text(
        "UPDATE vigil_runs SET status = :s, file_count = :n, bytes = :b, checksum = :k, "
        "counts = COALESCE(CAST(:c AS jsonb), counts) WHERE run_id = :r AND status = 'running' "
        "RETURNING run_id"),
        {"s": status, "n": len(manifest.files), "b": manifest.bytes, "k": manifest.checksum,
         "c": None if counts is None else json.dumps(clean_counts(counts)),
         "r": manifest.run_id}).first()
    if done is None:
        raise RunError("the run is not running (already ended or deleted)", 409)
    return get(connection, manifest.run_id)


def _shape(r: Mapping[str, Any]) -> dict[str, Any]:
    def iso(v: Any) -> Optional[str]:
        return v.isoformat() if v is not None else None

    out = {k: r[k] for k in ("run_id", "org_id", "project_id", "task_id", "version", "status",
                             "store_uri", "file_count", "bytes", "checksum", "legal_hold",
                             "restricted")}
    out.update({k: iso(r[k]) for k in ("period_start", "period_end", "created_at", "expires_at",
                                        "deleted_at")})
    out["bytes"] = int(out["bytes"])
    out["counts"] = dict(r["counts"] or {})
    out["available"] = r["deleted_at"] is None
    out["tombstone"] = None if r["deleted_at"] is None else {
        "deleted_at": iso(r["deleted_at"]), "by": "retention"}
    # Never hand the browser a store location: the console reads files through the API.
    out.pop("store_uri")
    return out


def get(connection: Any, run_id: str, *, org_id: Optional[str] = None) -> Optional[dict]:
    sql = f"SELECT {_COLUMNS} FROM vigil_runs WHERE run_id = :r"
    args: dict[str, Any] = {"r": run_id}
    if org_id is not None:
        sql += " AND org_id = :o"
        args["o"] = org_id
    r = connection.execute(text(sql), args).mappings().first()
    return _shape(r) if r else None


def row(connection: Any, run_id: str, *, org_id: Optional[str] = None) -> Optional[dict]:
    """The raw index row (with store_uri), for the engine only."""
    sql = f"SELECT {_COLUMNS} FROM vigil_runs WHERE run_id = :r"
    args: dict[str, Any] = {"r": run_id}
    if org_id is not None:
        sql += " AND org_id = :o"
        args["o"] = org_id
    r = connection.execute(text(sql), args).mappings().first()
    return dict(r) if r else None


def list_runs(connection: Any, org_id: str, *, project_id: Optional[str] = None,
              task_id: Optional[str] = None, status: Optional[str] = None,
              include_deleted: bool = True, include_restricted: bool = True,
              limit: int = 100) -> list[dict]:
    """The index, newest period first. `include_restricted=False` leaves out runs whose scope
    includes a restricted region group (a caller without vigil:restricted_read)."""
    where, args = ["org_id = :o"], {"o": org_id, "l": max(1, min(int(limit), 500))}
    if not include_restricted:
        where.append(f"NOT {RESTRICTED_SQL}")
    if project_id:
        where.append("project_id = :p")
        args["p"] = project_id
    if task_id:
        where.append("task_id = :t")
        args["t"] = task_id
    if status:
        if status not in STATUSES:
            raise RunError(f"status is one of {', '.join(STATUSES)}")
        where.append(f"{STATUS_SQL} = :s")
        args["s"] = status
    if not include_deleted:
        where.append("deleted_at IS NULL")
    rows = connection.execute(text(
        f"SELECT {_COLUMNS} FROM vigil_runs WHERE {' AND '.join(where)} "
        "ORDER BY period_start DESC, version DESC, created_at DESC LIMIT :l"), args).mappings()
    return [_shape(r) for r in rows]


def folder_of(settings: Any, run: Mapping[str, Any], *, store: Optional[VigilStore] = None
              ) -> tuple[VigilStore, str]:
    """The store and folder prefix of an index row (refuses a deleted run)."""
    if run.get("deleted_at") is not None:
        raise RunError("the run's files were deleted by retention", 410)
    try:
        return store_for_uri(settings, str(run["store_uri"]), store=store)
    except StoreError as error:
        raise RunError(str(error), 409) from None


def set_legal_hold(connection: Any, run_id: str, *, org_id: str, on: bool) -> Optional[dict]:
    """Hold (or release) a run's folder from retention. Row-locked: a sweep deleting this run
    waits for the change, and a held run is never deleted (retention.sweep re-reads it locked)."""
    r = connection.execute(text(
        "SELECT run_id, deleted_at FROM vigil_runs WHERE run_id = :r AND org_id = :o FOR UPDATE"),
        {"r": run_id, "o": org_id}).first()
    if r is None:
        return None
    if r[1] is not None:
        raise RunError("the run's files were already deleted by retention", 410)
    connection.execute(text("UPDATE vigil_runs SET legal_hold = :h WHERE run_id = :r"),
                       {"h": bool(on), "r": run_id})
    return get(connection, run_id)


# ── during a run (S4: the pipeline writes the folder over several workflow steps) ─────────────

def next_version(connection: Any, org_id: str, task_id: str, period_start: datetime,
                 period_end: datetime) -> int:
    """The next report version for a task's period: v1, then v2 for a rerun, ..."""
    got = connection.execute(text(
        "SELECT COALESCE(max(version), 0) FROM vigil_runs WHERE org_id = :o AND task_id = :t "
        "AND period_start = :ps AND period_end = :pe"),
        {"o": org_id, "t": task_id, "ps": _utc(period_start), "pe": _utc(period_end)}).scalar()
    return int(got or 0) + 1


def add_counts(connection: Any, run_id: str, counts: Mapping[str, Any]) -> dict[str, float]:
    """Merge numbers into a running run's counts (the console shows them while it runs)."""
    clean = clean_counts(counts)
    got = connection.execute(text(
        "UPDATE vigil_runs SET counts = counts || CAST(:c AS jsonb) "
        "WHERE run_id = :r AND status = 'running' RETURNING counts"),
        {"c": json.dumps(clean), "r": run_id}).scalar()
    if got is None:
        raise RunError("the run is not running (already ended or deleted)", 409)
    return dict(got)


def reopen(connection: Any, settings: Any, run_id: str, *,
           store: Optional[VigilStore] = None) -> RunFolder:
    """A running run's folder, to write more files into from a later step (any process).

    The manifest is not carried between steps: ``seal_listing`` rebuilds it from what the
    folder holds when the run ends."""
    r = row(connection, run_id)
    if r is None:
        raise RunError("no such Vigil run", 404)
    if r["status"] != "running":
        raise RunError(f"the Vigil run is {r['status']}; its folder is sealed", 409)
    chosen, prefix = folder_of(settings, r, store=store)
    return RunFolder(chosen, prefix, run_id=r["run_id"], org_id=r["org_id"],
                     task_id=r["task_id"], period=prefix.split("/")[2],
                     created_at=r["created_at"], expires_at=r["expires_at"])


def amend_open(connection: Any, settings: Any, run_id: str, *,
               store: Optional[VigilStore] = None) -> RunFolder:
    """A COMPLETE run's folder, opened to ADD files (S5: a root cause investigated on demand
    after the run ended, and the report version that carries it). Nothing already in the folder
    is changed: ``amend_close`` re-seals the manifest over every file, old and new, and records
    the new count, bytes and checksum. A running run is reopened as usual; a failed or deleted
    one cannot be amended."""
    r = connection.execute(text(
        f"SELECT {_COLUMNS} FROM vigil_runs WHERE run_id = :r FOR UPDATE"),
        {"r": run_id}).mappings().first()
    if r is None:
        raise RunError("no such Vigil run", 404)
    if r["status"] == "running":
        return reopen(connection, settings, run_id, store=store)
    if r["status"] != "complete" or r["deleted_at"] is not None:
        raise RunError(f"the Vigil run is {r['status']}; only a complete run can be amended", 409)
    chosen, prefix = folder_of(settings, dict(r), store=store)
    return RunFolder(chosen, prefix, run_id=r["run_id"], org_id=r["org_id"],
                     task_id=r["task_id"], period=prefix.split("/")[2],
                     created_at=r["created_at"], expires_at=r["expires_at"])


def amend_close(connection: Any, folder: RunFolder) -> Optional[dict]:
    """Re-seal an amended complete run (see ``amend_open``); a running run is left to its own
    end. Returns the run as indexed now."""
    r = row(connection, folder.manifest.run_id) or {}
    if r.get("status") != "complete":
        return r or None
    seal_listing(folder)
    manifest = folder.seal()
    connection.execute(text(
        "UPDATE vigil_runs SET file_count = :n, bytes = :b, checksum = :k WHERE run_id = :r"),
        {"n": len(manifest.files), "b": manifest.bytes, "k": manifest.checksum,
         "r": manifest.run_id})
    return get(connection, manifest.run_id)


def bump_version(connection: Any, run_id: str) -> int:
    """Give a run the NEXT report version of its period (S5: the report re-rendered with root
    causes is v2 of the period when the first was v1; a later rerun then takes v3)."""
    r = connection.execute(text(
        "SELECT org_id, task_id, period_start, period_end FROM vigil_runs WHERE run_id = :r "
        "FOR UPDATE"), {"r": run_id}).mappings().first()
    if r is None:
        raise RunError("no such Vigil run", 404)
    connection.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"),
                       {"k": f"vigil.version:{r['org_id']}:{r['task_id']}"})
    v = next_version(connection, r["org_id"], r["task_id"], r["period_start"], r["period_end"])
    # The counts say the same version as the run (re-test after #549: counts said 1 while the
    # report's versions menu said v3; a complete run's other counts stay sealed).
    connection.execute(text(
        "UPDATE vigil_runs SET version = :v, counts = COALESCE(counts, '{}'::jsonb) "
        "|| jsonb_build_object('report_version', CAST(:v AS int)) WHERE run_id = :r"),
        {"v": v, "r": run_id})
    return v


def seal_listing(folder: RunFolder) -> None:
    """Fill the folder's manifest from every file it holds (each hashed as it is read back),
    so ``complete`` seals exactly what the steps wrote."""
    import hashlib

    from .store import join as _join
    from .store.manifest import NAME

    files = []
    base = folder.prefix + "/"
    for item in folder.store.list(folder.prefix):
        rel = item.key[len(base):] if item.key.startswith(base) else item.key
        if rel == NAME:
            continue
        h, size = hashlib.sha256(), 0
        for chunk in folder.store.get(_join(folder.prefix, rel)):
            h.update(chunk)
            size += len(chunk)
        files.append({"path": rel, "sha256": h.hexdigest(), "bytes": size})
    folder.manifest.files = files


def increment_counts(connection: Any, run_id: str, deltas: Mapping[str, Any]) -> None:
    """Add to a running run's counts atomically (for_each bodies finish in any order, in any
    process: each adds its own numbers under the row lock)."""
    clean = clean_counts(deltas)
    for name, delta in clean.items():
        connection.execute(text(
            "UPDATE vigil_runs SET counts = counts || jsonb_build_object(CAST(:k AS text), "
            "COALESCE((counts->>CAST(:k AS text))::numeric, 0) + :d) "
            "WHERE run_id = :r AND status = 'running'"), {"k": name, "d": delta, "r": run_id})


#: The run's agent spend in ``vigil_runs.counts`` (numbers only): every agent of the run, and
#: per kind. Always RECOMPUTED from the agent runs themselves (jobs.spent_on: cumulative across
#: attempts, retries, final-answer and correction turns), never incremented, so nothing is
#: counted twice and an Investigate made after the run is in the totals.
SPEND_KINDS = (("agent", ""), ("validator", "val:"), ("root_cause", "rc:"),
               ("investigate", "investigate:"), ("weekly_analysis", "weekly:"))

#: The workflow steps of a Vigil run, in order, and the agent work each one may start (by job
#: key family). Every other step is statistics only and never calls a model. ``investigate``
#: (on-demand root cause) belongs to no step: it is shown after them.
STEP_COSTS: tuple[tuple[str, Optional[str]], ...] = (
    ("scope", None), ("collect_region", None), ("fan_in", None), ("validate", "val:"),
    ("impact", None), ("root_cause", "rc:"), ("render", "weekly:"), ("publish", None),
    ("learn", None), ("investigate", "investigate:"))


def step_costs(spent: Mapping[str, Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """Per step: agent calls, tokens in and out, dollars (``spent``: prefix -> jobs.spent_on)."""
    out = {}
    for step, prefix in STEP_COSTS:
        got = spent.get(prefix or "", {}) if prefix else {}
        out[step] = {"calls": int(got.get("runs") or 0), "tokens_in": int(got.get("tokens_in") or 0),
                     "tokens_out": int(got.get("tokens_out") or 0),
                     "usd": round(float(got.get("usd") or 0), 6)}
    return out


def refresh_spend(connection: Any, project_id: str, run_id: str) -> dict[str, Any]:
    """Set ``agent_usd``/``agent_tokens``/``agent_runs`` and ``validator_*``, ``root_cause_*``,
    ``investigate_*`` (``_usd``, ``_tokens``) on a running or complete run from its agent runs."""
    from . import jobs

    out: dict[str, Any] = {}
    if connection is None:
        return out
    spent: dict[str, Mapping[str, Any]] = {}
    for kind, part in SPEND_KINDS:
        got = jobs.spent_on(connection, project_id, f"{run_id}:{part}")
        spent[part] = got
        out[f"{kind}_usd"] = round(float(got["usd"]), 6)
        out[f"{kind}_tokens"] = int(got["tokens"])
        if kind == "agent":
            out["agent_runs"] = int(got["runs"])
    # Per workflow step (the run JSON's weekly roll-up, the run view and the report appendix),
    # as flat numbers: the index holds numbers only (step_<step>_calls/_tokens_in/_tokens_out/
    # _usd).
    per = step_costs(spent)
    for step, c in per.items():
        for k, v in c.items():
            out[f"step_{step}_{k}"] = v
    connection.execute(text(
        "UPDATE vigil_runs SET counts = counts || CAST(:c AS jsonb) "
        "WHERE run_id = :r AND status IN ('running', 'complete')"),
        {"c": json.dumps(out), "r": run_id})
    return {**out, "step_costs": per}


def step_costs_of(counts: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """The per-step costs back from a run's flat counts (``step_<step>_<field>``)."""
    out: dict[str, dict[str, Any]] = {}
    for step, _prefix in STEP_COSTS:
        if f"step_{step}_calls" in (counts or {}):
            out[step] = {k: counts.get(f"step_{step}_{k}", 0)
                         for k in ("calls", "tokens_in", "tokens_out", "usd")}
    return out


def held_in_project(connection: Any, project_id: str) -> list[str]:
    """The project's runs on legal hold whose files still exist (a project delete must not take
    them)."""
    return [str(r) for r in connection.execute(text(
        "SELECT run_id FROM vigil_runs WHERE project_id = :p AND legal_hold "
        "AND deleted_at IS NULL ORDER BY created_at"), {"p": project_id}).scalars()]


def record_groups(connection: Any, run_id: str, groups: Any) -> None:
    """The region groups a run's scope covers (names), for the read-time restricted check."""
    for g in sorted({str(x) for x in groups or () if x}):
        connection.execute(text(
            "INSERT INTO vigil_run_groups (run_id, group_name) VALUES (:r, :g) "
            "ON CONFLICT DO NOTHING"), {"r": run_id, "g": g})
