"""Postgres's memory follows its cap, per host profile, in compose and Helm (perf/postgres-sizing).

The laptop's Postgres ran with the server defaults (shared_buffers 128 MB) inside a 2 GB cap,
against 1.6 GB of knowledge-graph tables and 1.5 GB of events (console performance audit, cause
9). host_sizing.postgres_settings now derives shared_buffers, effective_cache_size, work_mem,
maintenance_work_mem and max_connections from the `db` cap of the 8, 16 and 32 GB profiles;
host_mem_limits.sh writes them to .env beside the caps (recorded, re-sized, an operator's value
kept), compose's `db` command reads them, and the Helm subchart gets the same numbers.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from boss_engine import db_sizing
from boss_engine.services import host_sizing

ROOT = Path(__file__).resolve().parents[2]
INSTALL = ROOT / "scripts" / "install"
COMPOSE = INSTALL / "community-compose.yml"
CHART = ROOT / "deploy" / "helm" / "boss"
MIB = 1024 ** 2

#: The rendered settings per profile: the numbers this PR ships.
EXPECTED = {
    "8": {"shared_buffers": "512MB", "effective_cache_size": "1536MB", "work_mem": "4MB",
          "maintenance_work_mem": "128MB", "max_connections": "200"},
    "16": {"shared_buffers": "640MB", "effective_cache_size": "1920MB", "work_mem": "8MB",
           "maintenance_work_mem": "160MB", "max_connections": "200"},
    "32": {"shared_buffers": "1536MB", "effective_cache_size": "4608MB", "work_mem": "8MB",
           "maintenance_work_mem": "384MB", "max_connections": "300"},
}

FAKE_DOCKER = """#!/usr/bin/env bash
[[ " $* " == *MemTotal* && -n "${FAKE_MEM_BYTES:-}" ]] && { echo "$FAKE_MEM_BYTES"; exit 0; }
exit 1
"""


def _mb(value: str) -> int:
    return int(value.removesuffix("MB"))


@pytest.mark.parametrize("profile", ["8", "16", "32"])
def test_each_profile_sizes_postgres_from_its_cap(profile: str) -> None:
    plan = host_sizing.plan(int(profile) * 1024)
    got = plan.postgres
    assert got == EXPECTED[profile]
    cap = plan.limits_mb["db"]
    # The buffers and three autovacuum workers' maintenance memory leave the cap room for
    # connections and the page cache.
    assert _mb(got["shared_buffers"]) + 3 * _mb(got["maintenance_work_mem"]) <= cap // 2
    assert _mb(got["shared_buffers"]) <= cap // 4
    assert _mb(got["effective_cache_size"]) < cap
    # max_connections holds what db_sizing says the install asks for: the API's several worker
    # processes, the build runner's pools and the rest of the stack.
    runner = db_sizing.process_peak({**db_sizing.knobs({}), "BOSS_DB_POOL_SIZE": 5,
                                     "BOSS_DB_MAX_OVERFLOW": 5})
    assert int(got["max_connections"]) >= db_sizing.demand({}, 4) + runner


def test_no_cap_sizes_from_the_profile_and_an_operator_value_is_kept() -> None:
    assert host_sizing.postgres_settings(0, "8") == EXPECTED["8"]
    mine = host_sizing.postgres_settings(2048, "8", {"BOSS_PG_SHARED_BUFFERS": "1GB",
                                                     "BOSS_PG_MAX_CONNECTIONS": "100"})
    assert mine["shared_buffers"] == "1GB" and mine["max_connections"] == "100"
    assert mine["work_mem"] == "8MB"            # (2048 - 1024) // 100, around the kept values
    # An operator's db cap moves the settings with it.
    assert host_sizing.plan(8192, kept={"BOSS_DB_MEM_LIMIT": "4g"}).postgres["shared_buffers"] == "1024MB"


# ---- compose: what the installer writes, rendered into the db command ----------------------

def _env(tmp_path: Path, mem_mb: int) -> dict[str, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name, body in {"docker": FAKE_DOCKER, "sudo": "#!/bin/sh\nexit 1\n"}.items():
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    env = {k: v for k, v in os.environ.items()
           if not k.endswith("_MEM_LIMIT") and not k.startswith("BOSS_PG_")
           and k not in ("BOSS_DOCKER_CMD", "COMPOSE_PROFILES")}
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    env["FAKE_MEM_BYTES"] = str(mem_mb * MIB)
    return env


def _start(tmp_path: Path, mem_mb: int) -> str:
    env_file = tmp_path / ".env"
    said = ""
    for helper in ("worker_mem_limit.sh", "host_mem_limits.sh"):
        done = subprocess.run(["bash", str(INSTALL / helper), str(env_file)], text=True,
                              capture_output=True, env=_env(tmp_path, mem_mb), timeout=60)
        assert done.returncode == 0, done.stderr
        said += done.stderr
    return said


def _last(env_file: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in env_file.read_text().splitlines():
        key, _, value = line.partition("=")
        out[key] = value
    return out


_VAR = re.compile(r"\$\{([A-Z0-9_]+):-([^}]*)\}")


def _db_flags(env: dict[str, str]) -> dict[str, str]:
    """compose's `db` command with .env substituted, as {setting: value}."""
    command = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]["db"]["command"]
    flags: dict[str, str] = {}
    for arg in command:
        arg = _VAR.sub(lambda m: env.get(m.group(1)) or m.group(2), str(arg))
        if "=" in arg:
            key, _, value = arg.partition("=")
            flags[key] = value
    return flags


