"""THREAT_MODEL R11: generated install secrets live in 0600 files, not as values in .env.

scripts/install/env_secrets.py moves them out of .env (idempotent, on every lifecycle path); the
services read NAME_FILE through engine/boss_engine/secret_env.py; compose's secrets-init copies
them to a root:boss 0440 volume. These tests hold the class: migration, idempotence, no value left
in .env, no regeneration of a secret that moved to a file, and every generated secret accounted for.
"""
from __future__ import annotations

import importlib.util
import os
import re
import stat
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "engine"))

from boss_engine import secret_env  # noqa: E402


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ES = _load("env_secrets", "scripts/install/env_secrets.py")

# Synthetic values only.
KMS = "c3ludGhldGljLWttcy1rZXktZm9yLXRlc3RzLTAwMDA="
KG = "synthetic-kg-token-0123456789abcdef"
SESSION = "synthetic-session-secret-fedcba9876543210"


def _env(tmp_path: Path, body: str) -> Path:
    env = tmp_path / ".env"
    env.write_text(body)
    os.chmod(env, 0o600)
    return env


def _legacy(tmp_path: Path) -> Path:
    return _env(tmp_path, (
        "COMPOSE_PROJECT_NAME=boss-community\n"
        f"BOSS_KMS_MASTER_KEY={KMS}\n"
        f"BOSS_KG_MCP_HTTP_TOKEN={KG}\n"
        f"BOSS_CONSOLE_SESSION_SECRET={SESSION}\n"
        "BOSS_API_KEY=a1\nBOSS_WORKER_API_KEY=b2\n"
    ))


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_migration_moves_every_value_out_of_env_into_private_files(tmp_path):
    env = _legacy(tmp_path)
    moved = ES.migrate(env)
    assert sorted(moved) == sorted(ES.FILE_BACKED)
    text = env.read_text()
    for secret in (KMS, KG, SESSION):
        assert secret not in text
    directory = tmp_path / "secrets"
    assert _mode(directory) == 0o700
    for name, secret in zip(ES.FILE_BACKED, (KMS, KG, SESSION)):
        path = directory / name.lower()
        assert path.read_text().strip() == secret
        assert _mode(path) == 0o600
        assert f"{name}_FILE={path}" in text
        assert not re.search(rf"^{name}=", text, re.M)
    assert _mode(env) == 0o600
    assert ES.inline_names(env) == []
    assert "COMPOSE_PROJECT_NAME=boss-community" in text  # nothing else touched


def test_migration_is_idempotent(tmp_path):
    env = _legacy(tmp_path)
    ES.migrate(env)
    first = env.read_text()
    files = {p.name: p.read_text() for p in (tmp_path / "secrets").iterdir()}
    assert ES.migrate(env) == []
    assert env.read_text() == first
    assert {p.name: p.read_text() for p in (tmp_path / "secrets").iterdir()} == files


def test_an_inline_value_wins_over_a_different_file_and_the_old_one_is_kept(tmp_path):
    env = _legacy(tmp_path)
    ES.migrate(env)
    # An operator pastes a value back into .env (or restores an old .env).
    env.write_text(env.read_text() + "BOSS_KG_MCP_HTTP_TOKEN=synthetic-replacement-token\n")
    ES.migrate(env)
    target = tmp_path / "secrets" / "boss_kg_mcp_http_token"
    assert target.read_text().strip() == "synthetic-replacement-token"
    kept = list((tmp_path / "secrets").glob("boss_kg_mcp_http_token.replaced-*"))
    assert len(kept) == 1 and kept[0].read_text().strip() == KG
    assert "synthetic-replacement-token" not in env.read_text()
    assert env.read_text().count("BOSS_KG_MCP_HTTP_TOKEN_FILE=") == 1


def test_hydrate_gives_the_values_back_for_carry_forward_and_backups(tmp_path):
    env = _legacy(tmp_path)
    ES.migrate(env)
    out = tmp_path / "hydrated"
    ES.hydrate(env, out)
    text = out.read_text()
    assert f"BOSS_KMS_MASTER_KEY={KMS}\n" in text
    assert f"BOSS_KG_MCP_HTTP_TOKEN={KG}\n" in text
    assert "_FILE=" not in text
    assert _mode(out) == 0o600


def test_a_reference_to_a_missing_file_is_an_error_never_no_key(tmp_path):
    env = _env(tmp_path, f"BOSS_KMS_MASTER_KEY_FILE={tmp_path}/secrets/gone\n")
    with pytest.raises(FileNotFoundError):
        ES.value(env, "BOSS_KMS_MASTER_KEY")


def test_reconcile_never_regenerates_a_secret_that_moved_to_a_file(tmp_path):
    reconcile = _load("reconcile", "scripts/install/reconcile_api_credentials.py")
    env = _legacy(tmp_path)
    ES.migrate(env)
    reconcile.reconcile(env, ensure_worker=True)
    text = env.read_text()
    assert not re.search(r"^BOSS_KMS_MASTER_KEY=", text, re.M)
    assert not re.search(r"^BOSS_KG_MCP_HTTP_TOKEN=", text, re.M)
    assert ES.value(env, "BOSS_KMS_MASTER_KEY") == KMS
    assert ES.value(env, "BOSS_KG_MCP_HTTP_TOKEN") == KG


