"""The API's worker processes serve requests; the install-wide loops run in its scheduler process
(perf/loops-off-api; engine/boss_engine/services/background_loops.py).

Console performance audit, 2027-01-01: the API's background loops (pollers, sweepers, keepalives,
retention, the workflow advancer...) took ~46% of a core INSIDE the one process that served every
console read, and reads there are CPU-bound, so each queued behind them under the GIL. With N
worker processes every worker also ran every loop's timer.

  * an API worker (BOSS_PROCESS_ROLE=api-worker) starts no thread but its own process care
    (background_loops.CARE), checked on the threads really running;
  * the scheduler starts every loop, once: starting them again starts nothing more;
  * the lifespan starts no loop except under the `_shared_loops` gate (checked on the source, so
    a loop added later without the gate fails here);
  * serve.py marks its workers and keeps the scheduler process running.

Exactly-once ACROSS schedulers (two pods) is each loop's own DB lease:
test_background_jobs_run_once_across_api_processes.py.
"""
from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]

#: Threads that are no loop of BOSS's: the interpreter's, a pool's, an executor's.
INFRASTRUCTURE = ("MainThread", "ThreadPoolExecutor", "asyncio_", "AnyIO worker", "pydevd",
                  "QueueFeederThread", "Dummy-")

CHILD = r"""
import json, os, sys, threading, time
from sqlalchemy import create_engine
from boss_engine.config import get_settings
from boss_engine.services import system_threads
# A database that is never there: each loop's first pass fails and the loop carries on, which is
# all this looks at (which threads start), with no database in the way.
engine = create_engine("postgresql+psycopg://nobody:nothing@127.0.0.1:9/none", future=True)
settings = get_settings()
before = {t.name for t in threading.enumerate()}
first = system_threads.start_all(engine, settings)
time.sleep(0.5)
after_first = sorted(t.name for t in threading.enumerate() if t.name not in before)
system_threads.start_all(engine, settings)
time.sleep(0.5)
after_second = sorted(t.name for t in threading.enumerate() if t.name not in before)
print("RESULT " + json.dumps({"started": first, "first": after_first, "second": after_second}))
sys.stdout.flush()
os._exit(0)
"""


def _threads(role: str) -> dict:
    env = {k: v for k, v in os.environ.items() if k not in ("PYTEST_CURRENT_TEST",)}
    env.update({"BOSS_PROCESS_ROLE": role, "PYTHONPATH": f"{ROOT}{os.pathsep}{ROOT / 'engine'}",
                "BOSS_LOCAL_SUPERVISOR": "0", "BOSS_BACKUP_SCHEDULE_ENABLED": "false",
                # every loop, including those that open their own engine, reaches no database
                "DATABASE_URL": "postgresql+psycopg://nobody:nothing@127.0.0.1:9/none"})
    out = subprocess.run([sys.executable, "-c", CHILD], cwd=ROOT, env=env, capture_output=True,
                         text=True, timeout=180)
    line = next((ln for ln in out.stdout.splitlines() if ln.startswith("RESULT ")), None)
    assert line, (out.stdout[-2000:], out.stderr[-2000:])
    return json.loads(line[len("RESULT "):])


def _boss_threads(names: list[str]) -> list[str]:
    return [n for n in names if not n.startswith(INFRASTRUCTURE)]


def test_an_api_worker_starts_only_its_own_process_care():
    from boss_engine.services.background_loops import CARE

    got = _threads("api-worker")
    loops = _boss_threads(got["first"])
    assert loops, "the care threads start (heartbeat, Stop watch, own children, memory trim)"
    assert set(loops) <= set(CARE), (
        f"an API worker started {sorted(set(loops) - set(CARE))}: an install-wide loop belongs "
        "in the scheduler (system_threads.start_all's `if shared:` blocks, apps/api/scheduler.py)")
    shared = {"metatron_turn_sweep", "system_doctor", "telemetry_retention", "skill_sources",
              "ticket_sync", "intake_processor", "reflection", "claude_login"}
    assert not shared & set(got["started"]), got["started"]
    assert "boss-reaper-local" in loops and "boss-reaper" not in loops


def test_the_scheduler_starts_every_loop_once():
    got = _threads("scheduler")
    loops = _boss_threads(got["first"])
    for name in ("boss-reaper", "boss-api-heartbeat", "boss-stop-watch"):
        assert name in loops, (name, loops)
    assert len(loops) > len(_boss_threads(_threads("api-worker")["first"])) + 3, loops
    for key in ("metatron_turn_sweep", "system_doctor", "telemetry_retention", "skill_sources",
                "ticket_sync", "intake_processor"):
        assert got["started"].get(key) is True, (key, got["started"])
    assert _boss_threads(got["second"]) == loops, "starting again starts nothing more"


def test_no_role_runs_both_as_before():
    from boss_engine.services import background_loops

    assert background_loops.role({}) == "all" and background_loops.runs_shared_loops({})
    assert not background_loops.runs_shared_loops({"BOSS_PROCESS_ROLE": "api-worker"})
    assert background_loops.runs_shared_loops({"BOSS_PROCESS_ROLE": "Scheduler"})


# ── the lifespan: every loop it starts is behind the gate ─────────────────────────────────────

#: Calls in main._lifespan that start a loop (a thread or task that keeps running).
LOOP_STARTERS = ("start_local_supervisor", "start", "start_for_api", "create_task")
#: One-shot tasks and process care the lifespan may start in every role.
EVERY_ROLE = {"_report_unread_variables", "_decide_agent_templates", "announce_claim_link_once",
              "start_stall_watch", "serve_preview_origin"}


