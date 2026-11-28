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


# One install, one watcher: a unit an earlier release wrote under the global name for THIS
# install is retired on install and removed on remove. The stand-in service manager below keeps
# a "running" set so the tests can say what is left running, not just which files remain.
_STATEFUL_CTL = """#!/bin/sh
run="{running}"; mkdir -p "$run"; echo "$@" >> "{log}"
case "$1 $2" in
  "launchctl bootstrap") touch "$run/$(basename "$4" .plist)" ;;
  "launchctl bootout") rm -f "$run/${{3##*/}}" ;;
  "launchctl print") [ -e "$run/${{3##*/}}" ] || exit 1 ;;
esac
case "$1 $2 $3" in
  "systemctl --user enable") touch "$run/$(basename "$5" .service)" ;;
  "systemctl --user disable") rm -f "$run/$(basename "$5" .service)" ;;
  "systemctl --user is-active") [ -e "$run/$(basename "$4" .service)" ] || exit 1 ;;
esac
exit 0
"""


def _stateful(tmp_path: Path, platform: str, *args: str):
    install = tmp_path / "install"
    (install / ".boss").mkdir(parents=True, exist_ok=True)
    (install / ".boss" / "self-installer.key").write_text("boss_sak_test_key\n")
    ctl = tmp_path / "ctl-stateful.sh"
    ctl.write_text(_STATEFUL_CTL.format(running=tmp_path / "running", log=tmp_path / "ctl.log"))
    ctl.chmod(0o755)
    env = {k: v for k, v in os.environ.items() if k != "BOSS_SELF_INSTALLER_KEY"}
    env.update({"BOSS_SELF_FIX_PLATFORM": platform,
                "BOSS_SELF_FIX_SERVICE_DIR": str(tmp_path / "units"),
                "BOSS_SELF_FIX_SERVICE_CTL": str(ctl)})
    done = subprocess.run([sys.executable, str(SCRIPT), "--dir", str(install), "--api",
                           "http://127.0.0.1:8000", "watch", *args], capture_output=True,
                          text=True, env=env, timeout=60)
    return done, install


def _legacy_path(tmp_path: Path, platform: str) -> Path:
    return tmp_path / "units" / ("org.boss.self-fix-watch.plist" if platform == "darwin"
                                 else "boss-self-fix-watch.service")


def _write_running_legacy(tmp_path: Path, platform: str, install: Path) -> Path:
    """What an earlier release left: the global-name unit for this install, started."""
    legacy = _legacy_path(tmp_path, platform)
    legacy.parent.mkdir(parents=True, exist_ok=True)
    if platform == "darwin":
        legacy.write_bytes(plistlib.dumps({
            "Label": "org.boss.self-fix-watch", "KeepAlive": True,
            "ProgramArguments": [sys.executable, str(SCRIPT), "--dir", str(install), "watch"]}))
    else:
        legacy.write_text(f"[Service]\nExecStart={sys.executable} {SCRIPT} --dir {install} watch\n"
                          "Restart=always\n")
    (tmp_path / "running").mkdir(exist_ok=True)
    (tmp_path / "running" / legacy.stem).touch()
    return legacy


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_remove_stops_both_the_legacy_and_the_hashed_watcher_of_this_install(tmp_path, platform):
    done, install = _stateful(tmp_path, platform, "--install-service")
    assert done.returncode == 0, done.stdout + done.stderr
    _write_running_legacy(tmp_path, platform, install)
    assert len(list((tmp_path / "running").iterdir())) == 2
    done, _ = _stateful(tmp_path, platform, "--remove-service")
    assert done.returncode == 0, done.stdout + done.stderr
    assert list((tmp_path / "running").iterdir()) == [], "nothing of this install keeps running"
    assert list((tmp_path / "units").iterdir()) == []
    assert (install / ".boss" / "self-installer.off").exists(), "the opt-out is recorded"


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_install_moves_a_legacy_watcher_of_this_install_to_its_own_name(tmp_path, platform):
    install = tmp_path / "install"
    legacy = _write_running_legacy(tmp_path, platform, install)
    done, _ = _stateful(tmp_path, platform, "--install-service")
    assert done.returncode == 0, done.stdout + done.stderr
    assert not legacy.exists()
    unit, = (tmp_path / "units").iterdir()
    assert unit.stem.startswith(legacy.stem + "-")
    assert [p.name for p in (tmp_path / "running").iterdir()] == [unit.stem], "exactly one watcher"
    status, _ = _stateful(tmp_path, platform, "--service-status")
    assert status.returncode == 0 and str(unit) in status.stdout


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_status_still_sees_a_legacy_watcher_of_this_install(tmp_path, platform):
    install = tmp_path / "install"
    legacy = _write_running_legacy(tmp_path, platform, install)
    status, _ = _stateful(tmp_path, platform, "--service-status")
    assert status.returncode == 0 and str(legacy) in status.stdout


@pytest.mark.parametrize("platform", ["darwin", "linux"])
@pytest.mark.parametrize("action", ["--install-service", "--service-status", "--remove-service"])
def test_an_unreadable_legacy_unit_is_left_alone_and_said_so(tmp_path, platform, action):
    legacy = _legacy_path(tmp_path, platform)
    legacy.parent.mkdir(parents=True)
    legacy.write_bytes(b"<plist><dict><key>broken" if platform == "darwin"
                       else b'ExecStart=/x "unbalanced --dir\n')
    done, _ = _stateful(tmp_path, platform, action)
    assert "Traceback" not in done.stderr, done.stderr
    assert "could not be read" in done.stdout
    assert legacy.exists(), "a unit that is not provably this install's is never removed"
    if action == "--install-service":
        assert done.returncode == 0
        assert len(list(legacy.parent.iterdir())) == 2
