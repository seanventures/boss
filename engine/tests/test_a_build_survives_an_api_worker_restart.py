"""A build survives the API worker that started it being killed (G18, build_host).

2026-12-27: uvicorn's supervisor SIGKILLed the API's worker processes five times in thirty
minutes, and every governed build hosted by a killed worker died with it ("Server disconnected
without sending a response"). With BOSS_BUILD_HOST=detached the request starts a build host in
a session of its own and only waits for it, so:

  * killing the API worker (SIGKILL, as uvicorn does) does not end the build;
  * the redelivered job's request joins the live build host and returns ITS answer, without
    starting the build a second time;
  * a build host that crashes is answered as a crash, never as a hang.

The build host here is a scripted stand-in for `python -m apps.api.build_host` running the same
`build_host.child_main`; the API worker is a real process running `build_host.run_detached`.
"""
from __future__ import annotations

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

from boss_engine.services import build_host  # noqa: E402

FAKE_BUILD = """
import os, sys, time
sys.path.insert(0, {engine!r})
from boss_engine.services import build_host

job = build_host.read_job()   # the job arrives on stdin; argv says nothing
with open(os.path.join(os.environ["BOSS_BUILD_HOST_DIR"], "starts"), "a") as fh:
    fh.write("started\\n")

def execute(job_id, token):
    if os.environ.get("FAKE_BUILD_CRASH"):
        raise RuntimeError("the pipeline crashed at design")
    time.sleep(float(os.environ.get("FAKE_BUILD_SECONDS", "3")))
    return {{"status": "completed", "done": True, "job_id": job_id, "had_token": bool(token)}}

raise SystemExit(build_host.child_main(job, execute))
"""

API_WORKER = """
import json, sys
sys.path.insert(0, {engine!r})
from boss_engine.services import build_host
print(json.dumps(build_host.run_detached(sys.argv[1], job_id="job_first", fencing_token="lease-1",
                                         argv=json.loads(sys.argv[2]), poll_seconds=0.1)))
"""


@pytest.fixture
def hosts(tmp_path, monkeypatch):
    monkeypatch.setenv("BOSS_BUILD_HOST_DIR", str(tmp_path))
    monkeypatch.setenv("BOSS_BUILD_HOST", "detached")
    script = tmp_path / "fake_build.py"
    script.write_text(FAKE_BUILD.format(engine=str(ENGINE)))
    worker = tmp_path / "api_worker.py"
    worker.write_text(API_WORKER.format(engine=str(ENGINE)))
    return tmp_path, script, worker


def _wait_for(predicate, timeout=15.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        value = predicate()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError("timed out waiting")


def test_a_build_continues_through_an_api_worker_restart(hosts):
    tmp, script, worker = hosts
    run_id = "crun_restart01"
    argv = [sys.executable, str(script)]
    api = subprocess.Popen([sys.executable, str(worker), run_id, json.dumps(argv)],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    host_pid = _wait_for(lambda: build_host.host_alive(run_id))
    assert host_pid != api.pid

    # uvicorn's supervisor kills a silent worker with SIGKILL: the request dies mid-build.
    os.kill(api.pid, signal.SIGKILL)
    api.wait(timeout=10)
    assert api.returncode == -signal.SIGKILL
    time.sleep(0.3)
    assert build_host.host_alive(run_id) == host_pid, "the build died with the API worker"

    # The redelivered job (a new lease, any API worker) joins the live build host.
    answer = build_host.run_detached(run_id, job_id="job_first", fencing_token="lease-2",
                                     argv=argv, poll_seconds=0.1)
    assert answer == {"status": "completed", "done": True, "job_id": "job_first",
                      "had_token": True}
    assert (tmp / "starts").read_text().count("started") == 1, "the build was started twice"
    # The host exits right after its answer (a joined request does not wait for the exit).
    _wait_for(lambda: build_host.host_alive(run_id) is None)


def test_a_request_that_is_not_killed_returns_the_build_hosts_answer(hosts, monkeypatch):
    _tmp, script, _worker = hosts
    monkeypatch.setenv("FAKE_BUILD_SECONDS", "0.2")
    answer = build_host.run_detached("crun_plain01", job_id="job_p", fencing_token="t",
                                     argv=[sys.executable, str(script)],
                                     poll_seconds=0.05)
    assert answer["status"] == "completed" and answer["job_id"] == "job_p"


def test_a_crashed_build_host_is_answered_as_a_crash(hosts, monkeypatch):
    _tmp, script, _worker = hosts
    monkeypatch.setenv("FAKE_BUILD_CRASH", "1")
    with pytest.raises(build_host.BuildHostCrashed, match="crashed at design"):
        build_host.run_detached("crun_crash01", argv=[sys.executable, str(script)],
                                poll_seconds=0.05)


def test_the_setting_and_the_step_endpoint_route_builds_through_the_build_host(monkeypatch):
    monkeypatch.delenv("BOSS_BUILD_HOST", raising=False)
    assert not build_host.detached()
    monkeypatch.setenv("BOSS_BUILD_HOST", "detached")
    assert build_host.detached()
    main = (ROOT / "apps/api/app/main.py").read_text()
    endpoint = main[main.index("def run_code_task_step_endpoint"):]
    endpoint = endpoint[:endpoint.index("\n@app.")]
    assert "build_host.detached()" in endpoint and 'hosted_jobs.run(\n                "code.task"' in endpoint
    # Every long job kind goes through the same door (Phase 0b-A).
    for source, kind in ((main, '"investigation.run"'), (main, '"discovery.run"'),
                         ((ROOT / "apps/api/app/routers/self_fix.py").read_text(),
                          '"self_fix.build"')):
        assert "hosted_jobs.run(\n" in source and kind in source
    door = (ROOT / "apps/api/app/hosted_jobs.py").read_text()
    assert "build_host.run_hosted(" in door and "build_host.rejoin(" in door
    entry = (ROOT / "apps/api/build_host.py").read_text()
    assert "run_code_task(" in entry and "api_processes.start(engine)" in entry
    for runs in ("execute_discovery_job(", "self_fix_build.execute_job(", "run_investigation("):
        assert runs in entry
    assert "build_host.child_main(" in entry
    # The command line is fixed: the job and its lease travel on stdin, never argv.
    assert build_host.HOST_ARGV == (sys.executable, "-m", "apps.api.build_host")
