"""Tests for BOSSAPP-1531: SIEM forwarding requires TLS and refuses private addresses unless allowed.

Covers:
  1. Plain http:// refused by default at save time AND at forwarding time.
  2. Plain http:// allowed only with explicit allow_insecure_http=True, and surfaced with
     a clear warning on GET /v1/security/siem (Govern).
  3. Private, loopback, link-local, metadata, IPv4-mapped IPv6, and DNS-rebinding private
     targets are refused by default.
  4. Cloud metadata addresses (169.254.169.254, metadata.google.internal, etc.) are ALWAYS
     refused even when an operator tries to allowlist them.
  5. Listed internal collectors (by exact host, IP, or CIDR) are explicitly allowed and forward.
  6. Allowed https:// public path forwards cleanly end-to-end.
"""
from __future__ import annotations

import json
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.pool import StaticPool

from apps.api.app.routers import gap_1249
from boss_engine.identity import siem_forward
from boss_engine.identity.siem_forward import (
    DestinationRefused,
    failures,
    forward_new,
    get_destination,
    save_destination,
    validate_destination_url,
)

ORG = "org_sec_1531"


def _sqlite_db():
    eng = create_engine(
        "sqlite:///:memory:",
        future=True,
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    with eng.begin() as conn:
        conn.execute(text("""
            CREATE TABLE identity_siem_destinations (
                org_id TEXT PRIMARY KEY,
                url TEXT NOT NULL,
                allow_insecure_http BOOLEAN NOT NULL DEFAULT 0,
                allowed_internal_collectors TEXT NOT NULL DEFAULT '[]',
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """))
        conn.execute(text("""
            CREATE TABLE identity_siem_deliveries (
                org_id TEXT NOT NULL,
                event_id INTEGER NOT NULL,
                seq INTEGER NOT NULL,
                status TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                last_error TEXT NOT NULL DEFAULT '',
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (org_id, event_id)
            )
        """))
        conn.execute(text("""
            CREATE TABLE identity_security_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                org_id TEXT NOT NULL,
                seq INTEGER NOT NULL,
                ts TEXT NOT NULL,
                stream TEXT NOT NULL DEFAULT 'security',
                event_type TEXT NOT NULL,
                outcome TEXT NOT NULL,
                actor_principal_id TEXT,
                actor_kind TEXT,
                on_behalf_of TEXT,
                grant_id TEXT,
                chain TEXT,
                token_jti TEXT,
                credential_id TEXT,
                session_ref TEXT,
                target_type TEXT,
                target_id TEXT,
                permission TEXT,
                scope TEXT,
                ip TEXT,
                user_agent TEXT,
                request_id TEXT,
                details TEXT NOT NULL DEFAULT '{}',
                prev_hash BLOB NOT NULL,
                hash BLOB NOT NULL,
                hash_alg INTEGER NOT NULL DEFAULT 1
            )
        """))
    return eng


def _insert_audit_row(conn, *, seq: int = 1, event_type: str = "user.updated") -> int:
    conn.execute(
        text(
            "INSERT INTO identity_security_events "
            "(org_id, seq, ts, stream, event_type, outcome, actor_principal_id, actor_kind, "
            " details, prev_hash, hash, hash_alg) "
            "VALUES (:o, :seq, :ts, 'security', :et, 'success', 'usr_alice', 'user', '{}', "
            " :ph, :h, 1)"
        ),
        {
            "o": ORG,
            "seq": seq,
            "ts": datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc).isoformat(),
            "et": event_type,
            "ph": b"\x00" * 32,
            "h": bytes([seq % 256]) * 32,
        },
    )
    return int(conn.execute(text("SELECT last_insert_rowid()")).scalar_one())


def _start_local_collector(status_code: int = 200):
    received: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length", "0") or 0)
            body = self.rfile.read(length)
            received.append({"path": self.path, "body": body})
            self.send_response(status_code)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *_args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, server.server_address[1], received


