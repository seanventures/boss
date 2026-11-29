"""BOSSAPP-1506: e2e-gate background child signal/OOM reporting, PYTHONUNBUFFERED=1, and DATABASE_URL propagation."""
from __future__ import annotations

import importlib.util
import os
import signal
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("e2e_gate_plumbing", ROOT / "tests" / "e2e" / "gate" / "plumbing.py")
plumbing = importlib.util.module_from_spec(_spec)
sys.modules["e2e_gate_plumbing"] = plumbing
_spec.loader.exec_module(plumbing)  # type: ignore[union-attr]


def test_format_child_exit_reports_signal_and_oom_kill() -> None:
    assert plumbing.format_child_exit(0) == ""
    assert plumbing.format_child_exit(1) == "exit 1"
    # POSIX negative signal return codes from subprocess.Popen.wait()
    assert plumbing.format_child_exit(-9) == "killed by signal 9, oom_kill"
    assert plumbing.format_child_exit(-15) == "killed by signal 15"
    # Shell / container 128 + N exit codes (137 = 128 + SIGKILL)
    assert plumbing.format_child_exit(137) == "killed by signal 9, oom_kill"
    assert plumbing.format_child_exit(143) == "killed by signal 15"
    # Explicit timeout kill distinguishes timeout from kernel OOM kill
    assert plumbing.format_child_exit(-9, timed_out=True) == "timed out (killed by signal 9)"
    # Explicit oom_killed flag tags non-9 signals too
    assert plumbing.format_child_exit(-15, oom_killed=True) == "killed by signal 15, oom_kill"
    assert plumbing.format_child_exit(1, oom_killed=True) == "exit 1, oom_kill"


def test_background_env_sets_pythonunbuffered_and_propagates_database_url() -> None:
    db_url = "postgresql+psycopg://postgres:secret@pg:5432/boss_test_e2egate_full"
    env = plumbing.background_env(
        {"PATH": "/usr/bin"},
        database_url=db_url,
        extra={"BOSS_TEST_DATABASE_URL": db_url},
    )
    assert env["PYTHONUNBUFFERED"] == "1"
    assert env["DATABASE_URL"] == db_url
    assert env["BOSS_TEST_DATABASE_URL"] == db_url


def test_background_process_records_sigkill_as_oom_kill_and_unbuffered(tmp_path: Path) -> None:
    log_path = tmp_path / "sigkill.log"
    # Child verifies PYTHONUNBUFFERED=1 & DATABASE_URL are present, then sends itself SIGKILL.
    code = (
        "import os, signal, sys\n"
        "assert os.environ.get('PYTHONUNBUFFERED') == '1'\n"
        "assert os.environ.get('DATABASE_URL') == 'postgresql+psycopg://u:p@h/boss_test_1506'\n"
        "print('child-ready')\n"
        "os.kill(os.getpid(), signal.SIGKILL)\n"
    )
    env = plumbing.background_env(
        dict(os.environ),
        database_url="postgresql+psycopg://u:p@h/boss_test_1506",
    )
    bg = plumbing.Background([sys.executable, "-c", code], env, str(tmp_path), log_path)
    rc, out = bg.wait(30.0)
    assert rc == -signal.SIGKILL
    assert bg.timed_out is False
    assert bg.signal_detail == "killed by signal 9, oom_kill"
    # Because PYTHONUNBUFFERED=1 is active, output printed right before SIGKILL was flushed.
    assert "child-ready" in out


def test_e2e_gate_shell_script_sets_pythonunbuffered_and_reports_oom() -> None:
    script = (ROOT / "scripts" / "e2e-gate.sh").read_text(encoding="utf-8")
    assert "PYTHONUNBUFFERED=1" in script
    assert "OOMKilled" in script
    assert "killed by signal" in script
    assert "oom_kill" in script


def test_check_helpers_surface_signal_detail_on_empty_log(tmp_path: Path) -> None:
    log_path = tmp_path / "empty_oom.log"
    bg = plumbing.Background(
        [sys.executable, "-c", "import os, signal; os.kill(os.getpid(), signal.SIGKILL)"],
        dict(os.environ),
        str(tmp_path),
        log_path,
    )
    # Run check_local_first's inner assertion directly via check wrapper.
    plumbing.RESULTS.clear()
    try:
        plumbing.check_local_first(bg)
        assert len(plumbing.RESULTS) == 1
        assert plumbing.RESULTS[0]["status"] == "FAIL"
        assert "killed by signal 9, oom_kill" in plumbing.RESULTS[0]["detail"]
    finally:
        plumbing.RESULTS.clear()
