"""The API runs the worker processes BOSS_API_WORKERS says (perf/api-workers, audit 2027-01-01).

The laptop install set BOSS_API_WORKERS=auto and ran ONE uvicorn process: serve.py held `auto` to
the host's memory less 4 GB at 2 GB a worker, which on the 7.6 GB Docker VM is one. Reads are
CPU-bound under the GIL, so every concurrent console read queued behind the one before.
`auto` is now the #644 host profile's count (2 on 8 GB, 4 on 16 GB, 8 on 32 GB; the sizing
itself: test_api_workers_and_shared_limits.py). This is the end-to-end smoke: serve.main, the
real command line, the patient supervisor and uvicorn's process pool answer from N processes.
No database and no container: the served app is a stand-in that answers with its process id.
"""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]

LAUNCH = """
import sys
from apps.api import serve
serve.APP_TARGET = "apps.api.tests._pid_app:app"
serve.main(sys.argv[1:])
"""


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _pids(port: int, asks: int, deadline: float) -> set[str]:
    seen: set[str] = set()
    # Until every worker has answered or the asks run out (which process accepts a connection is
    # the kernel's choice, so a few hundred asks, never a fixed pattern).
    while time.monotonic() < deadline and asks > 0:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as r:
                seen.add(r.read().decode())
                asks -= 1
        except OSError:
            time.sleep(0.2)
    return seen


@pytest.mark.parametrize("setting, expected", [("2", 2), ("1", 1)])
def test_the_server_answers_from_the_workers_the_setting_asks_for(setting, expected):
    port = _free_port()
    env = {k: v for k, v in os.environ.items() if k not in ("WEB_CONCURRENCY", "DATABASE_URL")}
    env.update({"BOSS_API_WORKERS": setting, "PYTHONPATH": f"{ROOT}{os.pathsep}{ROOT / 'engine'}",
                "BOSS_API_DB_CONNECTIONS": "", "BOSS_PREVIEW_PORT": str(_free_port()),
                # the stand-in app serves; no background loops in this check
                "BOSS_API_SCHEDULER": "inline"})
    proc = subprocess.Popen([sys.executable, "-c", LAUNCH, "--host", "127.0.0.1",
                             "--port", str(port)], cwd=ROOT, env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        seen = _pids(port, asks=300, deadline=time.monotonic() + 60)
    finally:
        proc.terminate()
        try:
            out, _ = proc.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()
            out, _ = proc.communicate()
    assert f"BOSS_API_WORKERS set -> {expected} worker(s)" in out, out[-2000:]
    assert len(seen) == expected, (seen, out[-2000:])
    if expected > 1:
        assert str(proc.pid) not in seen, "the supervisor serves nothing itself"
