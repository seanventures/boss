"""A stalled API worker is not killed, and a build survives the API process that ran it going away.

2026-12-27, laptop install, 2 API workers, 3 builds running: uvicorn's multi-worker supervisor
pings each worker every half second and SIGKILLs any worker that does not answer within 5 s. The
Docker VM had exhausted its swap; memory and IO stalls of several seconds froze every process in
it, the answering thread included. The supervisor killed the worker, and every build running in
that worker's request threads (code.task runs the whole governed pipeline inside the worker's
POST /v1/code-tasks/step) died with "Server disconnected without sending a response"
(crun_8ccd3707 at review_panel after an hour, crun_897c8acf at implement). The worker container
then failed the job as non-retryable, so the build was over.

Two rules, each enforced here:
  * a live worker is replaced only when it has EXITED, or has stayed silent for
    BOSS_API_WORKER_HUNG_SECONDS while the supervisor itself kept running (apps/api/serve.py
    patient_is_alive). Proven on real uvicorn processes stopped with SIGSTOP for longer than
    uvicorn's 5 s: the same processes are still serving afterwards;
  * the worker container treats "the API process went away" as a retryable attempt, never as the
    build failing (apps/worker/boss_worker/runner.py api_process_lost): the redelivered attempt
    takes over the dead executor's claim (run_liveness.run_once) and resumes.
"""
from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import textwrap
import time
from multiprocessing import Pipe
from pathlib import Path

import httpx
import pytest

from apps.api import serve

ROOT = Path(__file__).resolve().parents[3]


# ── the supervisor's liveness rule, unit ─────────────────────────────────────────────────────────

class _Proc:
    def __init__(self, alive=True):
        self.alive = alive

    def is_alive(self):
        return self.alive


class _Worker:
    """The shape of uvicorn's supervisors.multiprocess.Process that is_alive reads."""

    def __init__(self, alive=True):
        self.process = _Proc(alive)
        self.parent_conn, self.child_conn = Pipe()


def _clock(monkeypatch, start=1000.0):
    now = [start]
    monkeypatch.setattr(serve, "_clock", lambda: now[0])
    return now


def test_a_silent_live_worker_is_kept_far_past_uvicorns_five_seconds(monkeypatch):
    monkeypatch.delenv("BOSS_API_WORKER_HUNG_SECONDS", raising=False)
    now = _clock(monkeypatch)
    w = _Worker()
    assert serve.patient_is_alive(w) is True
    for _ in range(240):  # two minutes of checks every 0.5 s, never an answer
        now[0] += 0.5
        assert serve.patient_is_alive(w) is True
    # one ping outstanding at a time: the supervisor never fills the pipe or blocks on it
    sent = 0
    while w.child_conn.poll(0):
        w.child_conn.recv()
        sent += 1
    assert sent == 1


def test_an_exited_worker_is_replaced_at_once():
    w = _Worker(alive=False)
    assert serve.patient_is_alive(w) is False


def test_a_worker_silent_past_the_hung_limit_is_replaced(monkeypatch):
    monkeypatch.setenv("BOSS_API_WORKER_HUNG_SECONDS", "60")
    now = _clock(monkeypatch)
    w = _Worker()
    assert serve.patient_is_alive(w) is True
    while now[0] < 1000.0 + 60.0:
        now[0] += 0.5
        assert serve.patient_is_alive(w) is True
    now[0] += 0.5
    assert serve.patient_is_alive(w) is False


def test_an_answer_resets_the_clock(monkeypatch):
    monkeypatch.setenv("BOSS_API_WORKER_HUNG_SECONDS", "60")
    now = _clock(monkeypatch)
    w = _Worker()
    serve.patient_is_alive(w)
    for _ in range(100):
        now[0] += 0.5
        serve.patient_is_alive(w)
    w.child_conn.recv()
    w.child_conn.send(b"pong")
    for _ in range(100):  # another 50 s: 100 s since the first ping, 50 s since the answer
        now[0] += 0.5
        assert serve.patient_is_alive(w) is True


def test_a_frozen_supervisor_is_no_evidence_against_the_worker(monkeypatch):
    """The whole VM stalled (or a laptop slept): the supervisor's own gap is not the worker's."""
    monkeypatch.setenv("BOSS_API_WORKER_HUNG_SECONDS", "60")
    now = _clock(monkeypatch)
    w = _Worker()
    serve.patient_is_alive(w)
    now[0] += 3600.0
    assert serve.patient_is_alive(w) is True


def test_serve_installs_the_rule_before_uvicorn_starts(monkeypatch):
    from uvicorn.supervisors import multiprocess

    monkeypatch.setattr(multiprocess.Process, "is_alive", multiprocess.Process.is_alive)
    serve.install_patient_supervisor()
    assert multiprocess.Process.is_alive is serve.patient_is_alive
    source = Path(serve.__file__).read_text()
    main = source[source.index("def main("):]
    assert main.index("install_patient_supervisor()") < main.index("uvicorn.main.main(")


