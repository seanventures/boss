"""A build's FILES, sealed at rest (BOSSAPP-1522 part 2, docs/design/RUN_DATA_ENCRYPTION.md §4, §5.4).

`code_task_runs.finalize_ctx` carries three keys that hold a build's files rather than facts about
it (run_payload.WORKSPACE_KEYS): the workspace saved for a resume (`saved_workspace`), the diff a
verifier or a waiver re-applies (`pending_diff`) and the design a follow-up inherits
(`inherited_design`). With run data encryption on (`BOSS_RUN_DATA_ENCRYPTION=on`) they live in
`finalize_files_enc` instead — AES-256-GCM under the run's data key (identity/run_data_keys.py),
AAD bound to the table, the column, the run and its project, zlib-compressed first — and
`finalize_files_meta` keeps the capped summary a LIST shows (paths and sizes, whether there is a
plan; §4.1). Every other key of finalize_ctx stays where it is, so its ~110 plaintext facts and
93 in-SQL merges are untouched.

THE ONE WAY IN AND OUT:
  * `files_of(run, db)`  — the three keys of one run, decrypted: sealed ones over any legacy
    plaintext ones still in finalize_ctx (a row the migration has not reached);
  * `put(db, run_id, updates)` — write some of them (None removes one); with encryption on it
    also moves any legacy plaintext keys of that row into the sealed column, so a write is a
    migration of its row;
  * `hold_out(fctx)` — split them off a finalize_ctx about to be INSERTed or rewritten whole, to
    `put` after the row exists.
  * `migrate_batch(db)` — the background migration of legacy rows (resumable: the rows are the
    state).
A test holds every other module to these (engine/tests/test_no_sql_reads_an_encrypted_column.py
and test_build_files_are_sealed.py).

With encryption OFF nothing changes: `put` merges the keys into finalize_ctx as before and
`files_of` reads them from there. A sealed row stays readable with encryption turned off (its
meta says it is sealed); only new writes stay plaintext.
"""
from __future__ import annotations

import json
import os
import zlib
from typing import Any, Mapping, Optional

from .run_payload import WORKSPACE_KEYS

ENCRYPTION_ENV = "BOSS_RUN_DATA_ENCRYPTION"
TABLE = "code_task_runs"
COLUMN = "finalize_files_enc"
SCOPE = "code_task_run"

#: finalize_files_meta caps (design §4.1): a list never carries more than this of a build's paths.
MAX_PATHS = 500
MAX_PATH_CHARS = 300
#: The design keys a list may show; the plan itself is content and stays sealed (§14, question 1).
DESIGN_META_KEYS = ("plan_ok", "source", "prd_decision_id")

_CODEC_ZLIB = b"z"


def encryption_on(environ: Optional[Mapping[str, str]] = None) -> bool:
    env = os.environ if environ is None else environ
    return (env.get(ENCRYPTION_ENV) or "").strip().lower() in ("1", "on", "true", "yes")


def _j(value: Any) -> Any:
    if isinstance(value, (str, bytes, bytearray)) and value:
        try:
            return json.loads(value)
        except (TypeError, ValueError):
            return None
    return value


def _cap(path: Any) -> Any:
    return path[:MAX_PATH_CHARS] if isinstance(path, str) else path


def meta_of(files: Mapping[str, Any]) -> dict[str, Any]:
    """The plaintext summary of sealed files: exactly what lean_finalize_ctx used to compute in
    SQL (so a list row has the same shape), capped, and never a file's content or the plan."""
    meta: dict[str, Any] = {"sealed": True}
    pending = files.get("pending_diff")
    if isinstance(pending, list):
        rows = [{"path": _cap(f.get("path")), "bytes": len(f.get("content") or "")}
                for f in pending if isinstance(f, dict)]
        meta["pending_diff"] = rows[:MAX_PATHS]
        if len(rows) > MAX_PATHS:
            meta["pending_diff_more"] = len(rows) - MAX_PATHS
    saved = files.get("saved_workspace")
    if isinstance(saved, dict):
        paths = [{"path": _cap(f.get("path"))} for f in (saved.get("files") or []) if isinstance(f, dict)]
        meta["saved_workspace"] = {"file_count": saved.get("file_count", len(paths)), "files": paths[:MAX_PATHS],
                                   **({"more_files": len(paths) - MAX_PATHS} if len(paths) > MAX_PATHS else {})}
    design = files.get("inherited_design")
    if isinstance(design, dict):
        meta["inherited_design"] = {**{k: design[k] for k in DESIGN_META_KEYS if k in design},
                                    "has_plan": bool(str(design.get("plan") or "").strip())}
    return meta


