"""A build's files are sealed at rest (BOSSAPP-1522 part 2, services/build_files.py).

Each test fails without the behaviour it names:
  * encryption off: nothing changes — the keys are merged into finalize_ctx and read from there;
  * encryption on: a write seals the files (no plaintext in the row), finalize_ctx carries none
    of the three keys, and the summary a list reads has the same shape — capped, without the plan;
  * a legacy row is moved by its next write and by the resumable migration, never twice;
  * a sealed row stays readable with encryption turned off, and a tampered one refuses to open;
  * the summary is capped (design §4.1);
  * run_content:read is Owner/Admin/Operator only, and a decrypting read is audited, coalesced;
  * transcripts stay plaintext whatever the switch says (operator decision 2026-11-29).
"""
from __future__ import annotations

import json

import pytest
from sqlalchemy import text

from boss_engine.identity import key_providers as kp
from boss_engine.identity import permissions_gen as pg
from boss_engine.identity import run_content
from boss_engine.identity import run_data_keys as rdk
from boss_engine.services import build_files
from boss_engine.services.run_payload import lean_finalize_ctx

from engine.tests.identity_s5_support import ORG, base_world, db, events, s5_engine  # noqa: F401

PROJECT = "boss-dogfood"
FILES = {"saved_workspace": {"files": [{"path": "app/main.py", "content": "SECRET_SOURCE = 1\n"}],
                             "file_count": 1, "after": "implement"},
         "pending_diff": [{"path": "app/main.py", "content": "SECRET_SOURCE = 2\n"}],
         "inherited_design": {"plan": "THE PLAN TEXT", "plan_ok": True, "source": "parent"}}


@pytest.fixture()
def conn(db, tmp_path, monkeypatch):  # noqa: F811
    base_world(db)
    db.execute(text("DELETE FROM run_data_keys"))
    db.execute(text("DELETE FROM run_data_master_keys"))
    monkeypatch.setenv(kp.KEYRING_DIR_ENV, str(tmp_path / "keys"))
    monkeypatch.setattr(rdk, "_default_keyring", None)
    rdk.forget()
    run_content.forget()
    yield db
    rdk.forget()


def _run(c, run_id="crun_sealed1", fctx=None):
    c.execute(text("INSERT INTO code_task_runs (id, project_id, title, finalize_ctx) "
                   "VALUES (:i, :p, 't', CAST(:f AS JSONB))"),
              {"i": run_id, "p": PROJECT, "f": json.dumps(fctx or {"root_run_id": run_id})})
    return run_id


def _row(c, run_id):
    return dict(c.execute(text("SELECT id, project_id, finalize_ctx, finalize_files_enc, finalize_files_meta "
                               "FROM code_task_runs WHERE id = :i"), {"i": run_id}).mappings().one())


def _lean(c, run_id, **kw):
    return c.execute(text("SELECT " + lean_finalize_ctx(**kw) + " FROM code_task_runs WHERE id = :i"),
                     {"i": run_id}).scalar_one()


def test_with_encryption_off_nothing_changes(conn, monkeypatch):
    monkeypatch.delenv(build_files.ENCRYPTION_ENV, raising=False)
    run_id = _run(conn)
    build_files.put(conn, run_id, FILES)
    row = _row(conn, run_id)
    assert row["finalize_ctx"]["pending_diff"] == FILES["pending_diff"] and row["finalize_files_enc"] is None
    assert build_files.files_of(row, conn) == FILES
    assert build_files.hold_out({"a": 1, **FILES}) == ({"a": 1, **FILES}, {})
    build_files.put(conn, run_id, {"pending_diff": None})
    assert "pending_diff" not in _row(conn, run_id)["finalize_ctx"]


def test_with_encryption_on_the_files_are_sealed_and_lists_keep_their_shape(conn, monkeypatch):
    monkeypatch.setenv(build_files.ENCRYPTION_ENV, "on")
    run_id = _run(conn)
    build_files.put(conn, run_id, FILES)
    row = _row(conn, run_id)
    assert not {"saved_workspace", "pending_diff", "inherited_design"} & set(row["finalize_ctx"])
    blob = bytes(row["finalize_files_enc"])
    assert b"SECRET_SOURCE" not in blob and b"THE PLAN" not in blob and b"app/main.py" not in blob
    assert build_files.files_of(row, conn) == FILES
    assert build_files.files_of({"id": run_id, "finalize_ctx": {}}, conn) == FILES   # loaded without meta
    lean = _lean(conn, run_id)
    assert lean["pending_diff"] == [{"path": "app/main.py", "bytes": 18}]
    assert lean["inherited_design"] == {"plan_ok": True, "source": "parent", "has_plan": True}
    assert "saved_workspace" not in lean and "sealed" not in lean
    assert _lean(conn, run_id, workspace_paths=True)["saved_workspace"] == {
        "file_count": 1, "files": [{"path": "app/main.py"}]}
    assert "THE PLAN" not in json.dumps(lean) and "SECRET_SOURCE" not in json.dumps(row["finalize_files_meta"])
    build_files.put(conn, run_id, {"pending_diff": None})
    assert set(build_files.files_of(_row(conn, run_id), conn)) == {"saved_workspace", "inherited_design"}