def _lifespan() -> ast.AST:
    tree = ast.parse((ROOT / "apps/api/app/main.py").read_text())
    return next(n for n in ast.walk(tree)
                if isinstance(n, ast.AsyncFunctionDef) and n.name == "_lifespan")


def _name(call: ast.Call) -> str:
    f = call.func
    return f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else ""


def _gated(node: ast.AST, parents: dict) -> bool:
    while node in parents:
        node = parents[node]
        test = getattr(node, "test", None)
        if isinstance(node, (ast.If, ast.IfExp)) and "_shared_loops" in ast.unparse(test):
            return True
        if isinstance(node, ast.BoolOp) and "_shared_loops" in ast.unparse(node.values[0]):
            return True
    return False


def test_the_lifespan_starts_no_loop_outside_the_gate():
    fn = _lifespan()
    parents = {child: parent for parent in ast.walk(fn) for child in ast.iter_child_nodes(parent)}
    ungated = []
    for call in (n for n in ast.walk(fn) if isinstance(n, ast.Call)):
        name = _name(call)
        if name not in LOOP_STARTERS:
            continue
        text = ast.unparse(call)
        if any(ok in text for ok in EVERY_ROLE) or _gated(call, parents):
            continue
        if name == "create_task" and call.args and isinstance(call.args[0], ast.IfExp) \
                and "_shared_loops" in ast.unparse(call.args[0].test):
            continue
        ungated.append(f"line {call.lineno}: {text[:90]}")
    assert not ungated, ("the API lifespan starts a loop in every worker; run it in the "
                         "scheduler (behind `_shared_loops`): " + "; ".join(ungated))
    start_all = [ast.unparse(c) for c in ast.walk(fn)
                 if isinstance(c, ast.Call) and "start_system_threads" in ast.unparse(c.func)]
    assert start_all and all("shared=_shared_loops" in c for c in start_all), start_all


def test_the_scheduler_starts_what_the_lifespan_gates():
    source = (ROOT / "apps/api/scheduler.py").read_text()
    for starter in ("start_all(engine, settings, shared=True)", "maintenance.start(engine)",
                    "workflow_advancer.start_for_api(", "local_supervisor.start()",
                    "_claim_link_keeper"):
        assert starter in source, starter


# ── serve.py: the workers are marked, the scheduler kept running ──────────────────────────────

def test_serve_marks_its_workers_and_starts_the_scheduler(monkeypatch):
    from apps.api import serve

    started: list = []
    monkeypatch.setattr(serve.Scheduler, "start", lambda self: started.append(self) or self)
    env = {"BOSS_PREVIEW_LISTEN": "1"}
    sched = serve.start_scheduler(["--host", "0.0.0.0", "--port", "8123"], env)
    assert sched is not None and started == [sched]
    assert env["BOSS_PROCESS_ROLE"] == "api-worker", "the uvicorn workers inherit it"
    assert sched.env["BOSS_PROCESS_ROLE"] == "scheduler"
    assert sched.env["BOSS_SCHEDULER_WAIT_URL"] == "http://127.0.0.1:8123/health"
    assert "BOSS_PREVIEW_LISTEN" not in sched.env, "the preview origin is the workers'"
    assert sched.command[-2:] == ["-m", "apps.api.scheduler"]
    inline = {"BOSS_API_SCHEDULER": "inline", "BOSS_PROCESS_ROLE": "api-worker"}
    assert serve.start_scheduler(["--port", "8000"], inline) is None
    assert "BOSS_PROCESS_ROLE" not in inline, "inline: the workers run the loops, as before"


def test_a_scheduler_that_exits_is_started_again_and_stops_with_the_server(monkeypatch):
    from apps.api import serve

    monkeypatch.setattr(serve, "SCHEDULER_BACKOFF", 0.2)
    quits = serve.Scheduler([sys.executable, "-c", "raise SystemExit(3)"], dict(os.environ))
    quits.start()
    deadline = time.monotonic() + 20
    while quits.starts < 2 and time.monotonic() < deadline:
        time.sleep(0.1)
    quits.stop(timeout=5)
    assert quits.starts >= 2, "an exited scheduler is started again"
    stays = serve.Scheduler([sys.executable, "-c", "import time; time.sleep(60)"],
                            dict(os.environ)).start()
    deadline = time.monotonic() + 20
    while stays.process is None and time.monotonic() < deadline:
        time.sleep(0.1)
    stays.stop(timeout=10)
    assert stays.process.poll() is not None, "stopping the server stops the scheduler"
    assert stays.starts == 1


def test_the_scheduler_waits_for_the_api_then_starts_anyway():
    from apps.api import scheduler

    calls: list = []

    class Answer:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def read(self):
            return b"ok"

    def opener(url, timeout):
        calls.append(url)
        if len(calls) < 3:
            raise OSError("not yet")
        return Answer()

    assert scheduler.wait_for_api("http://127.0.0.1:1/health", opener=opener, sleep=lambda _s: None)
    assert len(calls) == 3
    assert not scheduler.wait_for_api("http://127.0.0.1:1/health", timeout=0,
                                      opener=lambda *_a, **_k: (_ for _ in ()).throw(OSError()),
                                      sleep=lambda _s: None)
    assert scheduler.wait_for_api("", opener=opener)


@pytest.mark.parametrize("raw, mode", [("", "process"), ("process", "process"),
                                       ("inline", "inline"), ("off", "inline")])
def test_the_scheduler_setting(raw, mode):
    from apps.api import serve

    assert serve.scheduler_mode({"BOSS_API_SCHEDULER": raw}) == mode