def _legacy(fctx: Any) -> dict[str, Any]:
    fctx = _j(fctx)
    return {k: fctx[k] for k in WORKSPACE_KEYS if isinstance(fctx, dict) and k in fctx}


def _key(db: Any, run_id: str, project_id: str, *, create: bool):
    from ..identity import run_data_keys as rdk

    return rdk.data_key(db, scope_kind=SCOPE, scope_id=run_id, project_id=project_id, create=create)


def _seal(db: Any, run_id: str, project_id: str, files: Mapping[str, Any]) -> bytes:
    from ..identity import run_data_keys as rdk

    plain = _CODEC_ZLIB + zlib.compress(json.dumps(files, separators=(",", ":")).encode("utf-8"), 1)
    return rdk.seal(_key(db, run_id, project_id, create=True), plain, table=TABLE, column=COLUMN, row_id=run_id)


def _open(db: Any, run_id: str, project_id: str, blob: Any) -> dict[str, Any]:
    from ..identity import run_data_keys as rdk

    key = _key(db, run_id, project_id, create=False)
    if key is None:
        raise rdk.RunDataKeyError("no_data_key", row_specific=True)
    plain = rdk.open_sealed(key, bytes(blob), table=TABLE, column=COLUMN, row_id=run_id)
    if plain[:1] != _CODEC_ZLIB:
        raise rdk.RunDataKeyError("unknown_codec", row_specific=True)
    out = json.loads(zlib.decompress(plain[1:]).decode("utf-8"))
    return out if isinstance(out, dict) else {}


def _real(db: Any) -> bool:
    """A database connection, not an in-memory test adapter (which has no sealed column)."""
    return db is not None and hasattr(db, "execute") and not hasattr(db, "get_run")


def files_of(run: Optional[Mapping[str, Any]], db: Any = None) -> dict[str, Any]:
    """The three file keys of ONE run: sealed ones (decrypted) over any legacy plaintext ones.
    Reads the sealed column by the run's id when the row has one (or may: encryption on and the
    run was loaded without its meta). `db` is the caller's connection; without one a short
    transaction of its own is used. Every failure to open is a RunDataKeyError — never an empty
    result that a resume would read as 'nothing saved'."""
    run = run or {}
    fctx = _j(run.get("finalize_ctx")) or {}
    legacy = _legacy(fctx)
    meta = _j(run.get("finalize_files_meta"))
    run_id = str(run.get("id") or "")
    if not run_id or (db is not None and not _real(db)):
        return legacy
    if isinstance(meta, dict) and not meta.get("sealed"):
        return legacy
    if meta is None and not encryption_on() and db is None:
        return legacy
    # Never cached on the run dict: a run dict crosses the API boundary, and decrypted files must
    # not ride along to a browser (the data key is cached; opening again is ~0.2 ms).
    sealed = _fetch(db, run_id) if db is not None else _fetch_own(run_id)
    return {**legacy, **sealed}


def _fetch(db: Any, run_id: str) -> dict[str, Any]:
    from sqlalchemy import text

    row = db.execute(text("SELECT project_id, finalize_files_enc FROM code_task_runs WHERE id = :id"),
                     {"id": run_id}).mappings().first()
    if row is None or row["finalize_files_enc"] is None:
        return {}
    return _open(db, run_id, row["project_id"], row["finalize_files_enc"])


def _fetch_own(run_id: str) -> dict[str, Any]:
    from ..db import begin

    with begin() as db:
        return _fetch(db, run_id)


