"""The install's own model/CLI credentials are read on the SYSTEM path (fix/claude-token-secret-ref).

Regression: after an upgrade every Claude call failed with

    could not read the stored CLAUDE_CODE_OAUTH_TOKEN: secret ref sref_… refused: legacy system
    material cannot be read through a project reference

because the harness's by-name system read (cli_harness.stored_credential → resolve_system_ref)
found the project's reference row and resolved it with the PROJECT rule of BOSSAPP-1489, which
refuses system material — and the login, stored before owner_scope existed, was unowned under a
reserved BOSS_SUBSCRIPTION_* key. Setup's check read the store by name with no project, so it
said Working.

Covered here: the exact refusal reproduced and fixed on the system path; the Claude Code token
reference read; the boot migration that re-scopes legacy unowned install material; the rule that
a project reference still cannot read system material; readiness making the harness's own read.
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text

URL = os.environ.get("BOSS_TEST_DATABASE_URL", "")
needs_db = pytest.mark.skipif(
    not URL or "test" not in URL.lower(),
    reason="needs BOSS_TEST_DATABASE_URL naming a disposable database",
)

SCHEMA = Path(__file__).resolve().parents[2] / "db" / "schema.sql"
MIGRATION_MARK = "fix/claude-token-secret-ref (stream: token-regression)"


@pytest.fixture(scope="module")
def eng():
    from boss_engine.config import Settings
    from boss_engine.db import ensure_schema

    engine = create_engine(URL, future=True)
    ensure_schema(engine, Settings())
    yield engine
    engine.dispose()


def _project(eng) -> str:
    sfx = uuid4().hex[:8]
    org, ws, proj = f"org_scr_{sfx}", f"ws_scr_{sfx}", f"proj_scr_{sfx}"
    with eng.begin() as c:
        c.execute(text("INSERT INTO orgs (id, name) VALUES (:o, :o)"), {"o": org})
        c.execute(text("INSERT INTO workspaces (id, org_id, name) VALUES (:w, :o, :w)"),
                  {"w": ws, "o": org})
        c.execute(text("INSERT INTO projects (id, workspace_id, name, slug) "
                       "VALUES (:p, :w, :p, :p)"), {"p": proj, "w": ws})
    return proj


def _legacy_material(eng, key: str, value: str) -> None:
    """Material as a pre-BOSSAPP-1489 install left it: no owner_scope."""
    from boss_engine.services.secret_backends import DatabaseBackend, _aes_gcm_encrypt

    blob = _aes_gcm_encrypt(DatabaseBackend(engine=eng)._write_key(),  # noqa: SLF001
                            value.encode("utf-8"))
    with eng.begin() as c:
        c.execute(text(
            "INSERT INTO secret_material (ref_key, ciphertext, owner_scope) "
            "VALUES (:k, :v, NULL) ON CONFLICT (ref_key) DO UPDATE "
            "SET ciphertext = EXCLUDED.ciphertext, owner_scope = NULL"), {"k": key, "v": blob})


def _subscription_ref(eng, project_id: str, key: str) -> str:
    """The reference put_secret writes for a subscription credential (scope_id 'subscription')."""
    ref = f"sref_scr_{uuid4().hex[:12]}"
    with eng.begin() as c:
        c.execute(text(
            "INSERT INTO secret_refs (id, project_id, scope_type, scope_id, ref_kind, ref_key, "
            "provider, storage_backend, status, metadata, created_by) "
            "VALUES (:i, :p, 'project', 'subscription', 'database', :k, 'anthropic', "
            "'database', 'active', '{\"raw_secret_stored\": false}'::jsonb, 'ceo')"),
            {"i": ref, "p": project_id, "k": key})
    return ref


def _owner(eng, key: str):
    with eng.begin() as c:
        return c.execute(text("SELECT owner_scope FROM secret_material WHERE ref_key = :k"),
                         {"k": key}).scalar()


@needs_db
def test_legacy_stored_cli_token_reads_on_the_system_path(eng, monkeypatch):
    """The exact production refusal, reproduced: legacy unowned material + the project's ref."""
    from boss_engine.config import Settings
    from boss_engine.services.cli_harness import SUBSCRIPTION_SECRET_SCOPE, stored_credential
    from boss_engine.services.secret_backends import SecretUnavailable, resolve_secret_ref
    from boss_engine.services.secrets_service import legacy_ref_key_for

    monkeypatch.setenv("BOSS_COMMUNITY_SECRET_STORE", "database")
    settings = Settings()
    project = _project(eng)
    name = f"TEST_CLI_TOKEN_{uuid4().hex[:8].upper()}"
    key = legacy_ref_key_for(SUBSCRIPTION_SECRET_SCOPE, name)
    _legacy_material(eng, key, "legacy-login-ok")
    ref = _subscription_ref(eng, project, key)

    # The project rule is what refused the harness: it still refuses a plain project read.
    with eng.begin() as c, pytest.raises(SecretUnavailable, match="legacy system material"):
        resolve_secret_ref(c, ref, settings, project_id=project)

    # The harness's own read (with the project, as a build makes it) now resolves.
    with eng.begin() as c:
        got = stored_credential(settings, name, strict=True, include_env=False,
                                connection=c, project_id=project)
    assert got == "legacy-login-ok"


