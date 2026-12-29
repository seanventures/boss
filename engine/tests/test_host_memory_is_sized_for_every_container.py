"""Every container's memory cap comes from the host's real memory, and the caps fit (Phase 0b-B).

WS1 memory (2026-12-28): on the laptop's 7.65 GiB Docker VM only the worker's cap was derived;
the API (which runs every build) had none and the fixed caps summed past the machine, so a heavy
build swapped the whole VM. host_sizing.py is now the one plan (8 / 16 / 32 GB profiles, the
API gets what is left), scripts/install/host_mem_limits.sh appends it to .env on every path that
(re)creates containers, and install.sh and the System Doctor say when a host is too small to
build on (it still runs packs and apps).
"""
from __future__ import annotations

import os
import re
import stat
import subprocess
from pathlib import Path

import pytest

from boss_engine.services import admission, host_sizing, system_doctor

ROOT = Path(__file__).resolve().parents[2]
HELPER = ROOT / "scripts" / "install" / "host_mem_limits.sh"
COMPOSE = ROOT / "scripts" / "install" / "community-compose.yml"
MIB = 1024 ** 2

FAKE_DOCKER = """#!/usr/bin/env bash
[[ " $* " == *MemTotal* && -n "${FAKE_MEM_BYTES:-}" ]] && { echo "$FAKE_MEM_BYTES"; exit 0; }
exit 1
"""


@pytest.mark.parametrize("total_mb", [7836, 8192, 10240, 12288, 15360, 16384, 28672, 32768,
                                      65536])