def hold_out(fctx: Optional[Mapping[str, Any]]) -> tuple[dict[str, Any], dict[str, Any]]:
    """(finalize_ctx without the file keys, the file keys) when encryption is on, for a ctx about
    to be INSERTed or rewritten whole: write the first, then `put` the second. With encryption
    off, (fctx unchanged, {}): the keys stay in finalize_ctx as before."""
    base = dict(fctx or {})
    if not encryption_on():
        return base, {}
    held = {k: base.pop(k) for k in WORKSPACE_KEYS if k in base}
    return base, held


def put(db: Any, run_id: str, updates: Mapping[str, Any], *, project_id: Optional[str] = None) -> None:
    """Write some file keys of one run (a value of None removes that key). Encryption on: the row
    is locked, its sealed files and any legacy plaintext keys are merged with `updates`, sealed
    again, and the plaintext keys leave finalize_ctx — in one UPDATE. Off: merged into
    finalize_ctx, as before."""
    from sqlalchemy import text

    unknown = set(updates) - set(WORKSPACE_KEYS)
    if unknown:
        raise ValueError(f"not a build file key: {sorted(unknown)}")
    if not encryption_on():
        keep = {k: v for k, v in updates.items() if v is not None}
        drop = [k for k, v in updates.items() if v is None]
        db.execute(text("UPDATE code_task_runs SET finalize_ctx = (COALESCE(finalize_ctx, '{}'::jsonb) "
                        + "".join(f" - '{k}'" for k in drop) + ") || CAST(:p AS JSONB), updated_at = now() "
                        "WHERE id = :id"), {"p": json.dumps(keep), "id": run_id})
        return
    row = db.execute(text("SELECT project_id, finalize_ctx, finalize_files_enc FROM code_task_runs "
                          "WHERE id = :id FOR UPDATE"), {"id": run_id}).mappings().first()
    if row is None:
        raise ValueError(f"no build {run_id}")
    project = project_id or row["project_id"]
    current = _legacy(row["finalize_ctx"])
    if row["finalize_files_enc"] is not None:
        current.update(_open(db, run_id, project, row["finalize_files_enc"]))
    for k, v in updates.items():
        if v is None:
            current.pop(k, None)
        else:
            current[k] = v
    enc = _seal(db, run_id, project, current) if current else None
    meta = meta_of(current) if current else {"sealed": False}
    db.execute(text("UPDATE code_task_runs SET finalize_files_enc = :e, finalize_files_meta = CAST(:m AS JSONB), "
                    "finalize_ctx = COALESCE(finalize_ctx, '{}'::jsonb) - 'saved_workspace' - 'pending_diff' "
                    "- 'inherited_design', updated_at = now() WHERE id = :id"),
               {"e": enc, "m": json.dumps(meta), "id": run_id})


def migrate_batch(db: Any, *, limit: int = 200) -> int:
    """Seal up to `limit` legacy rows (file keys still plaintext in finalize_ctx), each with its
    own run's data key; returns how many. SKIP LOCKED, ordered by id: resumable and safe beside
    live writers, which already write sealed rows. Does nothing with encryption off."""
    from sqlalchemy import text

    if not encryption_on():
        return 0
    ids = db.execute(text(
        "SELECT id FROM code_task_runs WHERE finalize_ctx ?| array['saved_workspace', 'pending_diff', "
        "'inherited_design'] ORDER BY id LIMIT :n FOR UPDATE SKIP LOCKED"), {"n": int(limit)}).scalars().all()
    for run_id in ids:
        put(db, run_id, {})
    return len(ids)


def pending_migration(db: Any) -> int:
    from sqlalchemy import text

    return int(db.execute(text("SELECT count(*) FROM code_task_runs WHERE finalize_ctx ?| "
                               "array['saved_workspace', 'pending_diff', 'inherited_design']")).scalar_one())


__all__ = ["COLUMN", "ENCRYPTION_ENV", "MAX_PATHS", "encryption_on", "files_of", "hold_out", "meta_of",
           "migrate_batch", "pending_migration", "put"]