@needs_db
def test_claude_token_reference_reads_on_the_system_path(eng, monkeypatch):
    from boss_engine.config import Settings
    from boss_engine.services import claude_credential as cc
    from boss_engine.services.cli_harness import CredentialStoreUnavailable

    monkeypatch.setenv("BOSS_COMMUNITY_SECRET_STORE", "database")
    settings = Settings()
    project = _project(eng)
    key = f"BOSS_SUBSCRIPTION_TEST_TOKEN_{uuid4().hex[:8].upper()}"
    _legacy_material(eng, key, "claude-login-ok")
    ref = _subscription_ref(eng, project, key)
    with eng.begin() as c:
        with pytest.raises(CredentialStoreUnavailable):
            cc._resolve_ref(c, settings, ref, project)        # the project rule: refused
        assert cc._resolve_ref(c, settings, ref, project, system_keys=(key,)) == "claude-login-ok"
    # The token's own names are exactly what the system read admits.
    assert cc.TOKEN_NAME in cc._subscription_token_keys()


@needs_db
def test_project_reference_still_cannot_read_system_material(eng, monkeypatch):
    from boss_engine.config import Settings
    from boss_engine.services.secret_backends import (
        SYSTEM_PRINCIPAL,
        DatabaseBackend,
        SecretUnavailable,
        resolve_secret_ref,
    )

    monkeypatch.setenv("BOSS_COMMUNITY_SECRET_STORE", "database")
    settings = Settings()
    project = _project(eng)
    sys_key = f"BOSS_LLM_GATEWAY_SCR_{uuid4().hex[:8].upper()}"
    DatabaseBackend(engine=eng).put(sys_key, "sk-system-only")        # owner 'system'
    rogue = f"sref_scr_rogue_{uuid4().hex[:10]}"
    with eng.begin() as c:
        c.execute(text(
            "INSERT INTO secret_refs (id, project_id, scope_type, scope_id, ref_kind, ref_key, "
            "provider, storage_backend, status, created_by) "
            "VALUES (:i, :p, 'project', :p, 'database', :k, 'openai', 'database', 'active', 'u')"),
            {"i": rogue, "p": project, "k": sys_key})
    with eng.begin() as c:
        with pytest.raises(SecretUnavailable, match="system"):
            resolve_secret_ref(c, rogue, settings, project_id=project)
        # The system path admits only the keys it asked for, never another system key.
        with pytest.raises(SecretUnavailable, match="system"):
            resolve_secret_ref(c, rogue, settings, project_id=project,
                               principal=SYSTEM_PRINCIPAL, system_keys=("BOSS_SUBSCRIPTION_X",))
    # And a reserved key a non-system writer owns is never admitted by the system path.
    other = f"BOSS_SUBSCRIPTION_SCR_{uuid4().hex[:8].upper()}"
    DatabaseBackend(engine=eng).put(other, "other-project", owner_scope="project:elsewhere")
    ref2 = f"sref_scr_other_{uuid4().hex[:10]}"
    with eng.begin() as c:
        c.execute(text(
            "INSERT INTO secret_refs (id, project_id, scope_type, scope_id, ref_kind, ref_key, "
            "provider, storage_backend, status, created_by) "
            "VALUES (:i, :p, 'project', :p, 'database', :k, 'anthropic', 'database', 'active', "
            "'u')"), {"i": ref2, "p": project, "k": other})
    with eng.begin() as c, pytest.raises(SecretUnavailable, match="another scope"):
        resolve_secret_ref(c, ref2, settings, project_id=project,
                           principal=SYSTEM_PRINCIPAL, system_keys=(other,))


def _migration_statements() -> list[str]:
    tail = SCHEMA.read_text(encoding="utf-8").split(MIGRATION_MARK, 1)[1].split("\n", 1)[1]
    body = "\n".join(line for line in tail.splitlines() if not line.lstrip().startswith("--"))
    return [s.strip() for s in body.split(";") if s.strip()][:2]