def test_the_caps_sum_to_the_machine_less_headroom(total_mb: int) -> None:
    for dev in (False, True):
        got = host_sizing.plan(total_mb, dev=dev)
        assert set(got.limits_mb) == set(host_sizing.KEYS)
        if got.limits_mb["api"] == 0:
            # The test database on an 8 GB machine leaves the API under its floor: it is left
            # uncapped and said, never squeezed below what the control plane needs.
            assert dev and not got.fits_builds and any("uncapped" in n for n in got.notes)
            continue
        assert all(v > 0 for v in got.limits_mb.values()), got.limits_mb
        assert got.sum_mb + got.headroom_mb <= total_mb, (total_mb, dev, got.as_dict())
        assert got.headroom_mb >= max(host_sizing.HEADROOM_MIN_MB, total_mb // 10)


def test_the_profiles_are_chosen_by_dockers_memory() -> None:
    assert host_sizing.profile_for(7836) == "8"
    assert host_sizing.profile_for(15359) == "8" and host_sizing.profile_for(15360) == "16"
    assert host_sizing.profile_for(32768) == "32"


def test_the_laptop_runs_packs_but_is_said_too_small_to_build() -> None:
    got = host_sizing.plan(7836)                     # the laptop's 7.65 GiB VM
    assert got.fits_run and not got.fits_builds
    assert "too little to build with agents" in got.verdict()
    assert "10 GB minimum, 16 GB recommended" in got.verdict()
    assert got.limits_mb["api"] >= host_sizing.API_RUN_MIN_MB   # a cap: builds stop inside it
    assert host_sizing.plan(16384).fits_builds
    assert host_sizing.plan(10240).fits_builds
    small = host_sizing.plan(6144)
    assert not small.fits_run and "about 8 GB to run" in small.verdict()


def test_an_operators_cap_is_kept_and_a_squeezing_one_leaves_the_api_uncapped() -> None:
    got = host_sizing.plan(16384, kept={"BOSS_DB_MEM_LIMIT": "2g"})
    assert got.limits_mb["db"] == 2048 and "db" in got.kept
    assert got.fits_builds
    # boss-1: the old 35% worker (5734m) kept. Capping the API at what is left would stop the
    # builds that run today, so the API stays uncapped and the verdict names the cap to change.
    old = host_sizing.plan(16384, kept={"BOSS_WORKER_MEM_LIMIT": "5734m"})
    assert old.limits_mb["worker"] == 5734 and old.limits_mb["api"] == 0
    assert "BOSS_WORKER_MEM_LIMIT" in old.verdict() and "boss update" in old.verdict()
    # The profile's own value, kept, squeezes nothing: the API still gets its cap.
    same = host_sizing.plan(7836, kept={"BOSS_WORKER_MEM_LIMIT": "768m"})
    assert same.limits_mb["api"] == host_sizing.plan(7836).limits_mb["api"]
    assert host_sizing.plan(7836, kept={"BOSS_API_MEM_LIMIT": "0"}).limits_mb["api"] == 0


@pytest.mark.parametrize("raw, mb", [("512m", 512), ("2g", 2048), ("1.5g", 1536), ("0", 0),
                                     ('"6g"', 6144), (str(256 * MIB), 256), ("junk", None)])
def test_compose_memory_values_parse(raw: str, mb) -> None:
    assert host_sizing.parse_mb(raw) == mb


def test_every_sized_container_reads_its_cap_from_env() -> None:
    compose = COMPOSE.read_text()
    for key in host_sizing.KEYS.values():
        assert re.search(r"mem_limit: \$\{" + key + r":-[0-9]+[mg]?\}", compose), key


def test_a_reinstall_carries_the_caps_forward() -> None:
    text = (ROOT / "scripts" / "install" / "restore_preserved_env.sh").read_text()
    fill = text.split('FILL_IF_BLANK="', 1)[1].split('"', 1)[0].split()
    for key in host_sizing.KEYS.values():
        if key != "BOSS_WORKER_MEM_LIMIT":            # install.sh writes the worker's line
            assert key in fill, key


def test_install_says_how_big_the_machine_is() -> None:
    text = (ROOT / "install.sh").read_text()
    assert "host_mem_limits.sh" in text and "boss_host_mem_verdict" in text
    assert "ui_warn" in text.split("boss_host_mem_verdict", 1)[1][:600]


# ---- the helper -----------------------------------------------------------------------------

def _run(tmp_path: Path, env_text: str, mem_mb: int | None, **extra: str):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name, body in {"docker": FAKE_DOCKER, "sudo": "#!/bin/sh\nexit 1\n"}.items():
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    env_file = tmp_path / ".env"
    if not env_file.exists():
        env_file.write_text(env_text)
        env_file.chmod(0o600)
    env = {k: v for k, v in os.environ.items()
           if not k.endswith("_MEM_LIMIT") and k not in ("BOSS_DOCKER_CMD", "COMPOSE_PROFILES")}
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    if mem_mb is not None:
        env["FAKE_MEM_BYTES"] = str(mem_mb * MIB)
    env.update(extra)
    done = subprocess.run(["bash", str(HELPER), str(env_file)], text=True, capture_output=True,
                          env=env, timeout=60)
    return done, env_file


def _values(env_file: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in env_file.read_text().splitlines():
        key, _, value = line.partition("=")
        out[key] = value
    return out


def test_the_helper_appends_every_missing_cap_and_keeps_the_rest(tmp_path: Path) -> None:
    text = "BOSS_API_KEY=x\nBOSS_GRAFANA_PORT=3002\nBOSS_DB_MEM_LIMIT=3g"   # no final newline
    done, env_file = _run(tmp_path, text, 16384)
    assert done.returncode == 0, done.stderr
    got = _values(env_file)
    assert env_file.read_text().startswith(text + "\n")          # appended, never rewritten
    assert got["BOSS_DB_MEM_LIMIT"] == "3g"
    want = host_sizing.plan(16384, kept={"BOSS_DB_MEM_LIMIT": "3g"})
    for container, key in host_sizing.KEYS.items():
        if container not in ("db", "worker"):
            assert got[key] == f"{want.limits_mb[container]}m", key
    assert "BOSS_WORKER_MEM_LIMIT" not in got                    # worker_mem_limit.sh's line
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    assert done.stdout == "" and "Memory:" in done.stderr
    before = env_file.read_text()
    again, _ = _run(tmp_path, "", 16384)
    assert again.returncode == 0 and env_file.read_text() == before   # idempotent


def test_an_exported_cap_is_the_operators(tmp_path: Path) -> None:
    done, env_file = _run(tmp_path, "BOSS_API_KEY=x\n", 16384, BOSS_WEB_MEM_LIMIT="1g")
    assert done.returncode == 0, done.stderr
    assert _values(env_file)["BOSS_WEB_MEM_LIMIT"] == "1g"


def test_an_unreadable_docker_writes_nothing(tmp_path: Path) -> None:
    done, env_file = _run(tmp_path, "BOSS_API_KEY=x\n", None)
    assert done.returncode == 0
    assert env_file.read_text() == "BOSS_API_KEY=x\n"
    assert "could not be read" in done.stderr


def test_a_small_host_is_said_so_and_still_gets_caps(tmp_path: Path) -> None:
    done, env_file = _run(tmp_path, "BOSS_API_KEY=x\n", 7836)
    assert done.returncode == 0, done.stderr
    assert "too little to build with agents" in done.stderr
    assert _values(env_file)["BOSS_API_MEM_LIMIT"].endswith("m")


# ---- the System Doctor ----------------------------------------------------------------------

def _cap(total_mb: float, scope: str = "docker_vm") -> admission.Capacity:
    return admission.Capacity(total_mb=total_mb, available_mb=total_mb * 0.5, scope=scope)


def test_the_doctor_says_a_small_host_runs_apps_but_not_builds() -> None:
    found = system_doctor.host_size_finding(_cap(7836))
    assert found and found["kind"] == "host_too_small_for_builds"
    assert found["severity"] == "warn"                           # a notice, never a stop
    assert "run packs and apps" in found["detail"] and "16 GB recommended" in found["detail"]
    keys = {o["key"] for o in found["options"]}
    assert keys <= system_doctor.OFFERED_OPTIONS and not keys & system_doctor.DESTRUCTIVE
    assert system_doctor.host_size_finding(_cap(6000))["kind"] == "host_too_small"
    assert system_doctor.host_size_finding(_cap(16384)) is None
    # A capped API sees only its own cap: the host's memory decides, not the container's.
    assert system_doctor.host_size_finding(_cap(2048, scope="container"),
                                           host_total_mb=16384) is None
    assert system_doctor.host_size_finding(_cap(2048, scope="container")) is None


def test_diagnose_raises_the_small_host_finding() -> None:
    sig = system_doctor.Signals(cap=_cap(7836))
    assert "host_too_small_for_builds" in {f["kind"] for f in system_doctor.diagnose(sig)}
    sig = system_doctor.Signals(cap=_cap(32768))
    assert "host_too_small_for_builds" not in {f["kind"] for f in system_doctor.diagnose(sig)}


def test_the_readme_states_the_minimums_the_plan_implies() -> None:
    readme = (ROOT / "README.md").read_text()
    assert "Run packs" in readme and "Build with agents" in readme
    assert not host_sizing.plan(7 * 1024).fits_builds and host_sizing.plan(10 * 1024).fits_builds
    assert host_sizing.plan(8 * 1024).fits_run
