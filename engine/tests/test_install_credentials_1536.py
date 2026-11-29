"""BOSSAPP-1536: Install credentials are not kept in plain text and legacy bridge keys expire.

Covers:
1. Short-lived, rotating vault-backed worker credentials (`boss_wkt_...`) replacing static
   `BOSS_WORKER_API_KEY`, including auto-rotation before expiry, survival across simulated
   restarts, API authn/identity_guard integration, and rejection of expired/forged/revoked tokens.
2. Expiry cutoff enforcement on legacy static `BOSS_WORKER_API_KEY` bridge auth (refusing
   expired keys while honoring explicit configured migration grace).
3. Immediate cutoff of `BOSS_API_KEY` at claim by default (no 30-day Owner-equivalent bridge
   tail unless explicitly opted into legacy grace).
4. Fresh installs stop generating `BOSS_CONSOLE_PASSWORD` and static `BOSS_WORKER_API_KEY`,
   and post-claim `.env` scrubbing leaves no long-lived Owner/system plaintext credentials.
5. Provider keys (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`, `GOOGLE_API_KEY`,
   `XAI_API_KEY`, `OPENROUTER_API_KEY`) migrated behind vault-backed `secret://...` SecretRefs
   and scrubbed from plaintext `.env`.
"""
from __future__ import annotations

import base64
import os
import secrets
import shutil
import stat
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from starlette.datastructures import Headers
from starlette.requests import HTTPConnection

from apps.api.app import identity_guard
from apps.worker.boss_worker.config import (
    WorkerSettings,
    build_worker_credential_provider,
    resolve_worker_auth_headers,
)
from apps.worker.boss_worker.control_plane import ControlPlaneClient
from boss_engine.identity import authn, claim, legacy, migration, vault
from boss_engine.identity.authn import AuthnError, RequestCredentials
from boss_engine.identity.principal import AuthMethod, PrincipalKind
from boss_engine.services import env_refs, worker_credentials
from boss_engine.services.worker_credentials import (
    PROVIDER_ENV_KEYS,
    RotatingWorkerCredential,
    WorkerCredentialError,
    is_secret_ref_uri,
    is_worker_credential,
    legacy_worker_key_cutoff,
    legacy_worker_key_grace_days,
    migrate_provider_keys_to_secret_refs,
    mint_worker_credential,
    parse_secret_ref_uri,
    resolve_provider_key,
    scrub_plaintext_install_env,
    verify_worker_credential,
)

REPO = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)


class _FakeResult:
    def __init__(self, rows=None):
        self._rows = list(rows or [])

    def scalar(self):
        if not self._rows:
            return None
        row = self._rows[0]
        return row[0] if isinstance(row, tuple) else next(iter(row.values()))

    def first(self):
        return self._rows[0] if self._rows else None

    def all(self):
        return list(self._rows)

    def mappings(self):
        return self