@needs_db
def test_upgrade_migration_rescopes_legacy_install_material(eng, monkeypatch):
    from boss_engine.config import Settings
    from boss_engine.services.secret_backends import resolve_secret_ref

    monkeypatch.setenv("BOSS_COMMUNITY_SECRET_STORE", "database")
    settings = Settings()
    project = _project(eng)
    sfx = uuid4().hex[:8].upper()
    sub_key = f"BOSS_SUBSCRIPTION_MIG_{sfx}"           # Setup's saved login, with its ref
    bare_key = f"BOSS_SUBSCRIPTION_BARE_{sfx}"         # written by name, no ref
    plain_key = f"BOSS_PLAIN_MIG_{sfx}"               # not a reserved key: never guessed
    for k in (sub_key, bare_key, plain_key):
        _legacy_material(eng, k, f"v-{k}")
    ref = _subscription_ref(eng, project, sub_key)

    statements = _migration_statements()
    assert len(statements) == 2 and all(s.upper().startswith("UPDATE") for s in statements)
    for _ in range(2):                                  # idempotent: boot applies it every time
        raw = eng.raw_connection()                      # as ensure_schema runs it: no params
        try:
            with raw.cursor() as cursor:
                for stmt in statements:
                    cursor.execute(stmt)
            raw.commit()
        finally:
            raw.close()

    assert _owner(eng, sub_key) == "project:subscription"
    assert _owner(eng, bare_key) == "system"
    assert _owner(eng, plain_key) is None
    # Re-scoped as a fresh Setup save would be: the project's reference resolves again.
    with eng.begin() as c:
        assert resolve_secret_ref(c, ref, settings, project_id=project) == f"v-{sub_key}"


def test_migration_is_in_schema_and_mirrored_by_the_backfill():
    from boss_engine.services import secret_backends

    assert MIGRATION_MARK in SCHEMA.read_text(encoding="utf-8")
    src = Path(secret_backends.__file__).read_text(encoding="utf-8")
    assert re.search(r"owner_scope = 'project:subscription'", src)


# ── readiness makes the harness's read ──────────────────────────────────────────────────────


def test_readiness_refuses_when_the_harness_read_is_refused(monkeypatch):
    """Setup can never show Working while a build cannot read the token."""
    from boss_engine.services import claude_credential, setup_actions, setup_service
    from boss_engine.services.cli_harness import CredentialStoreUnavailable

    def refused(settings, *, connection=None, project_id=None):
        assert project_id == "proj_x" and connection is not None
        raise CredentialStoreUnavailable(
            "CLAUDE_CODE_OAUTH_TOKEN",
            "secret ref sref_x refused: legacy system material cannot be read through a "
            "project reference", transient=False)

    def never(*a, **k):
        raise AssertionError("the CLI must not be proved on a credential the harness cannot read")

    monkeypatch.setattr(claude_credential, "resolve_claude_credential", refused)
    monkeypatch.setattr(setup_service, "governed_proof", never)
    proof = setup_actions._subscription_proof(object(), object(), "proj_x", "claude_code",
                                              "system", long_lived_known=True)
    assert proof["ok"] is False and proof["state"] == "key_unreadable"
    assert "legacy system material" in proof["error"]


def test_readiness_proves_after_the_same_read_succeeds(monkeypatch):
    from boss_engine.services import claude_credential, setup_actions, setup_service

    reads: list[str] = []
    monkeypatch.setattr(claude_credential, "resolve_claude_credential",
                        lambda settings, *, connection=None, project_id=None:
                        reads.append(project_id))
    monkeypatch.setattr(setup_service, "governed_proof",
                        lambda *a, **k: {"ok": True})
    monkeypatch.setattr(setup_actions.setup_view, "claude_login_state",
                        lambda state, **k: (state, None))
    proof = setup_actions._subscription_proof(object(), object(), "proj_y", "claude_code",
                                              "system", db_engine=object(),
                                              long_lived_known=True)
    assert reads == ["proj_y"] and proof["state"] == "working"


def test_readiness_and_build_share_one_resolution():
    """The divergence guard: the build's bind and the readiness check call the same resolver."""
    import inspect

    from boss_engine.services import claude_credential, setup_actions

    assert "resolve_claude_credential(" in inspect.getsource(
        setup_actions.harness_credential_refusal)
    assert "resolve_claude_credential(" in inspect.getsource(
        claude_credential.bind_claude_credential)
