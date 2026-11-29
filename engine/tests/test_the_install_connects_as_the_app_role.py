"""BOSSAPP-1535 (threat model R26): a compose install's services connect to Postgres as boss_app,
and only the API's entrypoint holds the owner's credentials, for the migration it runs before the
API starts. These pin the wiring; the role's privileges are proven on a real database in
test_the_app_role_cannot_change_the_schema.py.

* every service that reaches BOSS's database does so as boss_app; the owner's URL is the API's
  BOSS_DB_OWNER_URL only, and self-fix's test database is boss_selftest's;
* the entrypoint runs the migration before the service, as its own uid, from the root-owned copy
  of the code, and starts the service without the owner's URL or the role passwords;
* install.sh's .env pipeline mints both role passwords once and keeps them on every rerun and
  archive update (reconcile_api_credentials.py, restore_preserved_env.sh).
"""
from __future__ import annotations

import os
import re
import stat
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = (ROOT / "scripts/install/community-compose.yml").read_text()
ENTRYPOINT = ROOT / "scripts/sandbox/entrypoint.sh"


def _services() -> dict[str, str]:
    """Each top-level service's block of the compose file, by name."""
    body = COMPOSE.split("\nservices:\n", 1)[1].split("\nvolumes:\n", 1)[0]
    out, name = {}, None
    for line in body.splitlines():
        m = re.match(r"^  ([a-z][a-z0-9_-]*):\s*$", line)
        if m:
            name = m.group(1)
            out[name] = ""
        elif name:
            out[name] += line + "\n"
    return out


def test_every_service_on_bosss_database_connects_as_the_app_role():
    services = _services()
    on_db = {n: b for n, b in services.items() if "@db:5432/boss\n" in b}
    assert {"api", "worker", "kg-mcp", "egress", "model-gateway"} <= set(on_db)
    for name, block in on_db.items():
        urls = re.findall(r"^\s+DATABASE_URL: (\S+)", block, re.M)
        assert urls and all(u.startswith("postgresql+psycopg://boss_app:${BOSS_APP_DB_PASSWORD:?") for u in urls), name
    owners = [n for n, b in services.items() if "BOSS_DB_OWNER_URL" in b]
    assert owners == ["api"]
    assert re.search(r"BOSS_DB_OWNER_URL: postgresql\+psycopg://boss:\$\{BOSS_DB_PASSWORD:\?", services["api"])
    for name, block in services.items():
        for url in re.findall(r"BOSS_SELF_FIX_TEST_DATABASE_URL: (\S+)", block):
            assert url.startswith("postgresql+psycopg://boss_selftest:${BOSS_SELFTEST_DB_PASSWORD:?"), name
    # The owner's password reaches no other service as a database login (the db server itself and
    # the optional Infisical, which has its own database, aside).
    for name, block in services.items():
        if name in ("api", "db", "db-test", "infisical"):
            continue
        assert "boss:${BOSS_DB_PASSWORD" not in block, name


def test_a_service_that_logs_in_as_the_app_role_starts_after_the_api_made_it():
    services = _services()
    for name in ("worker", "kg-mcp", "egress", "model-gateway"):
        assert re.search(r"depends_on:\n\s+api:\n\s+condition: service_healthy", services[name]), name