def test_a_backup_env_copy_carries_the_values_inside_the_archive(tmp_path):
    env = _legacy(tmp_path)
    ES.migrate(env)
    backup = _load("backup_archive", "scripts/install/backup_archive.py")
    lines = backup._hydrated_env_lines(env, tmp_path)
    assert f"BOSS_KMS_MASTER_KEY={KMS}" in lines
    assert not [ln for ln in lines if ln.startswith("BOSS_KMS_MASTER_KEY_FILE=")]
    assert not list(tmp_path.glob(".env.hydrated.*"))


def test_engine_reads_env_first_then_the_file(tmp_path):
    key_file = tmp_path / "k"
    key_file.write_text(KMS + "\n")
    assert secret_env.get("BOSS_KMS_MASTER_KEY", {"BOSS_KMS_MASTER_KEY_FILE": str(key_file)}) == KMS
    assert secret_env.get("BOSS_KMS_MASTER_KEY", {"BOSS_KMS_MASTER_KEY": "inline",
                                                  "BOSS_KMS_MASTER_KEY_FILE": str(key_file)}) == "inline"
    # secrets-init removes the copy when the install has no such secret: absent reads as unset.
    assert secret_env.get("BOSS_KMS_MASTER_KEY", {"BOSS_KMS_MASTER_KEY_FILE": str(tmp_path / "none")}) == ""


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file")
def test_engine_refuses_an_unreadable_file_instead_of_reading_no_key(tmp_path):
    key_file = tmp_path / "k"
    key_file.write_text(KMS)
    os.chmod(key_file, 0)
    try:
        with pytest.raises(secret_env.SecretFileUnreadable):
            secret_env.get("BOSS_KMS_MASTER_KEY", {"BOSS_KMS_MASTER_KEY_FILE": str(key_file)})
    finally:
        os.chmod(key_file, 0o600)


def test_the_kms_store_loads_its_key_from_the_file(tmp_path, monkeypatch):
    from boss_engine.services import secret_backends
    import base64
    key_file = tmp_path / "k"
    key_file.write_text(KMS)
    monkeypatch.delenv("BOSS_KMS_MASTER_KEY", raising=False)
    monkeypatch.setenv("BOSS_KMS_MASTER_KEY_FILE", str(key_file))
    assert secret_backends._load_kms_master_key() == base64.urlsafe_b64decode(KMS)


def test_engine_and_installer_name_the_same_file_backed_set():
    assert tuple(secret_env.FILE_BACKED) == tuple(ES.FILE_BACKED)


def test_every_generated_secret_is_file_backed_or_a_tracked_exception():
    install = (ROOT / "install.sh").read_text()
    generated = set(re.findall(r'^([A-Z][A-Z0-9_]+)="\$\(openssl rand', install, re.M)) - {"BOSS_INSTALL_ID"}
    reconcile = _load("reconcile2", "scripts/install/reconcile_api_credentials.py")
    generated |= set(reconcile.INTERNAL_SERVICE_TOKENS)
    generated |= {"BOSS_APP_DB_PASSWORD", "BOSS_SELFTEST_DB_PASSWORD", "BOSS_BACKUP_DB_PASSWORD",
                  "INFISICAL_ENCRYPTION_KEY", "INFISICAL_AUTH_SECRET"}
    accounted = set(ES.FILE_BACKED) | set(ES.STILL_INLINE)
    assert generated <= accounted, f"generated secret(s) with no file and no tracked reason: {sorted(generated - accounted)}"
    assert not set(ES.FILE_BACKED) & set(ES.STILL_INLINE)


def test_compose_mounts_the_files_and_no_service_takes_a_moved_value_from_env():
    compose = (ROOT / "scripts/install/community-compose.yml").read_text()
    for name in ("BOSS_KMS_MASTER_KEY", "BOSS_KG_MCP_HTTP_TOKEN"):
        secret = name.lower()
        assert f"  {secret}:\n    file: ${{{name}_FILE:-${{BOSS_EMPTY_FILE:-/dev/null}}}}" in compose
        assert f"/run/boss-secrets/{secret}" in compose
        assert f"{name}_FILE:+{secret}" in compose  # secrets-init fails closed when referenced
    assert "for name in boss_kms_master_key boss_kg_mcp_http_token; do" in compose
    assert "install -o 0 -g boss -m 0440" in compose
    # The console no longer takes the session secret at all.
    assert "${BOSS_CONSOLE_SESSION_SECRET" not in compose
    # The services that hold the KMS key read its file copy.
    assert compose.count("BOSS_KMS_MASTER_KEY_FILE: /run/boss-secrets/boss_kms_master_key") == 3
    assert compose.count("boss_community_install_secrets:/run/boss-secrets:ro") == 4


def test_every_lifecycle_path_migrates_and_carries_forward_from_the_files():
    install = (ROOT / "install.sh").read_text()
    hydrate = install.index('env_secrets.py" hydrate "$ENV_FILE" "$_ENV_SNAPSHOT"')
    assert hydrate < install.index('_keep_kms="$(_existing BOSS_KMS_MASTER_KEY')
    assert '_existing() { grep -E "^$1=" "$_ENV_SNAPSHOT"' in install
    assert install.index('mv "$_new_env" "$ENV_FILE"') < install.index('env_secrets.py" migrate "$ENV_FILE"')
    remote = (ROOT / "scripts/install/remote.sh").read_text()
    assert remote.index("mv '$next_env' .env") < remote.index("env_secrets.py migrate .env")
