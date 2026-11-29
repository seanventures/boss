"""The install, the backup and the recovery flag for run data keys (BOSSAPP-1522 part 2, PR C).

Each test fails without the behaviour it names:
  * the API refuses to boot when sealed data's key is gone for good, and does not when the key
    provider is only unreachable; nothing sealed and encryption off is "off";
  * the recovery flag starts without a key check and refuses every content read and sealed write;
  * the keyring is on its own volume in api and worker, owned by boss 0700 in the image, and
    backup.sh never archives it; its own backup step refuses to write inside the backups;
  * a backup records which master keys sealed the data (ids, never material), and a restore says
    what it needs.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest
from sqlalchemy import text

from boss_engine.identity import key_providers as kp
from boss_engine.identity import run_data_keys as rdk

from engine.tests.identity_s5_support import base_world, db, s5_engine  # noqa: F401

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = (ROOT / "scripts/install/community-compose.yml").read_text()


def _service(name: str) -> str:
    start = COMPOSE.index(f"\n  {name}:\n")
    nxt = re.search(r"\n  [a-z][a-z0-9-]*:\n", COMPOSE[start + 5:])
    return COMPOSE[start: start + 5 + (nxt.start() if nxt else len(COMPOSE))]


@pytest.fixture()
def conn(db, tmp_path, monkeypatch):  # noqa: F811
    base_world(db)
    db.execute(text("DELETE FROM run_data_keys"))
    db.execute(text("DELETE FROM run_data_master_keys"))
    monkeypatch.setenv(kp.KEYRING_DIR_ENV, str(tmp_path / "keys"))
    monkeypatch.delenv(rdk.METADATA_ONLY_ENV, raising=False)
    monkeypatch.setattr(rdk, "_default_keyring", None)
    rdk.forget()
    yield db
    rdk.forget()


def test_boot_is_off_with_nothing_sealed_and_refuses_when_the_key_file_is_gone(conn, monkeypatch, tmp_path):
    monkeypatch.delenv(rdk.ENCRYPTION_ENV, raising=False)
    assert rdk.boot(conn) == "off"
    monkeypatch.setenv(rdk.ENCRYPTION_ENV, "on")
    active = rdk.boot(conn)
    assert active.startswith("file:")
    rdk.data_key(conn, scope_kind="code_task_run", scope_id="crun_1", project_id="boss-dogfood")
    for path in (tmp_path / "keys").glob("*.key"):
        path.unlink()
    monkeypatch.setattr(rdk, "_default_keyring", None)
    rdk.forget()
    with pytest.raises(rdk.BootRefused) as refused:
        rdk.boot(conn)
    assert refused.value.code == "master_key_file_missing"
    monkeypatch.delenv(rdk.ENCRYPTION_ENV)
    with pytest.raises(rdk.BootRefused):              # turning encryption off does not hide it
        rdk.boot(conn)


def test_an_unreachable_provider_is_not_a_boot_refusal(conn, monkeypatch):
    monkeypatch.setenv(rdk.ENCRYPTION_ENV, "on")

    class Down:
        kind, binds_aad = "vault-transit", True

        def wrap(self, dek, aad):
            raise kp.KeyProviderUnavailable("unreachable:OSError", provider=self.kind)

        def current_key_id(self):
            raise kp.KeyProviderUnavailable("unreachable:OSError", provider=self.kind)

        def key_ref(self):
            return "transit/boss-run-data"

    keyring = rdk.Keyring(environ={kp.PROVIDER_ENV: "vault-transit"}, factory=lambda *a, **k: Down())
    assert rdk.boot(conn, keyring) == "unreachable"


def test_the_recovery_flag_starts_without_a_key_and_refuses_all_content(conn, monkeypatch):
    monkeypatch.setenv(rdk.ENCRYPTION_ENV, "on")
    monkeypatch.setenv(rdk.METADATA_ONLY_ENV, "1")
    assert rdk.boot(conn) == "metadata_only"
    with pytest.raises(rdk.RunDataKeyError) as refused:
        rdk.data_key(conn, scope_kind="code_task_run", scope_id="crun_1", project_id="boss-dogfood")
    assert refused.value.code == "metadata_only"
    assert rdk.status(conn)["metadata_only"] is True


def test_the_keyring_is_on_its_own_volume_in_api_and_worker():
    for name in ("api", "worker"):
        block = _service(name)
        assert "- boss_community_run_data_keys:/var/lib/boss/run-data-keys" in block, name
        assert "BOSS_RUN_DATA_KEYRING_DIR: ${BOSS_RUN_DATA_KEYRING_DIR:-/var/lib/boss/run-data-keys}" in block
        # OPT-IN (decided 2026-11-29): an upgrade never makes restores need the keyring backup.
        assert "BOSS_RUN_DATA_ENCRYPTION: ${BOSS_RUN_DATA_ENCRYPTION:-}" in block
        assert "BOSS_RUN_DATA_METADATA_ONLY:" in block
    assert "\n  boss_community_run_data_keys:\n" in COMPOSE
    docker = (ROOT / "Dockerfile.community").read_text()
    assert "chown boss:boss /var/lib/boss/run-data-keys" in docker and "chmod 700 /var/lib/boss/run-data-keys" in docker


def test_backup_never_archives_the_keyring_and_its_own_step_keeps_it_apart():
    backup = (ROOT / "scripts/install/backup.sh").read_text()
    kinds = re.search(r"ARCHIVE_KINDS=\(([^)]*)\)", backup).group(1).split()
    assert "run-data-keys" not in kinds and "run_data_keys" not in kinds
    assert "/var/lib/boss/run-data-keys" not in backup
    assert "run_data_master_keys" in backup and "backup-run-data-keys.sh" in backup
    own = (ROOT / "scripts/install/backup-run-data-keys.sh").read_text()
    assert "inside the database backups" in own and "umask 077" in own and "chmod 600" in own
    assert "outside the source checkout" in own
    restore = (ROOT / "scripts/install/restore.sh").read_text()
    assert "run_data_master_keys" in restore and "BOSS_RUN_DATA_METADATA_ONLY=1" in restore
