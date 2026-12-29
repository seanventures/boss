"""THE RESTART DRILLS (Phase 0b-A): builds run in the build-runner service, apart from the api.

With BOSS_BUILD_HOST=runner the API only writes a request into the directory it shares with the
build runner and waits for the answer; the runner starts and keeps the build host. So:

  * restarting the api container mid-build (every API process killed at once) does not end the
    build: it continues, completes once, and the worker's re-ask under the same lease joins it
    and gets its answer, spending no attempt;
  * a redelivery under a NEWER lease joins too, gets its attempt back once, and the request on
    disk takes the live lease;
  * killing the runner mid-build (the container goes away with its build hosts) loses nothing:
    the next runner starts the request again and the build resumes from its checkpoint, never
    repeating a step it had finished;
  * a machine that sleeps (the runner and its build frozen past every heartbeat, so the lease
    and the liveness both look expired) loses no work: the waiting request does not give up, a
    redelivery joins instead of starting a second build, and the build finishes when it wakes.

Scripted engines throughout: the build host is a stand-in running the real build_host.child_main
with checkpointed steps, the runner is the real build_runner.Runner, and the "api" is a real
process running build_host.run_hosted. No model, no database, no Docker: seconds, and free.
"""
from __future__ import annotations

import base64
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

ENGINE = Path(__file__).resolve().parents[1]
ROOT = ENGINE.parent
sys.path.insert(0, str(ENGINE))

from boss_engine.services import build_host, build_runner  # noqa: E402

FAKE_BUILD = """
import json, os, sys, time
sys.path.insert(0, {engine!r})
from boss_engine.services import build_host

job = build_host.read_job()   # the job arrives on stdin; argv says nothing
base = os.environ["BOSS_BUILD_HOST_DIR"]
with open(os.path.join(base, "starts"), "a") as fh:
    fh.write("started\\n")

def execute(lease):
    if os.environ.get("FAKE_BUILD_EXIT"):
        os._exit(3)
    steps = int(os.environ.get("FAKE_STEPS", "6"))
    path = os.path.join(base, "steps")
    done = set()
    if os.path.exists(path):
        done = {{int(line.split()[0]) for line in open(path) if line.strip()}}
    for step in range(1, steps + 1):
        if step in done:
            continue          # THE CHECKPOINT: a finished step is never repeated
        time.sleep(float(os.environ.get("FAKE_STEP_SECONDS", "0.4")))
        with open(path, "a") as fh:
            fh.write(f"{{step}} {{lease.get('fencing_token')}}\\n")
    return {{"status": "completed", "done": True, "job_id": lease.get("job_id")}}

raise SystemExit(build_host.child_main(job, execute, pass_lease=True))
"""

RUNNER = """
import signal, sys
sys.path.insert(0, {engine!r})
from boss_engine.services import build_runner
fake = {fake!r}
runner = build_runner.Runner(argv=[sys.executable, fake], tick=0.1)
signal.signal(signal.SIGTERM, lambda *_: runner.stop.set())
runner.serve()
"""

API = """
import json, sys
sys.path.insert(0, {engine!r})
from boss_engine.services import build_host
refunds = []
lease = json.loads(sys.argv[2])
answer = build_host.run_hosted("code.task", sys.argv[1], lease, poll_seconds=0.05,
                               on_rejoin=refunds.append)
print(json.dumps({{"answer": answer, "refunds": refunds}}))
"""


TEST_MASTER_KEY = base64.b64encode(b"k" * 32).decode()


@pytest.fixture
def request_key(monkeypatch):
    """The vault master key the API and the runner both hold (the request key derives from it)."""
    from boss_engine.identity import vault

    monkeypatch.delenv("BOSS_MASTER_KEY_FILE", raising=False)
    monkeypatch.setenv("BOSS_MASTER_KEY", TEST_MASTER_KEY)
    vault.reset_master_key_cache()
    yield
    vault.reset_master_key_cache()