def test_a_legacy_row_moves_on_its_next_write_and_by_the_resumable_migration(conn, monkeypatch):
    legacy = _run(conn, "crun_legacy1", {"root_run_id": "crun_legacy1", **FILES})
    other = _run(conn, "crun_legacy2", {"root_run_id": "crun_legacy2", "pending_diff": FILES["pending_diff"]})
    monkeypatch.setenv(build_files.ENCRYPTION_ENV, "on")
    assert build_files.files_of(_row(conn, legacy), conn) == FILES         # readable before it moves
    build_files.put(conn, legacy, {"pending_diff": [{"path": "b.py", "content": "x"}]})
    moved = _row(conn, legacy)
    assert not {"saved_workspace", "pending_diff", "inherited_design"} & set(moved["finalize_ctx"])
    assert build_files.files_of(moved, conn)["saved_workspace"] == FILES["saved_workspace"]
    assert build_files.pending_migration(conn) >= 1
    assert build_files.migrate_batch(conn, limit=1) == 1                   # one batch, bounded
    assert build_files.files_of(_row(conn, other), conn)["pending_diff"] == FILES["pending_diff"]
    build_files.migrate_batch(conn)
    assert build_files.pending_migration(conn) == 0 and build_files.migrate_batch(conn) == 0
    assert "pending_diff" not in _row(conn, other)["finalize_ctx"]


def test_a_sealed_row_reads_with_encryption_off_and_a_tampered_one_refuses(conn, monkeypatch):
    monkeypatch.setenv(build_files.ENCRYPTION_ENV, "on")
    run_id = _run(conn)
    build_files.put(conn, run_id, FILES)
    monkeypatch.delenv(build_files.ENCRYPTION_ENV)
    assert build_files.files_of(_row(conn, run_id), conn) == FILES          # the meta says sealed
    blob = bytearray(bytes(_row(conn, run_id)["finalize_files_enc"]))
    blob[-1] ^= 1
    conn.execute(text("UPDATE code_task_runs SET finalize_files_enc = :b WHERE id = :i"),
                 {"b": bytes(blob), "i": run_id})
    with pytest.raises(rdk.RunDataKeyError):                                # never "nothing saved"
        build_files.files_of(_row(conn, run_id), conn)


def test_the_summary_is_capped_and_never_carries_content():
    many = [{"path": f"src/{i:04d}/" + "p" * 400, "content": "body"} for i in range(build_files.MAX_PATHS + 7)]
    meta = build_files.meta_of({"pending_diff": many, "saved_workspace": {"files": many},
                                "inherited_design": {"plan": "secret plan", "review": "long"}})
    assert len(meta["pending_diff"]) == build_files.MAX_PATHS and meta["pending_diff_more"] == 7
    assert meta["saved_workspace"]["more_files"] == 7
    assert max(len(f["path"]) for f in meta["pending_diff"]) == build_files.MAX_PATH_CHARS
    assert "secret plan" not in json.dumps(meta) and "body" not in json.dumps(meta)
    assert meta["inherited_design"] == {"has_plan": True}


def test_the_insert_holds_the_files_out_and_writes_them_sealed(conn, monkeypatch):
    monkeypatch.setenv(build_files.ENCRYPTION_ENV, "on")
    base, held = build_files.hold_out({"root_run_id": "x", "inherited_design": FILES["inherited_design"]})
    assert base == {"root_run_id": "x"} and held == {"inherited_design": FILES["inherited_design"]}
    run_id = _run(conn, "crun_child1", base)
    build_files.put(conn, run_id, held, project_id=PROJECT)
    assert build_files.files_of(_row(conn, run_id), conn)["inherited_design"]["plan"] == "THE PLAN TEXT"


def test_run_content_read_is_for_owner_admin_and_operator_only():
    holders = {role for role, perms in pg.ROLE_PERMISSIONS.items() if run_content.PERMISSION in perms}
    assert {"owner", "admin", "operator"} <= holders
    assert not {"viewer", "auditor"} & holders


def test_a_decrypting_read_is_audited_once_per_window(conn):
    kwargs = dict(actor_principal_id="usr_alice", scope_kind="code_task_run", scope_id="crun_x",
                  project_id=PROJECT, table="code_task_runs", column="finalize_files_enc")
    assert run_content.record_read(conn, **kwargs) is True
    assert run_content.record_read(conn, **kwargs, count=5) is False        # coalesced
    assert run_content.record_read(conn, **{**kwargs, "column": "other"}) is True
    got = events(conn, "run_data.decrypted")
    assert [e["details"]["column"] for e in got] == ["finalize_files_enc", "other"]
    assert all("SECRET" not in json.dumps(e["details"]) for e in got)


def test_transcripts_stay_plaintext_whatever_the_switch_says():
    assert run_content.transcripts_encrypted({}) is False
    assert run_content.transcripts_encrypted({run_content.TRANSCRIPTS_ENV: "on"}) is False