# ── real uvicorn workers through a host-style stall ─────────────────────────────────────────────

_APP = textwrap.dedent('''
    import os

    async def app(scope, receive, send):
        if scope["type"] != "http":
            return
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-type", b"text/plain")]})
        await send({"type": "http.response.body", "body": str(os.getpid()).encode()})
''')

_RUNNER = textwrap.dedent('''
    import sys

    if __name__ == "__main__":  # the spawned workers re-import this file
        sys.path.insert(0, sys.argv[1])
        sys.path.insert(0, sys.argv[2])
        if sys.argv[4] == "patient":
            from apps.api.serve import install_patient_supervisor
            install_patient_supervisor()
        import uvicorn
        uvicorn.run("stall_app:app", host="127.0.0.1", port=int(sys.argv[3]), workers=2,
                    log_level="info", app_dir=sys.argv[1])
''')


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _children(pid: int) -> set[int]:
    out = subprocess.run(["ps", "-A", "-ww", "-o", "pid=,ppid=,command="], capture_output=True,
                         text=True).stdout
    return {int(p) for p, pp, cmd in (line.split(None, 2) for line in out.splitlines()
                                      if len(line.split(None, 2)) == 3)
            if int(pp) == pid and "spawn_main" in cmd}


def _supervised(tmp_path, mode: str):
    (tmp_path / "stall_app.py").write_text(_APP)
    runner = tmp_path / "runner.py"
    runner.write_text(_RUNNER)
    port = _free_port()
    log = open(tmp_path / f"{mode}.log", "w")
    proc = subprocess.Popen([sys.executable, str(runner), str(tmp_path), str(ROOT), str(port), mode],
                            stdout=log, stderr=subprocess.STDOUT)
    end = time.monotonic() + 60
    while time.monotonic() < end:
        try:
            # no proxy from the environment: the request must reach these workers
            httpx.get(f"http://127.0.0.1:{port}/", timeout=1, trust_env=False)
            kids = _children(proc.pid)
            if len(kids) == 2:
                return proc, kids, tmp_path / f"{mode}.log"
        except (OSError, httpx.HTTPError):
            pass
        time.sleep(0.2)
    proc.kill()
    raise AssertionError("uvicorn did not start 2 workers: "
                         + (tmp_path / f"{mode}.log").read_text()[-2000:])


def _stall(pid: int, seconds: float) -> None:
    os.kill(pid, signal.SIGSTOP)
    try:
        time.sleep(seconds)
    finally:
        try:
            os.kill(pid, signal.SIGCONT)
        except ProcessLookupError:
            pass  # killed while stopped: uvicorn's own rule


def _stop(proc) -> None:
    proc.send_signal(signal.SIGINT)
    try:
        proc.wait(20)
    except subprocess.TimeoutExpired:
        proc.kill()


@pytest.mark.parametrize("mode", ["patient", "uvicorn"])
def test_a_worker_stalled_longer_than_five_seconds(tmp_path, mode):
    """`patient` (what serve.py runs): the stalled worker keeps running. `uvicorn` (its own rule,
    the reproduction of 2026-12-27): the same stall gets the worker killed."""
    proc, kids, log = _supervised(tmp_path, mode)
    try:
        victim = min(kids)
        _stall(victim, 8.0)
        time.sleep(3.0)
        after = _children(proc.pid)
        if mode == "patient":
            assert victim in after, log.read_text()
            assert "died" not in log.read_text()
        else:
            assert victim not in after, "uvicorn's own rule no longer kills a stalled worker"
            assert f"Child process [{victim}] died" in log.read_text()
    finally:
        _stop(proc)


# ── the worker container: the API process going away is not the build failing ───────────────────

class _Job:
    kind = "code.task"
    id = "job_1"
    lease_token = "tok"
    project_id = "p"
    payload = {"run_id": "crun_x"}
    attempt = 1


class _Client:
    def __init__(self, error):
        self.error = error

    def run_code_task(self, payload):
        raise self.error


@pytest.mark.parametrize("error", [
    httpx.RemoteProtocolError("Server disconnected without sending a response."),
    httpx.ReadError("connection reset"),
    httpx.ConnectError("connection refused"),
])
def test_a_dropped_api_process_makes_the_build_attempt_retryable(error):
    from apps.worker.boss_worker.runner import RetryableJobError, execute_job

    with pytest.raises(RetryableJobError) as raised:
        execute_job(_Job(), _Client(error))
    assert "resumes" in str(raised.value)


def test_a_build_that_fails_on_its_own_is_still_a_failure():
    from apps.worker.boss_worker.runner import RetryableJobError, execute_job

    with pytest.raises(RuntimeError) as raised:
        execute_job(_Job(), _Client(RuntimeError("tests failed")))
    assert not isinstance(raised.value, RetryableJobError)