class _FakeWorkerCredDB:
    """Minimal in-memory DB stub for worker_ephemeral_credentials verification & revocation."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}

    def execute(self, statement: Any, params: dict[str, Any] | None = None) -> _FakeResult:
        sql_text = str(statement)
        p = params or {}
        if "to_regclass('worker_ephemeral_credentials')" in sql_text:
            return _FakeResult([(True,)])
        if sql_text.startswith("INSERT INTO worker_ephemeral_credentials"):
            self.rows[p["id"]] = {
                "id": p["id"],
                "org_id": p["org"],
                "worker_id": p["wid"],
                "principal_id": p["sub"],
                "token_hash": p["th"],
                "generation": p["gen"],
                "rotated_from_id": p["rot"],
                "issued_at": p["iat"],
                "expires_at": p["exp"],
                "revoked_at": None,
                "revoked_reason": None,
                "last_used_at": None,
            }
            return _FakeResult([])
        if "SELECT token_hash, revoked_at, expires_at FROM worker_ephemeral_credentials" in sql_text:
            row = self.rows.get(p["jti"])
            return _FakeResult([row] if row is not None else [])
        if "UPDATE worker_ephemeral_credentials SET last_used_at" in sql_text:
            if p["jti"] in self.rows:
                self.rows[p["jti"]]["last_used_at"] = p["now"]
            return _FakeResult([])
        if "UPDATE worker_ephemeral_credentials SET revoked_at" in sql_text:
            row = self.rows.get(p["jti"])
            if row is not None:
                row["revoked_at"] = row["revoked_at"] or p["now"]
                row["revoked_reason"] = row["revoked_reason"] or p["reason"]
                return _FakeResult([(row["id"],)])
            return _FakeResult([])
        return _FakeResult([])


# ---- 1. Short-lived, rotating worker credentials ------------------------------------------------

def test_worker_credential_mint_verify_and_reject_forged_or_expired(tmp_path: Path, monkeypatch):
    master_key_file = tmp_path / "master.key"
    master_key_file.write_text(base64.b64encode(secrets.token_bytes(32)).decode("ascii") + "\n")
    master_key_file.chmod(0o600)
    monkeypatch.setenv("BOSS_MASTER_KEY_FILE", str(master_key_file))
    monkeypatch.delenv("BOSS_MASTER_KEY", raising=False)
    vault.reset_master_key_cache()

    db = _FakeWorkerCredDB()
    minted = mint_worker_credential(
        worker_id="community-worker-1",
        org_id="org_boss",
        ttl_seconds=3600,
        now=NOW,
        db=db,
    )
    assert is_worker_credential(minted.token)
    assert minted.token not in repr(minted), "raw token must never appear in repr()"
    assert minted.jti in db.rows
    # Only the SHA-256 hash is persisted in DB, never the raw token.
    assert db.rows[minted.jti]["token_hash"] != minted.token
    assert minted.token not in str(db.rows)

    claims = verify_worker_credential(minted.token, now=NOW + timedelta(minutes=30), db=db)
    assert claims.sub == "sys_worker"
    assert claims.worker_id == "community-worker-1"
    assert claims.org_id == "org_boss"
    assert claims.generation == 1
    assert db.rows[minted.jti]["last_used_at"] == NOW + timedelta(minutes=30)

    # Expired token is rejected.
    with pytest.raises(WorkerCredentialError) as exc_exp:
        verify_worker_credential(minted.token, now=NOW + timedelta(seconds=3601), db=db)
    assert exc_exp.value.code == "expired"

    # Tampered signature is rejected.
    forged_sig = minted.token[:-4] + ("AAAA" if not minted.token.endswith("AAAA") else "BBBB")
    with pytest.raises(WorkerCredentialError) as exc_sig:
        verify_worker_credential(forged_sig, now=NOW + timedelta(minutes=5), db=db)
    assert exc_sig.value.code == "invalid_signature"

    # Forged token signed with a different key is rejected.
    wrong_key = secrets.token_bytes(32)
    forged = mint_worker_credential(
        worker_id="attacker", org_id="org_boss", ttl_seconds=3600, now=NOW, signing_key=wrong_key
    )
    with pytest.raises(WorkerCredentialError) as exc_wrong:
        verify_worker_credential(forged.token, now=NOW + timedelta(minutes=1), db=db)
    assert exc_wrong.value.code == "invalid_signature"

    # Revoked token is rejected even before expiry.
    assert worker_credentials.revoke_worker_credential(minted.jti, db=db, reason="rotated", now=NOW)
    with pytest.raises(WorkerCredentialError) as exc_rev:
        verify_worker_credential(minted.token, now=NOW + timedelta(minutes=5), db=db)
    assert exc_rev.value.code == "revoked"


def test_rotating_worker_credential_rotates_before_expiry_and_survives_restarts(
    tmp_path: Path, monkeypatch
):
    master_key_file = tmp_path / "master.key"
    master_key_file.write_text(base64.b64encode(secrets.token_bytes(32)).decode("ascii") + "\n")
    master_key_file.chmod(0o600)
    monkeypatch.setenv("BOSS_MASTER_KEY_FILE", str(master_key_file))
    monkeypatch.delenv("BOSS_WORKER_API_KEY", raising=False)
    monkeypatch.delenv("BOSS_API_KEY", raising=False)
    vault.reset_master_key_cache()

    current_time = [NOW]
    rotator = RotatingWorkerCredential(
        worker_id="community-worker-1",
        org_id="org_boss",
        ttl_seconds=600,
        rotate_before_seconds=120,
        clock=lambda: current_time[0],
    )

    first = rotator.current()
    assert first.generation == 1
    assert rotator.token() == first.token

    # Still outside rotation window (7 minutes in, 3 minutes left > 2 min leeway).
    current_time[0] = NOW + timedelta(seconds=420)
    assert rotator.token() == first.token
    assert rotator.generation == 1

    # Inside rotation window (8.5 minutes in, 90 seconds left <= 120s leeway): rotates automatically.
    current_time[0] = NOW + timedelta(seconds=510)
    second = rotator.current()
    assert second.generation == 2
    assert second.token != first.token
    assert second.jti != first.jti
    assert second.expires_at > first.expires_at
    verified_second = verify_worker_credential(second.token, now=current_time[0])
    assert verified_second.generation == 2

    # Simulated worker restart: brand-new process with NO static BOSS_WORKER_API_KEY in env.
    current_time[0] = NOW + timedelta(hours=3)
    settings_after_restart = WorkerSettings(_env_file=None)
    assert settings_after_restart.api_key is None
    restarted_provider = build_worker_credential_provider(
        settings_after_restart, clock=lambda: current_time[0]
    )
    assert restarted_provider is not None
    restarted_headers = resolve_worker_auth_headers(
        settings_after_restart, credential_provider=restarted_provider
    )
    assert restarted_headers["Authorization"].startswith("Bearer boss_wkt_")
    restarted_token = restarted_headers["Authorization"].removeprefix("Bearer ")
    claims_after_restart = verify_worker_credential(restarted_token, now=current_time[0])
    assert claims_after_restart.sub == "sys_worker"
    assert claims_after_restart.worker_id == settings_after_restart.worker_id


def test_control_plane_client_attaches_and_rotates_worker_bearer_tokens():
    key = secrets.token_bytes(32)
    current_time = [NOW]
    rotator = RotatingWorkerCredential(
        worker_id="worker-rot-1",
        org_id="org_boss",
        ttl_seconds=300,
        rotate_before_seconds=60,
        signing_key=key,
        clock=lambda: current_time[0],
    )
    seen_tokens: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("Authorization", "")
        assert auth.startswith("Bearer boss_wkt_")
        seen_tokens.append(auth.removeprefix("Bearer "))
        return httpx.Response(200, json={"status": "idle", "job": None, "long_poll": False})

    client = ControlPlaneClient("http://api.local", credential_provider=rotator)
    client._client.close()
    client._client = httpx.Client(
        base_url="http://api.local",
        transport=httpx.MockTransport(handler),
        auth=client._client.auth,
    )
    try:
        assert client.poll("worker-rot-1", ["code.task"], 300) is None
        current_time[0] = NOW + timedelta(seconds=250)  # triggers rotation
        assert client.poll("worker-rot-1", ["code.task"], 300) is None
    finally:
        client.close()

    assert len(seen_tokens) == 2
    assert seen_tokens[0] != seen_tokens[1]
    assert verify_worker_credential(seen_tokens[0], now=NOW, signing_key=key).generation == 1
    assert verify_worker_credential(seen_tokens[1], now=current_time[0], signing_key=key).generation == 2


def test_authn_and_identity_guard_accept_valid_and_reject_invalid_worker_tokens(
    tmp_path: Path, monkeypatch
):
    master_key_file = tmp_path / "master.key"
    master_key_file.write_text(base64.b64encode(secrets.token_bytes(32)).decode("ascii") + "\n")
    master_key_file.chmod(0o600)
    monkeypatch.setenv("BOSS_MASTER_KEY_FILE", str(master_key_file))
    vault.reset_master_key_cache()

    db = _FakeWorkerCredDB()
    minted = mint_worker_credential(
        worker_id="community-worker-1", org_id="org_boss", ttl_seconds=3600, db=db
    )
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/v1/worker/poll",
        "headers": Headers({"authorization": f"Bearer {minted.token}"}).raw,
    }
    assert identity_guard.presents_identity_credential(HTTPConnection(scope)) is True

    req_creds = RequestCredentials(
        method="POST",
        path="/v1/worker/poll",
        headers={"authorization": f"Bearer {minted.token}"},
        cookies={},
        client_ip="127.0.0.1",
        peer_ip="127.0.0.1",
    )
    ctx = authn.authenticate(req_creds, db=db)
    assert ctx is not None
    assert ctx.principal.id == "sys_worker"
    assert ctx.principal.kind == PrincipalKind.SYSTEM
    assert ctx.method == AuthMethod.SYSTEM
    assert ctx.credential is not None
    assert ctx.credential.kind == "worker_ephemeral"
    assert identity_guard.is_worker_principal(ctx) is True

    # Forged worker token fails authn with 401.
    bad_creds = RequestCredentials(
        method="POST",
        path="/v1/worker/poll",
        headers={"authorization": f"Bearer {minted.token[:-3]}zzz"},
        cookies={},
    )
    with pytest.raises(AuthnError) as exc_bad:
        authn.authenticate(bad_creds, db=db)
    assert exc_bad.value.status == 401


# ---- 2. BOSS_API_KEY immediate cutoff at claim & legacy worker bridge cutoff --------------------

def test_legacy_worker_key_cutoff_enforces_expiry_and_bounded_grace(monkeypatch):
    monkeypatch.delenv("BOSS_LEGACY_WORKER_KEY_GRACE_DAYS", raising=False)
    assert legacy_worker_key_grace_days(settings=SimpleNamespace(), policy_extra={}) is None

    # Immediate cutoff (0 days) via env.
    monkeypatch.setenv("BOSS_LEGACY_WORKER_KEY_GRACE_DAYS", "0")
    assert legacy_worker_key_grace_days() == 0
    cutoff_zero = legacy_worker_key_cutoff(None, "org_boss", claimed_at=NOW)
    assert cutoff_zero == NOW

    # Explicit migration grace (7 days) capped at 30 days.
    monkeypatch.setenv("BOSS_LEGACY_WORKER_KEY_GRACE_DAYS", "7")
    assert legacy_worker_key_cutoff(None, "org_boss", claimed_at=NOW) == NOW + timedelta(days=7)

    monkeypatch.setenv("BOSS_LEGACY_WORKER_KEY_GRACE_DAYS", "999")
    assert legacy_worker_key_grace_days() == 30


def test_claim_on_claimed_cuts_off_boss_api_key_and_static_worker_key_by_default(
    tmp_path: Path, monkeypatch
):
    """claim._on_claimed passes cutoff_console_key_immediately=True by default, expires
    legacy static worker credentials at claim on fresh installs, and scrubs BOSS_ENV_FILE."""
    env_file = tmp_path / ".env"
    env_file.write_text(
        "BOSS_DB_PASSWORD=db-secret-keep\n"
        "BOSS_API_KEY=owner-secret-cut-off\n"
        "BOSS_WORKER_API_KEY=worker-secret-cut-off\n"
        "BOSS_API_KEYS=owner-secret-cut-off,worker-secret-cut-off\n"
        "BOSS_API_KEY_PRINCIPALS=owner-secret-cut-off:ceo,worker-secret-cut-off:system\n"
        "BOSS_CONSOLE_PASSWORD=console-secret-cut-off\n"
        "OPENAI_API_KEY=sk-live-openai-secret-123456\n"
    )
    env_file.chmod(0o600)
    monkeypatch.setenv("BOSS_ENV_FILE", str(env_file))
    monkeypatch.delenv("BOSS_LEGACY_WORKER_KEY_GRACE_DAYS", raising=False)

    recorded: dict[str, Any] = {}
    stored_provider: dict[str, str] = {}

    def fake_on_claimed(org_id, owner_id, *, db, via, assume_member, cutoff_console_key_immediately=False):
        recorded["cutoff_console_key_immediately"] = cutoff_console_key_immediately
        return NOW + timedelta(days=30)

    def fake_expire_worker(db, org_id, *, cutoff, now=None):
        recorded["worker_cutoff"] = cutoff
        recorded["worker_now"] = now
        return 1

    def fake_vault_store(*, org_id, owner_principal_id, kind, provider, secret, connection_name=None, db):
        item_id = f"vlt_{provider}_12345"
        stored_provider[item_id] = secret
        return item_id

    monkeypatch.setattr(claim, "install_has_history", lambda db: False)
    monkeypatch.setattr(claim, "legacy_seats", lambda db: [])
    monkeypatch.setattr(migration, "on_claimed", fake_on_claimed)
    monkeypatch.setattr(migration, "mapping", lambda *a, **k: None)
    monkeypatch.setattr(
        "boss_engine.identity.policy.get_policy",
        lambda org_id, db=None: SimpleNamespace(extra={}),
    )
    monkeypatch.setattr(
        "boss_engine.identity.approvals.seat_the_first_owner",
        lambda db, org_id, owner_id: None,
    )
    monkeypatch.setattr(worker_credentials, "expire_legacy_worker_credentials", fake_expire_worker)
    monkeypatch.setattr(vault, "store", fake_vault_store)
    monkeypatch.setattr(
        worker_credentials, "_record_provider_secret_ref_row", lambda *a, **k: "sref_test"
    )

    claim._on_claimed(_FakeWorkerCredDB(), "org_boss", "usr_owner1", "setup_token")

    assert recorded["cutoff_console_key_immediately"] is True
    # Fresh install cuts off static worker key at claim (0-day grace).
    assert recorded["worker_cutoff"] == recorded["worker_now"]
    # Plaintext .env was scrubbed and OPENAI_API_KEY was moved behind a vault SecretRef.
    scrubbed_text = env_file.read_text(encoding="utf-8")
    assert "owner-secret-cut-off" not in scrubbed_text
    assert "worker-secret-cut-off" not in scrubbed_text
    assert "console-secret-cut-off" not in scrubbed_text
    assert "sk-live-openai-secret-123456" not in scrubbed_text
    assert "OPENAI_API_KEY_SECRET_REF=secret://vault/openai/vlt_openai_12345" in scrubbed_text
    assert "BOSS_DB_PASSWORD=db-secret-keep" in scrubbed_text
    assert "BOSS_INSTALL_CLAIMED=1" in scrubbed_text
    assert "BOSS_WORKER_EPHEMERAL_CREDENTIALS=true" in scrubbed_text
    assert stored_provider["vlt_openai_12345"] == "sk-live-openai-secret-123456"


def test_claim_respects_explicit_legacy_console_key_grace_opt_in(monkeypatch):
    recorded: dict[str, Any] = {}

    def fake_on_claimed(org_id, owner_id, *, db, via, assume_member, cutoff_console_key_immediately=False):
        recorded["cutoff_console_key_immediately"] = cutoff_console_key_immediately
        return NOW + timedelta(days=30)

    monkeypatch.delenv("BOSS_ENV_FILE", raising=False)
    monkeypatch.setattr(claim, "install_has_history", lambda db: True)
    monkeypatch.setattr(claim, "legacy_seats", lambda db: [])
    monkeypatch.setattr(migration, "on_claimed", fake_on_claimed)
    monkeypatch.setattr(migration, "mapping", lambda *a, **k: None)
    monkeypatch.setattr(
        "boss_engine.identity.policy.get_policy",
        lambda org_id, db=None: SimpleNamespace(extra={"keep_legacy_console_key": True}),
    )
    monkeypatch.setattr(
        "boss_engine.identity.approvals.seat_the_first_owner",
        lambda db, org_id, owner_id: None,
    )
    monkeypatch.setattr(
        worker_credentials, "expire_legacy_worker_credentials", lambda *a, **k: 0
    )

    claim._on_claimed(_FakeWorkerCredDB(), "org_boss", "usr_owner1", "setup_token")
    assert recorded["cutoff_console_key_immediately"] is False


def test_migration_on_claimed_retires_console_api_key_immediately_when_cutoff_enabled(monkeypatch):
    """migration.on_claimed(..., cutoff_console_key_immediately=True) calls retire_path for
    LegacyKind.CONSOLE_API_KEY at the claim timestamp (no 30-day bridge tail)."""
    retired_calls: list[dict[str, Any]] = []
    monkeypatch.setattr(migration, "seed", lambda *a, **k: migration.SeedReport("org_boss"))
    monkeypatch.setattr("boss_engine.identity.passports.upgrade_from_roles", lambda **k: None)
    monkeypatch.setattr("boss_engine.identity.vault._kek", lambda: (_ for _ in ()).throw(vault.MasterKeyMissing("none")))
    monkeypatch.setattr(
        migration,
        "_apply_claimed_state",
        lambda db, org_id, settings, now, started=None: now + timedelta(days=30),
    )

    def fake_retire_path(org_id, kind, *, db, now=None, actor_principal_id, reason):
        retired_calls.append({"org_id": org_id, "kind": kind, "now": now, "actor": actor_principal_id, "reason": reason})
        return migration.Retirement(kind.value, True, reason)

    monkeypatch.setattr(migration, "retire_path", fake_retire_path)
    migration.on_claimed(
        "org_boss",
        "usr_owner1",
        db=_FakeWorkerCredDB(),
        now=NOW,
        via="setup_token",
        settings=SimpleNamespace(),
        cutoff_console_key_immediately=True,
    )
    assert len(retired_calls) == 1
    assert retired_calls[0]["kind"] == legacy.LegacyKind.CONSOLE_API_KEY
    assert retired_calls[0]["now"] == NOW
    assert retired_calls[0]["actor"] == "usr_owner1"


def test_legacy_bridge_enforces_static_worker_key_cutoff_and_allows_grace(monkeypatch):
    """legacy.bridge rejects an expired static BOSS_WORKER_API_KEY bridge key and allows one
    within an explicitly configured migration grace window."""
    worker_token = "static-worker-key-" + "9" * 32
    worker_creds = RequestCredentials(
        method="api_key",
        path="/v1/worker/poll",
        headers={"authorization": f"Bearer {worker_token}"},
        cookies={},
        client_ip="127.0.0.1",
        peer_ip="127.0.0.1",
        legacy_member_id="system",
        legacy_auth_method="api_key",
    )
    cfg = SimpleNamespace(
        legacy_console_api_key="console-key-other",
        legacy_worker_key_grace_days=7,
    )

    class _BridgeWorkerDB:
        def execute(self, statement: Any, params: dict[str, Any] | None = None) -> _FakeResult:
            s = str(statement)
            if "FROM identity_api_credentials" in s:
                return _FakeResult([{
                    "id": "key_worker_legacy",
                    "principal_id": legacy.LEGACY_WORKER_PRINCIPAL,
                    "scopes": ["worker:lease"],
                    "expires_at": None,
                    "revoked_at": None,
                }])
            if "FROM identity_principals" in s:
                return _FakeResult([{
                    "id": legacy.LEGACY_WORKER_PRINCIPAL,
                    "kind": "system",
                    "org_id": "org_boss",
                    "status": "active",
                    "display_name": "Legacy system",
                    "network_bound": False,
                    "legacy_member_ids": ["system"],
                }])
            return _FakeResult([])

    legacy.forget_usage()
    monkeypatch.setattr(migration, "ensure_seeded", lambda *a, **k: "org_boss")
    monkeypatch.setattr(
        migration,
        "mapping",
        lambda db, org, kind, ref: {
            "principal_id": legacy.LEGACY_WORKER_PRINCIPAL,
            "access_role_key": None,
            "retire_after": None,
            "first_used_at": None,
            "last_used_at": None,
            "use_count": 0,
            "retired_at": None,
        },
    )
    monkeypatch.setattr(migration, "claimed_at", lambda db, org: NOW)
    monkeypatch.setattr(
        "boss_engine.identity.policy.get_policy",
        lambda org_id, db=None: SimpleNamespace(extra={}),
    )
    monkeypatch.setattr(legacy, "_event_once", lambda *a, **k: None)

    # Inside the 7-day grace window (day 3): allowed.
    ctx = legacy.bridge(worker_creds, db=_BridgeWorkerDB(), now=NOW + timedelta(days=3), settings=cfg)
    assert ctx is not None
    assert ctx.principal.id == legacy.LEGACY_WORKER_PRINCIPAL

    # Past the 7-day grace window (day 8): refused with legacy_credential_retired.
    legacy.invalidate_cache()
    with pytest.raises(AuthnError) as exc:
        legacy.bridge(worker_creds, db=_BridgeWorkerDB(), now=NOW + timedelta(days=8), settings=cfg)
    assert exc.value.code == "legacy_credential_retired"
    assert exc.value.status == 401
    legacy.forget_usage()


def test_authz_allows_worker_ephemeral_permissions_and_denies_identity_writes():
    """A verified boss_wkt_ worker credential holds minimal worker permissions (worker:lease,
    system:operate) and is refused identity/admin permissions (user:invite, owner:assign)."""
    from boss_engine.identity import authz
    from boss_engine.identity.principal import AuthContext, CredentialRef, Principal, PrincipalStatus
    from boss_engine.identity.scope import ResolvedScope

    class _StatusDB:
        def execute(self, statement: Any, params: dict[str, Any] | None = None) -> _FakeResult:
            s = str(statement)
            if "SELECT (SELECT epoch" in s:
                return _FakeResult([(1, "active")])
            return _FakeResult([])

    principal = Principal(
        id="sys_worker",
        kind=PrincipalKind.SYSTEM,
        org_id="org_boss",
        status=PrincipalStatus.ACTIVE,
        display_name="BOSS worker (community-worker-1)",
        legacy_member_ids=("system",),
    )
    ctx = AuthContext(
        principal=principal,
        method=AuthMethod.SYSTEM,
        credential=CredentialRef(
            id="wkt_test123",
            kind="worker_ephemeral",
            principal_id="sys_worker",
            scopes=migration.WORKER_LEGACY_SET,
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        ),
    )
    org_scope = ResolvedScope.org_level("org_boss")
    proj_scope = ResolvedScope.in_project("org_boss", "boss-dogfood")

    assert authz.check(ctx, "worker:lease", org_scope, db=_StatusDB()).allowed is True
    assert authz.check(ctx, "system:operate", proj_scope, db=_StatusDB()).allowed is True
    assert authz.check(ctx, "autopilot:operate", proj_scope, db=_StatusDB()).allowed is True
    assert authz.check(ctx, "user:invite", org_scope, db=_StatusDB()).allowed is False
    assert authz.check(ctx, "owner:assign", org_scope, db=_StatusDB()).allowed is False
    assert authz.check(ctx, "workflow_run:start", proj_scope, db=_StatusDB()).allowed is False


# ---- 3. Fresh install .env generation & post-claim scrubbing ------------------------------------

def _run(*args: str | Path, cwd: Path | None = None, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(a) for a in args], cwd=cwd, env=env, text=True, capture_output=True, check=False, timeout=60
    )


def _fresh_install_env(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    """Run the real install.sh in a local isolated directory with inert Docker/curl."""
    from engine.tests.test_community_boss_cli import COMPOSE_CONFIG_JSON, HELPERS

    upstream = tmp_path / "upstream"
    helpers = upstream / "scripts/install"
    helpers.mkdir(parents=True)
    for name in HELPERS:
        shutil.copy2(REPO / "scripts/install" / name, helpers / name)
    shutil.copy2(REPO / "scripts/store_subscription_token.py", upstream / "scripts")
    shutil.copy2(REPO / "install.sh", upstream / "install.sh")
    (upstream / "engine/boss_engine/services").mkdir(parents=True)
    shutil.copy2(
        REPO / "engine/boss_engine/services/enterprise_network.py",
        upstream / "engine/boss_engine/services/enterprise_network.py",
    )
    (upstream / "version").write_text("1.0.0\n")
    _run("git", "-c", "user.name=Test", "-c", "user.email=t@e.invalid", "init", "-q", "-b", "main", cwd=upstream)
    _run("git", "add", ".", cwd=upstream)
    _run("git", "-c", "user.name=Test", "-c", "user.email=t@e.invalid", "commit", "-qm", "v1.0.0", cwd=upstream)
    _run("git", "-c", "user.name=Test", "-c", "user.email=t@e.invalid", "tag", "-a", "v1.0.0", "-m", "v1.0.0", cwd=upstream)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text(
        "#!/bin/sh\n"
        "case \"$1:$2\" in compose:version) echo 'Docker Compose version v2' ;; esac\n"
        "case \"$*\" in *MemTotal*) echo 17179869184 ;; esac\n"
        f"case \"$*\" in compose*'config --format json'*) echo '{COMPOSE_CONFIG_JSON}' ;; esac\n"
        "exit 0\n"
    )
    docker.chmod(0o755)
    curl = bin_dir / "curl"
    curl.write_text(
        "#!/bin/sh\nout=; code=\n"
        "while [ \"$#\" -gt 0 ]; do\n"
        "  if [ \"$1\" = -o ]; then out=\"$2\"; shift 2; continue; fi\n"
        "  if [ \"$1\" = -w ]; then code=200; shift 2; continue; fi\n"
        "  shift\ndone\n"
        "if [ -n \"$out\" ] && [ \"$out\" != /dev/null ]; then printf '{\"edition\":\"community\"}' > \"$out\"; fi\n"
        "if [ -n \"$code\" ]; then printf '%s' \"$code\"; fi\n"
    )
    curl.chmod(0o755)
    df = bin_dir / "df"
    df.write_text("#!/bin/sh\necho 'Filesystem 1024-blocks Used Available Capacity Mounted on'\necho '/dev/t 999999999 1 900000000 1% /'\n")
    df.chmod(0o755)

    home = tmp_path / "home"
    home.mkdir()
    tools = tmp_path / "tools"
    tools.mkdir()
    for tool in ("python3", "git", "bash"):
        found = shutil.which(tool)
        if found:
            (tools / tool).symlink_to(Path(found).resolve())
    path = [p for p in os.environ["PATH"].split(os.pathsep) if p]
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("BOSS_", "OPENAI_", "ANTHROPIC_", "GOOGLE_", "XAI_", "OPENROUTER_", "CODEX_", "CLAUDE_"))
    }
    env.update(
        HOME=str(home),
        PATH=os.pathsep.join([str(bin_dir), str(tools), *path]),
        BOSS_REPO_URL=str(upstream),
        BOSS_BIN_DIR=str(tmp_path / "userbin"),
        BOSS_API_PORT="59741",
    )
    install_dir = tmp_path / "boss"
    res = _run(
        "bash", REPO / "install.sh", "--dir", install_dir, "--yes", "--no-install-deps", "--no-web", env=env
    )
    assert res.returncode == 0, res.stdout + res.stderr
    return install_dir, env


def test_fresh_install_does_not_generate_console_password_or_static_worker_key_and_scrubs_after_claim(
    tmp_path: Path,
):
    install_dir, env = _fresh_install_env(tmp_path)
    env_file = install_dir / ".env"
    values = dict(
        line.split("=", 1)
        for line in env_file.read_text(encoding="utf-8").splitlines()
        if "=" in line and not line.startswith("#")
    )

    # Fresh install MUST NOT generate BOSS_CONSOLE_PASSWORD or static BOSS_WORKER_API_KEY.
    assert not values.get("BOSS_CONSOLE_PASSWORD", "").strip()
    assert not values.get("BOSS_WORKER_API_KEY", "").strip()
    assert values.get("BOSS_WORKER_EPHEMERAL_CREDENTIALS") == "true"

    # Simulate post-claim scrub (with provider key present).
    env_file.write_text(
        env_file.read_text(encoding="utf-8") + "OPENAI_API_KEY=sk-fresh-install-secret-key\n",
        encoding="utf-8",
    )
    env_file.chmod(0o600)
    vault_map: dict[str, str] = {}
    report = scrub_plaintext_install_env(
        env_file,
        store_fn=lambda ev, prov, val: (vault_map.__setitem__(ev, val) or f"vlt_{prov}_001"),
    )
    assert "BOSS_API_KEY" in report["scrubbed_keys"]
    assert report["marked_claimed"] is True
    assert report["worker_ephemeral_credentials"] is True
    assert "OPENAI_API_KEY" in report["migrated_provider_keys"]

    post_claim_text = env_file.read_text(encoding="utf-8")
    post_claim = dict(
        line.split("=", 1)
        for line in post_claim_text.splitlines()
        if "=" in line and not line.startswith("#")
    )
    # Acceptance: fresh install's .env holds NO long-lived Owner or system credential after claim.
    assert "BOSS_API_KEY" not in post_claim
    assert "BOSS_WORKER_API_KEY" not in post_claim
    assert "BOSS_CONSOLE_PASSWORD" not in post_claim
    assert "BOSS_API_KEYS" not in post_claim
    assert "BOSS_API_KEY_PRINCIPALS" not in post_claim
    assert "sk-fresh-install-secret-key" not in post_claim_text
    assert post_claim["OPENAI_API_KEY"] == ""
    assert post_claim["OPENAI_API_KEY_SECRET_REF"] == "secret://vault/openai/vlt_openai_001"
    assert post_claim["BOSS_INSTALL_CLAIMED"] == "1"
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600

    # Rerun of install.sh after claim succeeds and does NOT regenerate static Owner/worker/console keys.
    rerun = _run(
        "bash", REPO / "install.sh", "--dir", install_dir, "--yes", "--no-install-deps", "--no-web", env=env
    )
    assert rerun.returncode == 0, rerun.stdout + rerun.stderr
    after_rerun = dict(
        line.split("=", 1)
        for line in env_file.read_text(encoding="utf-8").splitlines()
        if "=" in line and not line.startswith("#")
    )
    assert not after_rerun.get("BOSS_API_KEY", "").strip()
    assert not after_rerun.get("BOSS_WORKER_API_KEY", "").strip()
    assert not after_rerun.get("BOSS_CONSOLE_PASSWORD", "").strip()
    assert after_rerun.get("BOSS_INSTALL_CLAIMED") == "1"
    assert after_rerun.get("BOSS_WORKER_EPHEMERAL_CREDENTIALS") == "true"


def test_community_compose_does_not_require_console_password_or_static_worker_key():
    compose = (REPO / "scripts/install/community-compose.yml").read_text(encoding="utf-8")
    assert "BOSS_CONSOLE_PASSWORD: ${BOSS_CONSOLE_PASSWORD:?generated by install.sh}" not in compose
    assert "BOSS_WORKER_API_KEY: ${BOSS_WORKER_API_KEY:?generated by install.sh}" not in compose
    assert "BOSS_WORKER_EPHEMERAL_CREDENTIALS:" in compose
    assert "BOSS_WORKER_CREDENTIAL_TTL_SECONDS:" in compose


# ---- 4. Provider keys moved behind SecretRefs ---------------------------------------------------

def test_migrate_provider_keys_to_secret_refs_moves_all_providers_and_is_idempotent(tmp_path: Path):
    env_file = tmp_path / ".env"
    secrets_in = {
        "OPENAI_API_KEY": "sk-openai-plain-111111111111",
        "ANTHROPIC_API_KEY": "sk-ant-plain-222222222222",
        "GEMINI_API_KEY": "AIza-gemini-plain-333333333333",
        "XAI_API_KEY": "xai-plain-444444444444",
        "OPENROUTER_API_KEY": "sk-or-plain-555555555555",
    }
    env_file.write_text(
        "BOSS_DB_PASSWORD=keep-db-pass\n"
        + "".join(f"{k}={v}\n" for k, v in secrets_in.items()),
        encoding="utf-8",
    )
    env_file.chmod(0o600)

    vault_store: dict[str, str] = {}

    def fake_store(env_var: str, provider: str, raw_val: str) -> str:
        item_id = f"vlt_{provider}_{len(vault_store) + 1}"
        vault_store[item_id] = raw_val
        return item_id

    result = migrate_provider_keys_to_secret_refs(env_file, store_fn=fake_store)
    assert set(result["migrated"]) == set(secrets_in)
    assert result["scrubbed"] is True
    # No raw secret value appears anywhere in the returned metadata report.
    rendered_report = str(result)
    for raw_val in secrets_in.values():
        assert raw_val not in rendered_report

    text_after = env_file.read_text(encoding="utf-8")
    for raw_val in secrets_in.values():
        assert raw_val not in text_after
    parsed = dict(
        line.split("=", 1) for line in text_after.splitlines() if "=" in line and not line.startswith("#")
    )
    for env_var in secrets_in:
        assert parsed[env_var] == ""
        ref = parsed[f"{env_var}_SECRET_REF"]
        assert is_secret_ref_uri(ref)
        backend, prov, item_id = parse_secret_ref_uri(ref)
        assert backend == "vault"
        assert prov == PROVIDER_ENV_KEYS[env_var]
        assert vault_store[item_id] == secrets_in[env_var]

    # Idempotent second run migrates nothing.
    second = migrate_provider_keys_to_secret_refs(env_file, store_fn=fake_store)
    assert second["migrated"] == {}
    assert second["scrubbed"] is False

    # Re-exported cleanly from env_refs too, and BOSS_WORKER_API_KEY is never env-ref-allowed.
    assert env_refs.migrate_provider_keys_to_secret_refs is migrate_provider_keys_to_secret_refs
    assert env_refs.scrub_plaintext_install_env is scrub_plaintext_install_env
    assert env_refs.env_name_allowed("BOSS_WORKER_API_KEY") is False


def test_secret_ref_uri_validation_and_provider_resolution(monkeypatch):
    with pytest.raises(ValueError):
        parse_secret_ref_uri("env:OPENAI_API_KEY")
    with pytest.raises(ValueError):
        parse_secret_ref_uri("secret://vault/../master")

    monkeypatch.setattr(
        vault,
        "read_secret",
        lambda item_id, *, db, kind: f"decrypted:{item_id}:{kind.value}",
    )
    got = resolve_provider_key(
        "OPENAI_API_KEY",
        db=object(),
        environ={
            "OPENAI_API_KEY": "",
            "OPENAI_API_KEY_SECRET_REF": "secret://vault/openai/vlt_abc123",
        },
    )
    assert got == "decrypted:vlt_abc123:provider_credential"


# ---- 5. Postgres end-to-end tests (run when test DB is configured) ------------------------------

def test_db_boss_api_key_cut_off_immediately_at_claim_and_static_worker_key_enforces_cutoff(
    monkeypatch,
):
    """End-to-end DB verification of BOSS_API_KEY immediate cutoff and static worker cutoff."""
    from engine.tests.identity_s5_support import (
        CONSOLE_KEY,
        ORG,
        WORKER_KEY,
        community_install,
        creds,
        database_url,
        settings,
    )
    from sqlalchemy import create_engine, text as sqlt

    url = database_url()
    if not url:
        pytest.skip("IDENTITY_S5_DATABASE_URL / DATABASE_URL not set")
    eng = create_engine(url, future=True)
    try:
        with eng.connect() as conn:
            trans = conn.begin()
            try:
                migration.forget_seeded()
                legacy.forget_usage()
                cfg = settings(
                    legacy_console_api_key=CONSOLE_KEY,
                    api_key_principal_map={CONSOLE_KEY: "ceo", WORKER_KEY: "system"},
                )
                community_install(conn)
                console_req = creds(method="api_key", member="ceo", key=CONSOLE_KEY, ip="127.0.0.1")
                worker_req = creds(method="api_key", member="system", key=WORKER_KEY, ip="127.0.0.1")

                # Pre-claim: BOSS_API_KEY works.
                assert legacy.bridge(console_req, db=conn, now=NOW, settings=cfg) is not None

                # Claim with immediate cutoff (the BOSSAPP-1536 default in claim._on_claimed).
                from engine.tests.identity_s5_support import new_id
                pid = new_id("usr")
                migration.ensure_principal(conn, pid, ORG, "user", "active", "Owner", created_by="claim")
                migration.bind(conn, ORG, pid, "arl_owner", "org", ORG, granted_by="claim")
                migration.on_claimed(
                    ORG,
                    pid,
                    db=conn,
                    now=NOW,
                    via="setup_token",
                    settings=cfg,
                    cutoff_console_key_immediately=True,
                )
                legacy.invalidate_cache()

                # Immediately after claim (1 second later), BOSS_API_KEY is refused!
                with pytest.raises(AuthnError) as exc_console:
                    legacy.bridge(console_req, db=conn, now=NOW + timedelta(seconds=1), settings=cfg)
                assert exc_console.value.code == "legacy_credential_retired"

                # Static BOSS_WORKER_API_KEY with explicit 7-day grace works on day 5, refused on day 8.
                worker_credentials.expire_legacy_worker_credentials(
                    conn, ORG, cutoff=NOW + timedelta(days=7), now=NOW
                )
                assert legacy.bridge(worker_req, db=conn, now=NOW + timedelta(days=5), settings=cfg) is not None
                legacy.invalidate_cache()
                with pytest.raises(AuthnError) as exc_worker:
                    legacy.bridge(worker_req, db=conn, now=NOW + timedelta(days=8), settings=cfg)
                assert exc_worker.value.code == "legacy_credential_retired"
                assert conn.execute(
                    sqlt("SELECT retired_at FROM identity_legacy_mappings WHERE org_id = :o AND legacy_kind = 'console_api_key'"),
                    {"o": ORG},
                ).scalar() is not None
            finally:
                trans.rollback()
                migration.forget_seeded()
                legacy.forget_usage()
    finally:
        eng.dispose()
