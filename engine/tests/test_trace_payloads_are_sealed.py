"""Trace payloads are sealed at rest (BOSSAPP-1522 part 2, services/trace_payloads.py).

Each test fails without the behaviour it names:
  * encryption on: a hot body, a cold object and a clipped preview hold ciphertext only, and read
    back whole; the digest is a keyed HMAC, never a plaintext SHA-256;
  * the sweep moves a sealed body to cold storage without opening it;
  * a legacy plaintext row is sealed by the resumable migration and reads back the same;
  * a tampered payload says so and never raises; off, nothing changes;
  * the span view hides a sealed body from a caller without run_content:read and audits a read.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from boss_engine.identity import key_providers as kp
from boss_engine.identity import run_content
from boss_engine.identity import run_data_keys as rdk
from boss_engine.services import build_files
from boss_engine.services import trace_payloads as tp

from engine.tests.identity_s5_support import base_world, db, events, s5_engine  # noqa: F401

PROJECT = "boss-dogfood"
VALUE = {"prompt": "THE CUSTOMER SOURCE", "answer": "the reply text"}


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


def _row(c, pid):
    return dict(c.execute(text("SELECT * FROM trace_payloads WHERE id = :i"), {"i": pid}).mappings().one())


def _store(c, value=VALUE, **kw):
    return tp.store(c, project_id=PROJECT, run_id="arun_1", span_id="s1", direction="input", value=value, **kw)


def test_a_sealed_payload_holds_ciphertext_and_reads_back_whole(conn, monkeypatch, tmp_path):
    monkeypatch.setenv(build_files.ENCRYPTION_ENV, "on")
    pid = _store(conn)
    row = _row(conn, pid)
    assert row["body"] is None and b"CUSTOMER" not in bytes(row["body_enc"])
    assert row["sha256"].startswith("hmac-sha256:")
    assert _row(conn, _store(conn))["sha256"] == row["sha256"]            # keyed, deterministic
    got = tp.load(conn, pid)
    assert got["sealed"] is True and got["body"] == VALUE
    big = {"blob": "THE CUSTOMER SOURCE " * 20000}
    backend = tp.LocalFileBackend(tmp_path / "cold")
    cold = _store(conn, big, backend=backend)
    data = backend.get(_row(conn, cold)["object_key"])
    assert data.startswith(tp.SEALED_MARKER) and b"CUSTOMER" not in data
    assert tp.load(conn, cold, backend=backend)["body"] == big
    clipped = _store(conn, big)                                            # no backend: a preview
    assert _row(conn, clipped)["clipped"] and b"CUSTOMER" not in bytes(_row(conn, clipped)["body_enc"])
    assert tp.load(conn, clipped)["body"]["_clipped"] is True


def test_the_sweep_moves_a_sealed_body_without_opening_it(conn, monkeypatch, tmp_path):
    monkeypatch.setenv(build_files.ENCRYPTION_ENV, "on")
    old = datetime.now(timezone.utc) - timedelta(days=tp.HOT_DAYS + 1)
    pid = _store(conn, now=old)
    backend = tp.LocalFileBackend(tmp_path / "cold")

    class _Same:
        def begin(self):
            import contextlib

            @contextlib.contextmanager
            def _b():
                yield conn
            return _b()

    out = tp.sweep(_Same(), backend=backend)
    assert out["moved"] >= 1
    row = _row(conn, pid)
    assert row["tier"] == "cold" and row["body_enc"] is None
    assert backend.get(row["object_key"]).startswith(tp.SEALED_MARKER)
    assert tp.load(conn, pid, backend=backend)["body"] == VALUE


def test_a_legacy_row_is_sealed_by_the_migration_and_reads_the_same(conn, monkeypatch):
    monkeypatch.delenv(build_files.ENCRYPTION_ENV, raising=False)
    pid = _store(conn)
    plain = _row(conn, pid)
    assert plain["body_enc"] is None and not plain["sha256"].startswith("hmac")   # off: as before
    monkeypatch.setenv(build_files.ENCRYPTION_ENV, "on")
    assert tp.pending_migration(conn) >= 1
    while tp.migrate_batch(conn, limit=50):
        pass
    row = _row(conn, pid)
    assert row["body"] is None and row["body_enc"] is not None
    assert tp.load(conn, pid)["body"] == VALUE and tp.pending_migration(conn) == 0


def test_a_tampered_payload_says_so_and_never_raises(conn, monkeypatch):
    monkeypatch.setenv(build_files.ENCRYPTION_ENV, "on")
    pid = _store(conn)
    blob = bytearray(bytes(_row(conn, pid)["body_enc"]))
    blob[-1] ^= 1
    conn.execute(text("UPDATE trace_payloads SET body_enc = :b WHERE id = :i"), {"b": bytes(blob), "i": pid})
    got = tp.load(conn, pid)
    assert got["body"] is None and "cannot be opened" in got["note"] and "CUSTOMER" not in json.dumps(got)


def test_the_span_view_hides_a_sealed_body_without_the_permission_and_audits_a_read(conn, monkeypatch):
    from apps.api.app.routers.traces import _gate_sealed_payloads

    monkeypatch.setenv(build_files.ENCRYPTION_ENV, "on")
    pid = _store(conn)
    span = {"run_id": "arun_1", "input": tp.load(conn, pid), "output": None}
    monkeypatch.setattr(run_content, "caller_may_read", lambda _c, project_id: (False, "usr_viewer"))
    _gate_sealed_payloads(conn, PROJECT, span)
    assert span["input"]["body"] is None and "Read run content" in span["input"]["note"]
    assert events(conn, "run_data.decrypted") == []
    span = {"run_id": "arun_1", "input": tp.load(conn, pid), "output": None}
    monkeypatch.setattr(run_content, "caller_may_read", lambda _c, project_id: (True, "usr_operator"))
    _gate_sealed_payloads(conn, PROJECT, span)
    assert span["input"]["body"] == VALUE
    (event,) = events(conn, "run_data.decrypted")
    assert event["details"]["table"] == "trace_payloads" and event["actor_principal_id"] == "usr_operator"


# ---- review of #404, carried into traces ------------------------------------------------------------

def test_a_payload_written_while_the_key_is_down_keeps_the_span_and_no_content(conn, monkeypatch):
    monkeypatch.setenv(build_files.ENCRYPTION_ENV, "on")
    monkeypatch.setattr(rdk, "data_key", lambda *a, **k: (_ for _ in ()).throw(
        rdk.RunDataKeyError("wrap_failed:unreachable", transient=True)))
    pid = _store(conn)
    row = _row(conn, pid)
    assert row["body"] is None and row["body_enc"] is None and row["seal_error"] == "wrap_failed:unreachable"
    assert "not stored" in tp.load(conn, pid)["note"]


def test_one_bad_payload_never_stalls_the_migration(conn, monkeypatch):
    monkeypatch.delenv(build_files.ENCRYPTION_ENV, raising=False)
    ids = [_store(conn, {"n": i}) for i in range(3)]
    monkeypatch.setenv(build_files.ENCRYPTION_ENV, "on")
    real = tp._seal

    def _seal(c, project_id, run_id, payload_id, raw):
        if payload_id == ids[1]:
            raise rdk.RunDataKeyError("binding_mismatch", row_specific=True)
        return real(c, project_id, run_id, payload_id, raw)

    monkeypatch.setattr(tp, "_seal", _seal)
    assert tp.migrate_batch(conn) == 2
    assert _row(conn, ids[1])["seal_error"] == "binding_mismatch" and _row(conn, ids[1])["body"] == {"n": 1}
    assert tp.pending_migration(conn) == 0 and tp.migrate_batch(conn) == 0
    monkeypatch.setattr(tp, "_seal", lambda *a: (_ for _ in ()).throw(
        rdk.RunDataKeyError("wrap_failed:unreachable", transient=True)))
    monkeypatch.delenv(build_files.ENCRYPTION_ENV)
    fresh = _store(conn, {"n": 9})
    monkeypatch.setenv(build_files.ENCRYPTION_ENV, "on")
    assert tp.migrate_batch(conn) == 0 and _row(conn, fresh)["seal_error"] is None   # paused, unmarked


def test_a_sealed_body_is_not_shown_when_its_read_cannot_be_audited(conn, monkeypatch):
    from apps.api.app.routers.traces import _gate_sealed_payloads

    monkeypatch.setenv(build_files.ENCRYPTION_ENV, "on")
    pid = _store(conn)
    span = {"run_id": "arun_1", "input": tp.load(conn, pid), "output": None}
    monkeypatch.setattr(run_content, "caller_may_read", lambda _c, project_id: (True, "usr_operator"))
    monkeypatch.setattr(run_content, "record_read", lambda *a, **k: (_ for _ in ()).throw(
        rdk.RunDataKeyError("audit_unavailable")))
    _gate_sealed_payloads(conn, PROJECT, span)
    assert span["input"]["body"] is None and "could not be audited" in span["input"]["note"]
