"""THE WATCHER AS A USER SERVICE (BOSSAPP-571 spec §6.5): `boss self-fix watch --install-service`
writes a launchd agent (macOS) or a systemd --user unit (Linux) that runs this install's watcher
at login and keeps it running, and starts it; `--remove-service` undoes it. Nothing secret is in
the unit (the key stays in its 0600 file), and a host that was never enrolled is refused before
anything is written."""
from __future__ import annotations

import os
import plistlib
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "install" / "self_fix_installer.py"


def _run(tmp_path: Path, platform: str, *args: str, key: bool = True, install_name: str = "install"):
    install = tmp_path / install_name
    (install / ".boss").mkdir(parents=True, exist_ok=True)
    if key:
        (install / ".boss" / "self-installer.key").write_text("boss_sak_test_key\n")
    ctl_log = tmp_path / "ctl.log"
    ctl = tmp_path / "ctl.sh"
    ctl.write_text(f'#!/bin/sh\necho "$@" >> {ctl_log}\nexit 0\n')
    ctl.chmod(0o755)
    env = {k: v for k, v in os.environ.items() if k != "BOSS_SELF_INSTALLER_KEY"}
    env.update({"BOSS_SELF_FIX_PLATFORM": platform,
                "BOSS_SELF_FIX_SERVICE_DIR": str(tmp_path / "units"),
                "BOSS_SELF_FIX_SERVICE_CTL": str(ctl)})
    done = subprocess.run([sys.executable, str(SCRIPT), "--dir", str(install), "--api",
                           "http://127.0.0.1:8000", "watch", *args], capture_output=True,
                          text=True, env=env, timeout=60)
    calls = ctl_log.read_text().splitlines() if ctl_log.exists() else []
    return done, calls, install


def test_macos_gets_a_launch_agent_that_runs_the_watcher(tmp_path):
    done, calls, install = _run(tmp_path, "darwin", "--install-service")
    assert done.returncode == 0, done.stdout + done.stderr
    unit, = (tmp_path / "units").glob("org.boss.self-fix-watch-*.plist")
    plist = plistlib.loads(unit.read_bytes())
    assert plist["Label"] == unit.stem and plist["KeepAlive"] is True
    assert plist["ProgramArguments"][-1] == "watch" and str(install) in plist["ProgramArguments"]
    assert "boss_sak" not in unit.read_text(), "the key is never in the unit"
    assert any(c.startswith("launchctl bootstrap gui/") for c in calls), calls
    done, calls, _ = _run(tmp_path, "darwin", "--remove-service")
    assert done.returncode == 0 and not unit.exists()
    assert any(c.startswith("launchctl bootout gui/") for c in calls)


def test_linux_gets_a_systemd_user_unit(tmp_path):
    done, calls, install = _run(tmp_path, "linux", "--install-service")
    assert done.returncode == 0, done.stdout + done.stderr
    path, = (tmp_path / "units").glob("boss-self-fix-watch-*.service")
    unit = path.read_text()
    assert "Restart=always" in unit and "WantedBy=default.target" in unit
    assert f"--dir {install}" in unit and unit.rstrip().endswith("WantedBy=default.target")
    assert f"systemctl --user enable --now {path.name}" in calls
    done, calls, _ = _run(tmp_path, "linux", "--service-status")
    assert done.returncode == 0 and "running" in done.stdout


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_a_host_that_was_never_enrolled_is_refused_first(tmp_path, platform):
    done, calls, _ = _run(tmp_path, platform, "--install-service", key=False)
    assert done.returncode == 1 and "enroll" in done.stdout
    assert not (tmp_path / "units").exists() and calls == []


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_setting_up_a_running_watcher_twice_does_not_restart_it(tmp_path, platform):
    first, calls, _ = _run(tmp_path, platform, "--install-service")
    assert first.returncode == 0
    again, more, _ = _run(tmp_path, platform, "--install-service")
    assert again.returncode == 0
    assert len(more) == len(calls) + 1
    assert "is-active" in more[-1] or "launchctl print" in more[-1]


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_a_second_install_has_its_own_watcher_and_cannot_remove_the_first(tmp_path, platform):
    first, _, _ = _run(tmp_path, platform, "--install-service")
    assert first.returncode == 0
    original, = (tmp_path / "units").iterdir()
    # Simulate a service installed by a release that used the global name.
    legacy = original.with_name("org.boss.self-fix-watch.plist" if platform == "darwin"
                                else "boss-self-fix-watch.service")
    original.rename(legacy)
    second, _, _ = _run(tmp_path, platform, "--install-service", install_name="second")
    assert second.returncode == 0
    assert len(list(legacy.parent.iterdir())) == 2
    done, _, _ = _run(tmp_path, platform, "--remove-service", install_name="second")
    assert done.returncode == 0 and list(legacy.parent.iterdir()) == [legacy]