@pytest.mark.parametrize("profile", ["8", "16", "32"])
def test_the_installer_writes_each_profile_and_compose_renders_it(tmp_path: Path, profile: str) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("BOSS_API_KEY=not-a-real-secret\nBOSS_GRAFANA_PORT=3002\n")
    _start(tmp_path, int(profile) * 1024)
    flags = _db_flags(_last(env_file))
    for name, value in EXPECTED[profile].items():
        assert flags[name] == value, name
    assert flags["shared_preload_libraries"] == "age"      # the existing flags stay


def test_unsized_compose_keeps_postgres_defaults() -> None:
    flags = _db_flags({})
    assert flags["shared_buffers"] == "128MB" and flags["max_connections"] == "200"


def test_an_upgrade_resizes_boss_values_and_keeps_the_operators(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("BOSS_API_KEY=not-a-real-secret\nBOSS_GRAFANA_PORT=3002\n")
    _start(tmp_path, 8192)
    with env_file.open("a") as fh:                      # the operator sets one by hand
        fh.write("BOSS_PG_WORK_MEM=16MB\n")
    before = env_file.read_text()
    said = _start(tmp_path, 32768)                       # Docker given 32 GB
    got = _last(env_file)
    assert env_file.read_text().startswith(before)       # appended, never rewritten
    assert got["BOSS_PG_SHARED_BUFFERS"] == "1536MB"
    assert got["BOSS_PG_MAX_CONNECTIONS"] == "300"
    assert got["BOSS_PG_WORK_MEM"] == "16MB"
    assert "BOSS_PG_SHARED_BUFFERS 512MB -> 1536MB" in said
    # The same size again changes nothing.
    again = env_file.read_text()
    _start(tmp_path, 32768)
    assert env_file.read_text() == again


# ---- Helm: the same numbers in each profile's values and the subchart ----------------------

@pytest.mark.parametrize("profile", ["8", "16", "32"])
def test_helm_profiles_carry_the_same_settings(profile: str) -> None:
    values = yaml.safe_load((CHART / f"values-size-{profile}gb.yaml").read_text(encoding="utf-8"))
    pg = values["postgres"]
    want = EXPECTED[profile]
    assert pg["sharedBuffers"] == want["shared_buffers"]
    assert pg["effectiveCacheSize"] == want["effective_cache_size"]
    assert pg["workMem"] == want["work_mem"]
    assert pg["maintenanceWorkMem"] == want["maintenance_work_mem"]
    assert str(pg["maxConnections"]) == want["max_connections"]


def test_the_subchart_passes_every_setting_and_defaults_to_the_16gb_profile() -> None:
    template = (CHART / "charts/postgres/templates/statefulset.yaml").read_text(encoding="utf-8")
    defaults = yaml.safe_load((CHART / "charts/postgres/values.yaml").read_text(encoding="utf-8"))
    names = {"shared_buffers": "sharedBuffers", "effective_cache_size": "effectiveCacheSize",
             "work_mem": "workMem", "maintenance_work_mem": "maintenanceWorkMem",
             "max_connections": "maxConnections"}
    for setting, value in names.items():
        assert f"- {setting}={{{{ .Values.{value} }}}}" in template, setting
        assert str(defaults[value]) == EXPECTED["16"][setting], value


@pytest.mark.skipif(not shutil.which("helm"), reason="helm is not on PATH (CI's deploy job has it)")
@pytest.mark.parametrize("profile", ["8", "16", "32"])
def test_helm_renders_each_profile(profile: str) -> None:
    done = subprocess.run(
        ["helm", "template", "t", str(CHART), "-f", str(CHART / f"values-size-{profile}gb.yaml"),
         "--set", "postgres.enabled=true"], capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    for doc in yaml.safe_load_all(done.stdout):
        if doc and doc.get("kind") == "StatefulSet" and doc["metadata"]["name"].endswith("postgres"):
            args = doc["spec"]["template"]["spec"]["containers"][0]["args"]
            for setting, value in EXPECTED[profile].items():
                assert f"{setting}={value}" in args, setting
            return
    pytest.fail("no postgres StatefulSet rendered")
