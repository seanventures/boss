"""The build-runner service is the default home of every long build, and keeps the fence (0b-A).

* compose: `build-runner` runs the api image with the same sandbox entrypoint (root + NET_ADMIN
  only to fence the sandbox uids), the api's environment and volumes, the shared build-hosts
  volume, no published port and no database owner credential; the api defaults to runner mode;
  it is in its own profile so a plain `up -d` of an upgrade never recreates it mid-build, and
  every lifecycle path starts or swaps it through scripts/install/build_runner.sh;
* admission: every long kind that runs in the runner waits for room like a build;
* a build host hands its auto-preview back to the control plane.
"""
from __future__ import annotations

import sys
from pathlib import Path

import yaml

ENGINE = Path(__file__).resolve().parents[1]
ROOT = ENGINE.parent
sys.path.insert(0, str(ENGINE))

COMPOSE = ROOT / "scripts/install/community-compose.yml"


def _services() -> dict:
    return yaml.safe_load(COMPOSE.read_text())["services"]


def test_the_build_runner_keeps_the_api_image_and_the_sandbox_fence():
    services = _services()
    api, runner = services["api"], services["build-runner"]
    assert runner["image"] == api["image"]
    assert runner["command"] == ["python", "-m", "apps.api.build_runner"]
    assert "entrypoint" not in runner        # the image's boss-entrypoint: the fence
    assert runner["user"] == "0:0" and runner["cap_add"] == ["NET_ADMIN"]
    assert runner["init"] is True
    assert "ports" not in runner
    assert runner["profiles"] == ["build-runner"]
    assert runner["volumes"] == api["volumes"]
    assert "boss_community_build_hosts:/var/lib/boss/build-hosts" in api["volumes"]
    env = runner["environment"]
    assert env["BOSS_DB_OWNER_URL"] == ""
    assert env["BOSS_BUILD_HOST"] == "runner"
    assert env["DATABASE_URL"] == api["environment"]["DATABASE_URL"]
    assert api["environment"]["BOSS_BUILD_HOST"] == "${BOSS_BUILD_HOST:-runner}"
    assert api["environment"]["BOSS_BUILD_HOST_DIR"] == env["BOSS_BUILD_HOST_DIR"]
    assert "boss_community_build_hosts" in yaml.safe_load(COMPOSE.read_text())["volumes"]


def test_every_lifecycle_path_starts_or_swaps_the_build_runner():
    assert "scripts/install/build_runner.sh swap" in (ROOT / "install.sh").read_text()
    assert "boss_build_runner_swap compose" in (ROOT / "scripts/install/boss.sh").read_text()
    assert "build_runner.sh swap" in (ROOT / "scripts/install/remote.sh").read_text()
    overlay = (ROOT / "scripts/install/compose_files.sh").read_text()
    assert "build-runner: *boss-engine-sandbox" in overlay
    swap = (ROOT / "scripts/install/build_runner.sh").read_text()
    assert "status --idle" in swap and "drain" in swap and "--force-recreate build-runner" in swap
    assert "/var/lib/boss/build-hosts" in (ROOT / "Dockerfile.community").read_text()


def test_every_long_kind_is_admitted_like_a_build():
    from boss_engine.services import admission, build_host
    from boss_engine.services.workload_profiles import HEAVY_JOB_KINDS

    for kind in build_host.KINDS:
        assert kind in HEAVY_JOB_KINDS, kind
    assert "self_fix.build" in admission.ENGINE_SESSION_KINDS


def test_a_build_host_hands_its_preview_back_to_the_control_plane(monkeypatch):
    from boss_engine.services import build_host

    monkeypatch.setenv(build_host.ENV_CHILD, "1")
    assert build_host.in_child()
    source = (ENGINE / "boss_engine/services/governed_code_task_service.py").read_text()
    assert "auto_preview_handoff" in source and "def start_handed_off_preview" in source
    assert "start_handed_off_preview(" in (ROOT / "apps/api/app/hosted_jobs.py").read_text()