@pytest.fixture
def drill(tmp_path, monkeypatch, request_key):
    monkeypatch.setenv("BOSS_BUILD_HOST_DIR", str(tmp_path))
    monkeypatch.setenv("BOSS_BUILD_HOST", "runner")
    monkeypatch.setenv("BOSS_BUILD_RUNNER_STALE_SECONDS", "1")
    monkeypatch.setenv("BOSS_BUILD_RUNNER_WAIT_SECONDS", "600")
    fake = tmp_path / "fake_build.py"
    fake.write_text(FAKE_BUILD.format(engine=str(ENGINE)))
    runner_py = tmp_path / "runner.py"
    runner_py.write_text(RUNNER.format(engine=str(ENGINE), fake=str(fake)))
    api_py = tmp_path / "api.py"
    api_py.write_text(API.format(engine=str(ENGINE)))
    procs: list[subprocess.Popen] = []

    class Drill:
        base = tmp_path

        def runner(self) -> subprocess.Popen:
            proc = subprocess.Popen([sys.executable, str(runner_py)], start_new_session=True,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            procs.append(proc)
            _wait_for(build_host.runner_alive)
            return proc

        def api(self, run_id: str, lease: dict) -> subprocess.Popen:
            # Its own session: killing it is the whole api container going away.
            proc = subprocess.Popen([sys.executable, str(api_py), run_id, json.dumps(lease)],
                                    start_new_session=True, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, text=True)
            procs.append(proc)
            return proc

        def host_pid(self, name: str) -> int:
            return int(json.loads(build_host.paths(name)["pid"].read_text())["pid"])

        def starts(self) -> int:
            path = tmp_path / "starts"
            return path.read_text().count("started") if path.exists() else 0

        def steps(self) -> list[int]:
            path = tmp_path / "steps"
            return [int(line.split()[0]) for line in path.read_text().splitlines()] \
                if path.exists() else []

    yield Drill()
    for proc in procs:
        if proc.poll() is None:
            with _quiet():
                os.killpg(proc.pid, signal.SIGCONT)
            with _quiet():
                os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=10)
    for pid_file in tmp_path.glob("*.pid"):
        with _quiet():
            os.killpg(int(json.loads(pid_file.read_text())["pid"]), signal.SIGKILL)


class _quiet:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return exc[0] is not None and issubclass(exc[0], (ProcessLookupError, PermissionError,
                                                          OSError))


