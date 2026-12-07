"""THE WINDOWS SELF-FIX WATCHER (follow-up to #464, review P2-1): its process id comes from a pid
file, and Windows reuses process ids. `--remove-service` (and a changed script on
`--install-service`) force-kills a process tree only while that pid is still the watcher: Git
Bash (bash.exe) whose command line names this unit. Runs with BOSS_SELF_FIX_PLATFORM=win32 and a
stand-in for tasklist / powershell / taskkill; no Windows is needed."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "install" / "self_fix_installer.py"

# tasklist answers for bash.exe only when FAKE_IMAGE is bash.exe; powershell's command-line probe
# answers only when FAKE_CMDLINE_MATCH is 1 and the probe names the unit.
CTL = """#!/bin/sh
echo "$@" >> "$CTL_LOG"
case "$1" in
  tasklist)
    if [ "$FAKE_IMAGE" = bash.exe ]; then echo '"bash.exe","4242","Console","1","5,120 K"'
    else echo 'INFO: No tasks are running which match the specified criteria.'; fi ;;
  powershell.exe)
    case "$5" in *"$FAKE_UNIT"*) [ "$FAKE_CMDLINE_MATCH" = 1 ] && echo boss-watcher ;; esac ;;
esac
exit 0
"""


def _run(tmp_path: Path, *args: str, image: str = "bash.exe", match: bool = True):
    install = tmp_path / "install"
    (install / ".boss").mkdir(parents=True, exist_ok=True)
    (install / ".boss" / "self-installer.key").write_text("boss_sak_test_key\n")
    ctl = tmp_path / "ctl.sh"
    ctl.write_text(CTL)
    ctl.chmod(0o755)
    units = tmp_path / "units"
    unit = next(iter(units.glob("*.vbs")), None) if units.exists() else None
    env = {k: v for k, v in os.environ.items() if k != "BOSS_SELF_INSTALLER_KEY"}
    env.update({"BOSS_SELF_FIX_PLATFORM": "win32", "BOSS_SELF_FIX_SERVICE_DIR": str(units),
                "BOSS_SELF_FIX_SERVICE_CTL": str(ctl), "CTL_LOG": str(tmp_path / "ctl.log"),
                "FAKE_IMAGE": image, "FAKE_CMDLINE_MATCH": "1" if match else "0",
                "FAKE_UNIT": unit.stem if unit else "none"})
    done = subprocess.run([sys.executable, str(SCRIPT), "--dir", str(install), "--api",
                           "http://127.0.0.1:8000", "watch", *args], capture_output=True,
                          text=True, env=env, timeout=60)
    log = tmp_path / "ctl.log"
    calls = log.read_text().splitlines() if log.exists() else []
    log.unlink(missing_ok=True)
    return done, calls


def _installed(tmp_path: Path) -> Path:
    done, calls = _run(tmp_path, "--install-service", image="none")
    assert done.returncode == 0, done.stdout + done.stderr
    unit, = (tmp_path / "units").glob("boss-self-fix-watch-*.vbs")
    assert any(c.startswith("wscript.exe") for c in calls), calls
    unit.with_suffix(".pid").write_text("4242\n")  # what the running watcher recorded
    return unit


def test_remove_kills_the_watcher_when_the_pid_is_still_it(tmp_path):
    unit = _installed(tmp_path)
    done, calls = _run(tmp_path, "--service-status")
    assert done.returncode == 0 and "running" in done.stdout
    done, calls = _run(tmp_path, "--remove-service")
    assert done.returncode == 0, done.stdout + done.stderr
    assert "taskkill /PID 4242 /T /F" in calls
    assert any("IMAGENAME eq bash.exe" in c for c in calls if c.startswith("tasklist"))
    probe = next(c for c in calls if c.startswith("powershell.exe"))
    assert unit.stem in probe and "bash.exe" in probe
    assert not unit.exists() and not unit.with_suffix(".pid").exists()


@pytest.mark.parametrize(("image", "match"), [
    ("none", True),       # the pid now belongs to another program
    ("bash.exe", False),  # another Git Bash window got the pid
])
def test_a_reused_pid_is_never_killed(tmp_path, image, match):
    unit = _installed(tmp_path)
    done, calls = _run(tmp_path, "--service-status", image=image, match=match)
    assert done.returncode == 1 and "not running" in done.stdout
    done, calls = _run(tmp_path, "--remove-service", image=image, match=match)
    assert done.returncode == 0, done.stdout + done.stderr
    assert not any(c.startswith("taskkill") for c in calls), calls
    assert not unit.exists() and not unit.with_suffix(".pid").exists()


def test_a_changed_script_replaces_only_a_verified_watcher(tmp_path):
    unit = _installed(tmp_path)
    unit.write_text("' an older script\r\n")
    done, calls = _run(tmp_path, "--install-service", image="none")
    assert done.returncode == 0, done.stdout + done.stderr
    assert not any(c.startswith("taskkill") for c in calls), calls
    assert any(c.startswith("wscript.exe") for c in calls)
    unit.write_text("' an older script\r\n")
    done, calls = _run(tmp_path, "--install-service")
    assert "taskkill /PID 4242 /T /F" in calls


def test_a_pid_file_with_non_ascii_digits_is_never_used(tmp_path):
    unit = _installed(tmp_path)
    unit.with_suffix(".pid").write_text("\u0664\u0662\n", encoding="utf-8")  # Arabic-Indic 42
    done, calls = _run(tmp_path, "--remove-service")
    assert done.returncode == 0, done.stdout + done.stderr
    assert not any(c.startswith(("tasklist", "taskkill")) for c in calls), calls