def _fake_root(tmp_path: Path) -> tuple[Path, Path]:
    """A PATH whose python3 records how it was called and with which owner settings."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "calls.log"
    python = bin_dir / "python3"
    python.write_text("#!/bin/sh\n"
                      f"printf '%s|owner=%s\\n' \"$*\" \"${{BOSS_DB_OWNER_URL:+set}}\" >> '{log}'\n"
                      "case \"$*\" in *db_roles*) exit \"${FAKE_MIGRATE_RC:-0}\" ;; esac\nexit 0\n")
    python.chmod(python.stat().st_mode | stat.S_IEXEC)
    return bin_dir, log


@pytest.mark.skipif(os.geteuid() == 0, reason="runs the entrypoint's non-root path")
def test_the_entrypoint_migrates_first_and_starts_the_service_without_the_owner(tmp_path):
    bin_dir, log = _fake_root(tmp_path)
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "BOSS_DB_OWNER_URL": "postgresql://owner-placeholder",
           "BOSS_APP_DB_PASSWORD": "app-placeholder", "BOSS_SELFTEST_DB_PASSWORD": "st-placeholder",
           "DATABASE_URL": "postgresql://boss_app-placeholder"}
    done = subprocess.run(["sh", str(ENTRYPOINT), "env"], env=env, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    calls = log.read_text().splitlines()
    assert any("'migrate'" in c and c.endswith("owner=set") for c in calls), calls
    # Not root: the owner's long-running maintenance never runs under the service's own uid.
    assert not any("'maintain'" in c for c in calls), calls
    assert "maintenance is skipped" in done.stderr
    service_env = dict(line.split("=", 1) for line in done.stdout.splitlines() if "=" in line)
    assert "DATABASE_URL" in service_env
    for name in ("BOSS_DB_OWNER_URL", "BOSS_APP_DB_PASSWORD", "BOSS_SELFTEST_DB_PASSWORD"):
        assert name not in service_env, name


@pytest.mark.skipif(os.geteuid() == 0, reason="runs the entrypoint's non-root path")
def test_a_failed_migration_stops_the_start(tmp_path):
    bin_dir, _log = _fake_root(tmp_path)
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "BOSS_DB_OWNER_URL": "postgresql://owner-placeholder",
           "FAKE_MIGRATE_RC": "1"}
    done = subprocess.run(["sh", str(ENTRYPOINT), "echo", "service-started"], env=env,
                          capture_output=True, text=True, timeout=60)
    assert done.returncode != 0 and "service-started" not in done.stdout
    assert "migration failed" in done.stderr


@pytest.mark.skipif(os.geteuid() == 0, reason="runs the entrypoint's non-root path")
def test_without_an_owner_url_nothing_migrates(tmp_path):
    bin_dir, log = _fake_root(tmp_path)
    done = subprocess.run(["sh", str(ENTRYPOINT), "echo", "service-started"],
                          env={"PATH": f"{bin_dir}:/usr/bin:/bin"}, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0 and "service-started" in done.stdout
    assert not any("db_roles" in c for c in log.read_text().splitlines())


def test_the_root_path_migrates_as_its_own_uid_from_the_root_owned_copy():
    text = ENTRYPOINT.read_text()
    maintain = text.split("(as_owner migrate)", 1)[1].split("\n}", 1)[0]
    assert 'if [ "$(id -u)" = "0" ]; then\n    (as_owner maintain) </dev/null &' in maintain
    assert 'MIGRATE_UID="${BOSS_MIGRATE_UID:-60990}"' in text
    assert "setpriv --reuid=\"$MIGRATE_UID\"" in text and "python3 -I -B" in text
    assert "MIGRATE_CODE=/opt/boss-owner" in text
    before, after = text.rsplit("exec setpriv --reuid=boss", 1)
    assert before.rstrip().endswith("migrate_as_owner") and "$(without_owner_env)" in after.split("\n\n")[0]
    docker = (ROOT / "Dockerfile.community").read_text()
    assert "--chown=root:root /app/engine/boss_engine /opt/boss-owner/engine/boss_engine" in docker
    assert "--chown=root:root /app/db /opt/boss-owner/db" in docker


def _reconcile(tmp_path: Path, body: str, ensure_worker: bool) -> dict[str, str]:
    import importlib.util

    spec = importlib.util.spec_from_file_location("reconcile", ROOT / "scripts/install/reconcile_api_credentials.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    env = tmp_path / ".env"
    env.write_text(body)
    mod.reconcile(env, ensure_worker=ensure_worker)
    return dict(line.split("=", 1) for line in env.read_text().splitlines() if "=" in line)


@pytest.mark.parametrize("ensure_worker", [False, True])
def test_the_role_passwords_are_minted_once_and_never_replaced(tmp_path, ensure_worker):
    first = _reconcile(tmp_path, "BOSS_API_KEY=a1\nBOSS_WORKER_API_KEY=b2\n", ensure_worker)
    for key in ("BOSS_APP_DB_PASSWORD", "BOSS_SELFTEST_DB_PASSWORD"):
        assert re.fullmatch(r"[0-9a-f]{48}", first[key]), key
    assert first["BOSS_APP_DB_PASSWORD"] != first["BOSS_SELFTEST_DB_PASSWORD"]
    kept = _reconcile(tmp_path, "BOSS_API_KEY=a1\nBOSS_WORKER_API_KEY=b2\nBOSS_APP_DB_PASSWORD=keep1\n"
                                "BOSS_SELFTEST_DB_PASSWORD=keep2\n", ensure_worker)
    assert kept["BOSS_APP_DB_PASSWORD"] == "keep1" and kept["BOSS_SELFTEST_DB_PASSWORD"] == "keep2"


def test_a_rerun_keeps_the_role_passwords(tmp_path):
    old, new = tmp_path / "old.env", tmp_path / "new.env"
    old.write_text("BOSS_APP_DB_PASSWORD=from-old\nBOSS_SELFTEST_DB_PASSWORD=from-old-2\n")
    new.write_text("BOSS_API_KEY=x\n")
    subprocess.run(["sh", str(ROOT / "scripts/install/restore_preserved_env.sh"), str(old), str(new)],
                   check=True, capture_output=True, timeout=30)
    text = new.read_text()
    assert "BOSS_APP_DB_PASSWORD=from-old\n" in text and "BOSS_SELFTEST_DB_PASSWORD=from-old-2\n" in text


def test_the_owner_copy_is_readable_by_the_migration_uid_whatever_the_checkout_umask():
    """install.sh runs under umask 077, so its checkout's files are 0600: copied as they are, the
    root-owned /opt/boss-owner could not be imported by uid 60990 and the API never started
    (2026-11-29). Every stage that makes the copy opens it to all uids, write to root only."""
    docker = (ROOT / "Dockerfile.community").read_text()
    stages = docker.split("\nFROM ")
    copying = [s for s in stages if "/opt/boss-owner/engine/boss_engine" in s]
    assert copying
    for stage in copying:
        assert "RUN chmod -R a+rX,go-w /opt/boss-owner" in stage, stage.splitlines()[0]
    assert "chmod -R a+rX,go-w /app" in docker