def test_http_refused_by_default_at_save_and_forward_time(monkeypatch):
    eng = _sqlite_db()
    monkeypatch.setattr(siem_forward, "RESOLVE", lambda host, port: ["93.184.216.34"])
    opened = []
    monkeypatch.setattr(
        siem_forward,
        "CONNECT",
        lambda *a, **k: opened.append(a) or (_ for _ in ()).throw(AssertionError("socket must not open")),
    )

    with eng.begin() as conn:
        with pytest.raises(DestinationRefused, match="https://"):
            save_destination(ORG, "http://siem.example.com/ingest", db=conn)
        assert get_destination(ORG, db=conn) is None

        # Even if a legacy DB row exists with http:// and allow_insecure_http=False, forward_new refuses it!
        conn.execute(
            text(
                "INSERT INTO identity_siem_destinations (org_id, url, allow_insecure_http) "
                "VALUES (:o, 'http://siem.example.com/ingest', 0)"
            ),
            {"o": ORG},
        )
        _insert_audit_row(conn, seq=1)
        result = forward_new(ORG, db=conn)
        assert result == {"posted": 0, "failed": 1}
        assert opened == []
        fail_rows = failures(ORG, db=conn)
        assert len(fail_rows) == 1
        assert "https://" in fail_rows[0]["error"]


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://127.0.0.1/siem",
        "https://localhost/siem",
        "https://10.0.0.10/siem",
        "https://172.16.5.4/siem",
        "https://192.168.1.50/siem",
        "https://169.254.169.254/latest/meta-data",
        "https://[::1]/siem",
        "https://[::ffff:127.0.0.1]/siem",
        "https://[fe80::1]/siem",
        "https://2130706433/siem",  # decimal shorthand for 127.0.0.1
        "https://metadata.google.internal/computeMetadata/v1/",
        "https://siem.internal/ingest",
    ],
)
def test_private_loopback_link_local_and_metadata_addresses_refused_by_default(monkeypatch, bad_url):
    monkeypatch.setattr(siem_forward, "RESOLVE", lambda host, port: ["10.20.30.40"])
    with pytest.raises(DestinationRefused):
        validate_destination_url(bad_url)


def test_dns_rebinding_to_private_ip_is_refused(monkeypatch):
    eng = _sqlite_db()
    # Public-looking FQDN resolves to RFC1918 private IP: must be refused both on save and forward.
    monkeypatch.setattr(siem_forward, "RESOLVE", lambda host, port: ["10.0.0.99"])
    with eng.begin() as conn:
        with pytest.raises(DestinationRefused, match="private or non-public"):
            save_destination(ORG, "https://siem.corp-example.com/ingest", db=conn)

    # Save while resolving to public IP, then DNS rebinds to private IP before forward_new:
    monkeypatch.setattr(siem_forward, "RESOLVE", lambda host, port: ["93.184.216.34"])
    with eng.begin() as conn:
        save_destination(ORG, "https://siem.corp-example.com/ingest", db=conn)
        _insert_audit_row(conn, seq=1)

    opened = []
    monkeypatch.setattr(siem_forward, "RESOLVE", lambda host, port: ["127.0.0.1"])
    monkeypatch.setattr(siem_forward, "CONNECT", lambda *a, **k: opened.append(a))
    with eng.begin() as conn:
        res = forward_new(ORG, db=conn)
        assert res == {"posted": 0, "failed": 1}
        assert opened == []
        assert "private or non-public" in failures(ORG, db=conn)[0]["error"]


def test_cloud_metadata_cannot_be_allowlisted():
    for entry in ("169.254.169.254", "metadata.google.internal", "169.254.0.0/16"):
        with pytest.raises(DestinationRefused, match="metadata"):
            validate_destination_url(
                "https://169.254.169.254/latest/meta-data",
                allowed_internal_collectors=[entry],
            )


