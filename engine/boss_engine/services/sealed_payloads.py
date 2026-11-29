"""Workflow step outputs and inputs, run inputs, outputs and context, sealed at rest
(BOSSAPP-1522 part 2, docs/design/RUN_DATA_ENCRYPTION.md §4 rows 3-4, §5.1-§5.2).

With run data encryption on (`BOSS_RUN_DATA_ENCRYPTION=on`) each of these JSONB columns keeps,
in plaintext, only its ALLOWLIST — the control keys the scheduler joins on in SQL, capped and
redacted where they are free text (design §4.1), marked `"_sealed": true` — and the WHOLE value
is sealed beside it in `<column>_enc` (AES-256-GCM under the run's data key, AAD = table, column,
row, project). Off, nothing changes: the column holds the whole value, as before.

THE ONE WAY IN AND OUT (enforced by engine/tests/test_no_sql_reads_an_encrypted_column.py and
test_step_payloads_are_sealed.py):
  * `value_of(row, table, column)` — the WHOLE value of one row's column, opened in Python; what
    every reader that needs more than the control keys calls. Agents, prompts, templates, skills
    and MCP steps therefore receive exactly what they did before;
  * `write(db, table, column, row_id, value)` — replace a column's value;
  * `merge(db, table, column, row_id, patch, drop)` — the top-level `||` / `-` merge the SQL
    used to do, as a read-modify-write under the row lock;
  * `plain_of(table, column, value)` — the plaintext allowlist part (events and copies carry it).
Transcripts, the run brief (input title/directive) and conversations stay plaintext so search
across runs keeps working (operator decision 2026-11-29, design §5.7).
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Optional

SEALED = "_sealed"
#: A whole value that exists but cannot be opened right now carries this (design §12).
UNAVAILABLE = "_content_unavailable"
CAP = 200


class PayloadUnavailable(RuntimeError):
    """A sealed value could not be opened (key provider unreachable, key gone, damaged row).
    `transient`: asking again later may work. Never carries content."""

    def __init__(self, code: str, *, transient: bool = False):
        super().__init__(f"sealed run data cannot be opened right now ({code})")
        self.code = code
        self.transient = transient


def _capped(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    from .redaction import redact

    cleaned, _ = redact(value)
    return cleaned[:CAP]


def _small(value: Any, limit: int = 2000) -> Any:
    """A structured control value kept whole only while it is small (ids, flags): never a blob."""
    try:
        return value if len(json.dumps(value, default=str)) <= limit else None
    except (TypeError, ValueError):
        return None


#: Step OUTPUT keys SQL reads, filters or merges on (the inventory of design §5.1, review of #404):
#: ids and flags kept as they are, free text capped and redacted, nested values to their ids.
_STEP_OUTPUT_KEEP = (
    "code_task_run_id", "launched_code_task_run_id", "run_id", "build_run_id", "meeting_run_id",
    "discovery_id", "base_run_id", "waiting_on_person", "recovery_resume_on_update",
    "tolerated_by_join", "error_path_taken", "for_each_failed", "status", "skipped_by",
    "pull_request_url", "capability", "stack_target_id", "stack_deployment_id", "commit",
    "pass_one_head_sha", "rejected_by_approver", "skipped_by_operator", "not_run_released",
    "spec_decision_id", "decision_id", "act_id", "outcome", "refused_decision_id",
    "minutes_artifact_id", "report_artifact_id", "agent_run_id", "preview_id",
    "child_workflow_run_id", "retried_from_code_task_run_id", "resumed_from_code_task_run_id",
    "preview_repair_build_id", "spec_gate_checked", "advisory_failed", "awaited_status",
)
_STEP_OUTPUT_TEXT = ("note", "skip_reason", "error", "retried_by", "approved_by", "spec_approved_by")
_STEP_OUTPUT_NESTED = {
    "await": ("kind", "id", "decision_id"),
    "meeting": ("run_id",),
    "discovery": ("run_id",),
    "self_fix": ("id",),
    "deploy_failure": ("target_id", "commit"),
    "merge": ("pull_request_number", "pull_request_url"),
    "redeploy": ("build_run_id", "attempt"),
}


def _step_output_plain(value: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k in _STEP_OUTPUT_KEEP:
        if k in value:
            kept = _small(value[k])
            if kept is not None or value[k] is None:
                out[k] = kept
    for k in _STEP_OUTPUT_TEXT:
        if k in value:
            out[k] = _capped(value[k])
    for k, fields in _STEP_OUTPUT_NESTED.items():
        v = value.get(k)
        if isinstance(v, Mapping):
            out[k] = {f: _small(v[f]) for f in fields if f in v}
        elif k in value and not isinstance(v, (dict, list)):
            out[k] = _small(v)
    if "waiting" in value:                        # its sentence is a person's next step
        w = value["waiting"]
        out["waiting"] = {"sentence": _capped(w.get("sentence"))} if isinstance(w, Mapping) else _small(w)
    if "ran_as" in value:
        out["ran_as"] = _small(value["ran_as"], 600)
    if "deploy_fixes" in value:                   # SQL asks only whether there are any
        fixes = value["deploy_fixes"]
        out["deploy_fixes"] = len(fixes) if isinstance(fixes, list) else bool(fixes)
    return out


_STEP_INPUT_KEEP = ("for_each", "item_index", "item_count")

#: The run BRIEF stays plaintext so the run search across runs keeps working (design §5.7), and
#: the routing keys SQL joins on.
_RUN_INPUT_KEEP = (
    "title", "directive", "short_title", "work_kind", "source_ref", "source_url", "repository",
    "incident_id", "app_key", "exception_group_id", "adopt_code_task_run_id", "adopt_decision_id",
    "adopt_meeting_run_id", "trigger", "ticket",
)


def _keep(value: Mapping[str, Any], keys: Iterable[str]) -> dict[str, Any]:
    return {k: value[k] for k in keys if k in value}


@dataclass(frozen=True)
class Spec:
    scope_col: str                    # the column holding the run whose data key seals it

    def plain(self, table: str, column: str, value: Mapping[str, Any]) -> dict[str, Any]:
        if (table, column) == ("workflow_step_runs", "output"):
            return _step_output_plain(value)
        if (table, column) == ("workflow_step_runs", "input"):
            return _keep(value, _STEP_INPUT_KEEP)
        if (table, column) == ("workflow_runs", "input"):
            return _keep(value, _RUN_INPUT_KEEP)
        if (table, column) == ("workflow_runs", "pins"):
            # A test run's pinned outputs (copies of earlier steps' outputs): which steps, never what.
            return {step: {} for step in value}
        # A run's output and context are its steps' outputs merged: their control keys.
        return _step_output_plain(value)


SPECS: dict[tuple[str, str], Spec] = {
    ("workflow_step_runs", "output"): Spec("workflow_run_id"),
    ("workflow_step_runs", "input"): Spec("workflow_run_id"),
    ("workflow_runs", "input"): Spec("id"),
    ("workflow_runs", "output"): Spec("id"),
    ("workflow_runs", "context"): Spec("id"),
    ("workflow_runs", "pins"): Spec("id"),
}
SCOPE = "workflow_run"


def sealing() -> bool:
    from ..identity.run_data_keys import encryption_on

    return encryption_on()


def _spec(table: str, column: str) -> Spec:
    try:
        return SPECS[(table, column)]
    except KeyError:
        raise ValueError(f"{table}.{column} is not a sealed payload column") from None


def _j(value: Any, default: Any) -> Any:
    if value is None:
        return default
    if isinstance(value, (str, bytes, bytearray)):
        try:
            return json.loads(value)
        except (TypeError, ValueError):
            return default
    return value


def plain_of(table: str, column: str, value: Any) -> Any:
    """The plaintext part of a value: everything when encryption is off (nothing is sealed),
    else the allowlist. What a COPY of a payload outside its column (an event, a learning
    record) may carry."""
    if not sealing() or not isinstance(value, Mapping):
        return value
    return _spec(table, column).plain(table, column, value)


def is_sealed(value: Any) -> bool:
    return isinstance(value, Mapping) and bool(value.get(SEALED))


def _seal(db: Any, table: str, column: str, row_id: str, project_id: str, scope_id: str, value: Any) -> bytes:
    from ..identity import run_data_keys as rdk

    key = rdk.data_key(db, scope_kind=SCOPE, scope_id=scope_id, project_id=project_id)
    return rdk.seal(key, json.dumps(value, separators=(",", ":"), default=str).encode("utf-8"),
                    table=table, column=column, row_id=row_id)


def _open(db: Any, table: str, column: str, row_id: str, project_id: str, scope_id: str, blob: Any) -> Any:
    from ..identity import run_data_keys as rdk

    try:
        key = rdk.data_key(db, scope_kind=SCOPE, scope_id=scope_id, project_id=project_id, create=False)
        if key is None:
            raise rdk.RunDataKeyError("no_data_key", row_specific=True)
        return json.loads(rdk.open_sealed(key, bytes(blob), table=table, column=column, row_id=row_id))
    except rdk.RunDataKeyError as exc:
        raise PayloadUnavailable(exc.code, transient=exc.transient) from None


def stored(db: Any, table: str, column: str, *, row_id: str, project_id: str, scope_id: str,
           value: Any) -> tuple[Any, Optional[bytes]]:
    """(what the column stores, what `<column>_enc` stores) for a write of `value`. Off: the
    value whole and NULL. On: the allowlist marked sealed, and the whole value sealed."""
    if not sealing() or not isinstance(value, Mapping):
        return value, None
    spec = _spec(table, column)
    try:
        enc = _seal(db, table, column, row_id, project_id, scope_id, value)
    except Exception as exc:  # noqa: BLE001 — RunDataKeyError: no key to seal with right now
        raise PayloadUnavailable(str(getattr(exc, "code", type(exc).__name__)),
                                 transient=bool(getattr(exc, "transient", False))) from None
    return {**spec.plain(table, column, value), SEALED: True}, enc


def _row_ctx(db: Any, table: str, column: str, row: Mapping[str, Any]) -> tuple[str, str, str]:
    spec = _spec(table, column)
    row_id = str(row.get("id") or "")
    project_id = row.get("project_id")
    scope_id = row.get(spec.scope_col)
    if not (row_id and project_id and scope_id):
        if not row_id:
            raise ValueError(f"{table}.{column} is sealed: the reader must select the row's id with it")
        from sqlalchemy import text

        sql = text(f"SELECT project_id, {spec.scope_col} AS scope FROM {table} WHERE id = :i")
        if db is not None:
            got = db.execute(sql, {"i": row_id}).mappings().first()
        else:
            from ..db import begin

            with begin() as own:
                got = own.execute(sql, {"i": row_id}).mappings().first()
        if got is None:
            raise PayloadUnavailable("row_missing")
        project_id, scope_id = got["project_id"], got["scope"]
    return row_id, str(project_id), str(scope_id)


def value_of(row: Mapping[str, Any], table: str, column: str, *, db: Any = None,
             default: Any = None, strict: bool = True) -> Any:
    """The WHOLE value of `row[column]`. A plaintext (never sealed) value is returned as it is.
    A sealed one is opened from `row[column + '_enc']`, fetched by id when the reader did not
    select it. `strict`: a value that cannot be opened raises PayloadUnavailable (an engine
    reader must not act on part of it); not strict, it comes back as the allowlist marked
    UNAVAILABLE (a view that says so)."""
    default = {} if default is None else default
    value = _j(row.get(column), default)
    if not is_sealed(value):
        return value
    enc_key = f"{column}_enc"
    try:
        row_id, project_id, scope_id = _row_ctx(db, table, column, row)
        blob = row.get(enc_key) if enc_key in row else None
        if blob is None:
            blob = _fetch_enc(db, table, column, row_id)
        if blob is None:
            raise PayloadUnavailable("sealed_value_missing")
        return _open(db, table, column, row_id, project_id, scope_id, blob)
    except PayloadUnavailable as exc:
        if strict:
            raise
        return {**{k: v for k, v in value.items() if k != SEALED}, UNAVAILABLE: exc.code}


def _fetch_enc(db: Any, table: str, column: str, row_id: str) -> Optional[bytes]:
    from sqlalchemy import text

    sql = text(f"SELECT {column}_enc FROM {table} WHERE id = :i")
    if db is not None:
        return db.execute(sql, {"i": row_id}).scalar()
    from ..db import begin

    with begin() as own:
        return own.execute(sql, {"i": row_id}).scalar()


def write(db: Any, table: str, column: str, row_id: str, value: Any, *,
          project_id: Optional[str] = None, scope_id: Optional[str] = None) -> None:
    """Replace one row's column with `value` (the whole value), sealed when encryption is on. A
    row sealed earlier and written with encryption off is written back plaintext, its sealed copy
    cleared: one copy of the value at a time."""
    from sqlalchemy import text

    if project_id is None or scope_id is None:
        row_id, project_id, scope_id = _row_ctx(db, table, column, {"id": row_id})
    plain, enc = stored(db, table, column, row_id=row_id, project_id=project_id, scope_id=scope_id,
                        value=value)
    db.execute(text(f"UPDATE {table} SET {column} = CAST(:v AS JSONB), {column}_enc = :e WHERE id = :i"),
               {"v": json.dumps(plain, default=str), "e": enc, "i": row_id})


def merge(db: Any, table: str, column: str, row_id: str, patch: Optional[Mapping[str, Any]] = None,
          drop: Iterable[str] = ()) -> dict[str, Any]:
    """`column = (column - drop…) || patch`, the top-level merge the SQL did, for one row: a
    read-modify-write under the row's lock when the row is (or will be) sealed; the same single
    SQL statement as before when it is not. Returns the whole merged value."""
    from sqlalchemy import text

    drop = [str(k) for k in drop]
    patch = dict(patch or {})
    spec = _spec(table, column)
    row = db.execute(text(f"SELECT id, project_id, {spec.scope_col} AS scope, {column}, {column}_enc "
                          f"FROM {table} WHERE id = :i FOR UPDATE"), {"i": row_id}).mappings().first()
    if row is None:
        return {}
    if not sealing() and row[f"{column}_enc"] is None:
        minus = "".join(" - CAST(:d%d AS TEXT)" % i for i in range(len(drop)))
        params = {"p": json.dumps(patch, default=str), "i": row_id, **{f"d{i}": k for i, k in enumerate(drop)}}
        got = db.execute(text(f"UPDATE {table} SET {column} = (COALESCE({column}, '{{}}'::jsonb){minus}) "
                              f"|| CAST(:p AS JSONB) WHERE id = :i RETURNING {column}"), params).scalar()
        return _j(got, {})
    whole = value_of({**dict(row), spec.scope_col: row["scope"]}, table, column, db=db)
    whole = {k: v for k, v in (whole or {}).items() if k not in drop}
    whole.update(patch)
    write(db, table, column, row_id, whole, project_id=str(row["project_id"]), scope_id=str(row["scope"]))
    return whole


__all__ = ["SEALED", "SPECS", "UNAVAILABLE", "PayloadUnavailable", "is_sealed", "merge", "plain_of",
           "sealing", "stored", "value_of", "write"]