def _wait_for(predicate, timeout=20.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        value = predicate()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError("timed out waiting")


LEASE_1 = {"job_id": "job_1", "fencing_token": "lease-1"}
LEASE_2 = {"job_id": "job_1", "fencing_token": "lease-2"}


def test_drill_restart_the_api_container_mid_build(drill):
    run_id = "crun_drill_api"
    drill.runner()
    api = drill.api(run_id, LEASE_1)
    _wait_for(lambda: build_host.remote_alive(run_id))
    host = drill.host_pid(run_id)
    _wait_for(lambda: drill.steps())

    # The api container restarts: every API process in it is gone at once.
    os.killpg(api.pid, signal.SIGKILL)
    api.wait(timeout=10)
    time.sleep(0.3)
    os.kill(host, 0)                     # the build is still running, in the runner
    assert build_host.remote_alive(run_id)

    # The worker re-asks under the SAME lease (X-Boss-Rejoin): it joins, spends nothing.
    refunds: list = []
    answer = build_host.rejoin("code.task", run_id, LEASE_1, poll_seconds=0.05,
                               on_rejoin=refunds.append)
    assert answer == {"status": "completed", "done": True, "job_id": "job_1"}
    assert refunds == [], "a re-ask under the same lease must not touch the attempt count"
    assert drill.starts() == 1, "the build was started twice"
    assert drill.steps() == [1, 2, 3, 4, 5, 6]
    # The runner cleaned up: no request left behind, no host alive.
    _wait_for(lambda: not build_host.paths(run_id)["request"].exists())


def test_drill_a_redelivery_under_a_new_lease_joins_and_gets_its_attempt_back(drill):
    run_id = "crun_drill_redeliver"
    drill.runner()
    first = drill.api(run_id, LEASE_1)
    _wait_for(lambda: build_host.remote_alive(run_id))
    os.killpg(first.pid, signal.SIGKILL)
    first.wait(timeout=10)

    second = drill.api(run_id, LEASE_2)
    out, err = second.communicate(timeout=60)
    assert second.returncode == 0, err
    said = json.loads(out)
    assert said["answer"]["status"] == "completed"
    assert said["refunds"] == [LEASE_2], "the redelivery's attempt is given back, once"
    assert drill.starts() == 1


def test_drill_kill_the_runner_mid_build_and_it_resumes_from_the_checkpoint(drill, monkeypatch):
    run_id = "crun_drill_runner"
    runner = drill.runner()
    api = drill.api(run_id, LEASE_1)
    _wait_for(lambda: len(drill.steps()) >= 2)
    host = drill.host_pid(run_id)

    # The build-runner container goes away: the runner and every build host in it.
    os.killpg(runner.pid, signal.SIGKILL)
    os.killpg(host, signal.SIGKILL)
    runner.wait(timeout=10)
    done_before = drill.steps()
    assert build_host.paths(run_id)["request"].exists(), "the request must outlive the runner"

    # It restarts: the new runner starts the unfinished request again, the build resumes.
    drill.runner()
    out, err = api.communicate(timeout=60)
    assert api.returncode == 0, err
    assert json.loads(out)["answer"]["status"] == "completed"
    assert drill.starts() == 2
    steps = drill.steps()
    assert sorted(steps) == [1, 2, 3, 4, 5, 6]
    assert len(steps) == len(set(steps)), f"a checkpointed step ran twice: {steps}"
    assert steps[:len(done_before)] == done_before


def test_drill_sleep_and_lease_expiry_lose_no_work(drill):
    run_id = "crun_drill_sleep"
    runner = drill.runner()
    api = drill.api(run_id, LEASE_1)
    _wait_for(lambda: drill.steps())
    host = drill.host_pid(run_id)

    # The machine sleeps: the runner and the build freeze past every liveness window.
    os.killpg(runner.pid, signal.SIGSTOP)
    os.killpg(host, signal.SIGSTOP)
    time.sleep(2.5)
    assert not build_host.runner_alive() and not build_host.remote_alive(run_id)

    # Its lease ran out meanwhile, so the job is redelivered: that request must JOIN the frozen
    # build, never start a second one (the request on disk is the build's).
    redelivery = drill.api(run_id, LEASE_2)
    time.sleep(1.0)
    assert redelivery.poll() is None and api.poll() is None, "a waiting request gave up"

    # It wakes up.
    os.killpg(host, signal.SIGCONT)
    os.killpg(runner.pid, signal.SIGCONT)
    out1, err1 = api.communicate(timeout=60)
    out2, err2 = redelivery.communicate(timeout=60)
    assert api.returncode == 0 and redelivery.returncode == 0, (err1, err2)
    assert json.loads(out1)["answer"] == json.loads(out2)["answer"]
    assert json.loads(out2)["refunds"] == [LEASE_2]
    assert drill.starts() == 1
    assert drill.steps() == [1, 2, 3, 4, 5, 6]


def test_a_build_host_that_dies_without_answering_is_answered_as_a_crash(drill, monkeypatch):
    monkeypatch.setenv("FAKE_BUILD_EXIT", "1")
    drill.runner()
    with pytest.raises(build_host.BuildHostCrashed, match=r"exited \(3\) without an answer"):
        build_host.run_hosted("code.task", "crun_drill_oom", LEASE_1, poll_seconds=0.05)


def test_without_a_running_runner_the_build_runs_in_the_api_container(drill, monkeypatch):
    monkeypatch.setenv("FAKE_STEPS", "1")
    monkeypatch.setenv("FAKE_STEP_SECONDS", "0.05")
    fake = drill.base / "fake_build.py"
    answer = build_host.run_hosted("code.task", "crun_drill_fallback", LEASE_1,
                                   poll_seconds=0.05,
                                   argv=[sys.executable, str(fake)])
    assert answer["status"] == "completed"
    record = json.loads(build_host.paths("crun_drill_fallback")["pid"].read_text())
    assert record.get("boot") is None          # started here, not by a runner


def test_a_draining_runner_starts_nothing_new_and_the_next_one_does(drill, monkeypatch):
    monkeypatch.setenv("FAKE_STEPS", "1")
    monkeypatch.setenv("FAKE_STEP_SECONDS", "0.05")
    runner = drill.runner()
    build_runner.drain()
    _wait_for(lambda: build_host.runner_state().get("draining"))
    api = drill.api("crun_drill_drain", LEASE_1)
    time.sleep(1.0)
    assert drill.starts() == 0 and api.poll() is None
    assert build_runner.state()["waiting"] == ["crun_drill_drain"]
    # The upgrade swaps the runner: the new one takes the waiting request.
    runner.terminate()
    runner.wait(timeout=10)
    build_runner.undrain()
    drill.runner()
    out, err = api.communicate(timeout=60)
    assert api.returncode == 0, err
    assert drill.starts() == 1


def test_every_long_job_kind_has_a_build_host_name():
    for kind in ("code.task", "discovery.run", "self_fix.build", "investigation.run"):
        name = build_host.name_for(kind, "id_1")
        assert build_host.parse_name(name) == (kind, "id_1")
    assert build_host.name_for("code.task", "crun_1") == "crun_1"      # #639's files
    with pytest.raises(ValueError):
        build_host.name_for("meeting.step", "x")