def test_allowlisted_internal_collector_and_explicit_http_forward_cleanly():
    eng = _sqlite_db()
    server, port, received = _start_local_collector(200)
    url = f"http://127.0.0.1:{port}/siem"
    try:
        with eng.begin() as conn:
            # Refused without allow_insecure_http even when allowlisted
            with pytest.raises(DestinationRefused, match="https://"):
                save_destination(ORG, url, db=conn, allowed_internal_collectors=["127.0.0.0/8"])
            # Refused without internal collector allowlist even when allow_insecure_http=True
            with pytest.raises(DestinationRefused, match="private or non-public"):
                save_destination(ORG, url, db=conn, allow_insecure_http=True)
            # Allowed when BOTH explicit flags are provided
            saved = save_destination(
                ORG,
                url,
                db=conn,
                allow_insecure_http=True,
                allowed_internal_collectors=["127.0.0.0/8"],
            )
            assert saved["allow_insecure_http"] is True
            assert saved["insecure_http_warning"] is not None
            assert saved["allowed_internal_collectors"] == ["127.0.0.0/8"]

            _insert_audit_row(conn, seq=1, event_type="role.assigned")
            res = forward_new(ORG, db=conn)
            assert res == {"posted": 1, "failed": 0}
            assert len(received) == 1
            body = json.loads(received[0]["body"])
            assert body["event_type"] == "role.assigned"
            assert body["org_id"] == ORG
    finally:
        server.shutdown()
        server.server_close()


def test_allowed_https_public_path_forwards_cleanly(monkeypatch):
    eng = _sqlite_db()
    monkeypatch.setattr(siem_forward, "RESOLVE", lambda host, port: ["93.184.216.34"])

    sent: list[tuple[str, bytes, bool]] = []

    class _FakeResponse:
        status = 202

        def read(self, _n=-1):
            return b"accepted"

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    class _FakeOpener:
        def open(self, request, timeout=None):
            sent.append((request.full_url, request.data, request.full_url.startswith("https://")))
            return _FakeResponse()

    monkeypatch.setattr(siem_forward.urllib.request, "build_opener", lambda *handlers: _FakeOpener())

    with eng.begin() as conn:
        saved = save_destination(ORG, "https://siem.example.com/v1/events", db=conn)
        assert saved["allow_insecure_http"] is False
        assert saved["insecure_http_warning"] is None
        _insert_audit_row(conn, seq=1, event_type="api_key.created")
        res = forward_new(ORG, db=conn)
        assert res == {"posted": 1, "failed": 0}
        assert len(sent) == 1
        assert sent[0][0] == "https://siem.example.com/v1/events"
        assert sent[0][2] is True
        assert json.loads(sent[0][1])["event_type"] == "api_key.created"


def test_govern_api_refuses_http_by_default_and_surfaces_insecure_flag(monkeypatch):
    eng = _sqlite_db()
    monkeypatch.setattr(siem_forward, "RESOLVE", lambda host, port: ["93.184.216.34"])

    @contextmanager
    def _begin():
        with eng.begin() as conn:
            yield conn

    fake_ctx = SimpleNamespace(principal=SimpleNamespace(org_id=ORG, id="usr_admin"))
    monkeypatch.setattr(gap_1249, "begin", _begin)
    monkeypatch.setattr(gap_1249, "_context", lambda request: fake_ctx)
    app = FastAPI()
    app.include_router(gap_1249.router)
    client = TestClient(app)

    # Plain http refused by default via API
    r_refused = client.put("/v1/security/siem", json={"url": "http://siem.example.com/ingest"})
    assert r_refused.status_code == 422
    assert "https://" in r_refused.json()["detail"]

    # Private IP refused by default via API
    r_priv = client.put("/v1/security/siem", json={"url": "https://10.0.0.5/ingest"})
    assert r_priv.status_code == 422
    assert "private" in r_priv.json()["detail"]

    # Explicit opt-in http + internal collector succeeds and Govern GET clearly shows insecure_http_enabled + warning
    r_ok = client.put("/v1/security/siem", json={
        "url": "http://10.0.0.5:8088/ingest",
        "allow_insecure_http": True,
        "allowed_internal_collectors": ["10.0.0.0/8"],
    })
    assert r_ok.status_code == 200, r_ok.text
    shown = client.get("/v1/security/siem")
    assert shown.status_code == 200
    body = shown.json()
    assert body["insecure_http_enabled"] is True
    assert body["warning"]
    assert body["destination"]["allow_insecure_http"] is True
    assert body["destination"]["allowed_internal_collectors"] == ["10.0.0.0/8"]
