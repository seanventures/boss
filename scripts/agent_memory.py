"""What one agent that only thinks costs the worker (BOSSAPP-1512), measured, not assumed.

Runs inside a container of the installed WORKER image (scripts/agent-memory.sh does), this checkout
mounted read-only, against a scratch test database. It measures the container's unreclaimable
memory (cgroup anon + unevictable, what the OOM killer counts) at rest and at the peak while N
of each run at once:

  * kernel_agent  — a workflow agent step's run on the worker path (agent_run_worker.execute:
                    lease, kernel drive, Postgres checkpoints) on the scripted engine;
  * meeting_seat  — one panelist's turn (meeting_service._ask on the kernel, TextEngine);
  * cli_start     — the coding CLI's own process starting (`claude --version`), the floor of
                    what a CLI brain adds on top of a kernel agent.

    python scripts/agent_memory.py [--n 1,4,16] [--think 3]

Prints one JSON line per measurement: {kind, n, base_mb, peak_mb, per_agent_mb}.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import threading
import time
import uuid

os.environ.setdefault("BOSS_EDITION", "community")
os.environ.setdefault("BOSS_AUTHZ_MODE", "shadow")
os.environ.setdefault("BOSS_IDENTITY_SERVER_KEY",
                      "dGVzdC1vbmx5LWlkZW50aXR5LXNlcnZlci1rZXktLS0tLS0tLS0tLS0tLS0=")


def unreclaimable_mb() -> float:
    from boss_engine.services.self_observability import memory_snapshot

    snap = memory_snapshot()
    return float(snap.get("unreclaimable_mb") or snap.get("used_mb") or 0.0)


class _Peak:
    def __init__(self):
        self.peak = 0.0
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        while not self.stop.is_set():
            self.peak = max(self.peak, unreclaimable_mb())
            time.sleep(0.05)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.stop.set()
        self.thread.join(2)


def _settle() -> float:
    import gc

    gc.collect()
    time.sleep(1.0)
    return unreclaimable_mb()


def _project(engine) -> str:
    from sqlalchemy import text

    pid = f"p_mem_{uuid.uuid4().hex[:8]}"
    with engine.begin() as c:
        c.execute(text("INSERT INTO orgs (id, name) VALUES ('org_mem', 'mem') ON CONFLICT DO NOTHING"))
        c.execute(text("INSERT INTO workspaces (id, org_id, name) VALUES ('ws_mem', 'org_mem', 'mem') "
                       "ON CONFLICT DO NOTHING"))
        c.execute(text("INSERT INTO projects (id, workspace_id, name, slug) VALUES "
                       "(:p, 'ws_mem', 'mem', :p)"), {"p": pid})
    return pid


def kernel_agents(engine, n: int, think: float) -> dict:
    from boss_engine.config import get_settings
    from boss_engine.kernel.scripted import Reply, Say, ScriptedEngine
    from boss_engine.services import agent_loop, agent_run_worker
    from boss_engine.services.jobs import JobLeaseService

    def turn(_m, _t):
        time.sleep(think)
        return Say('{"outcome": "completed", "summary": "' + "angle researched. " * 40 + '"}')

    agent_loop.project_chat_adapter = lambda *a, **k: ScriptedEngine([], after=Reply(turn))
    agent_loop.governed = lambda raw, *a, **k: raw
    settings = get_settings()
    jobs = JobLeaseService(settings)
    project = _project(engine)
    brief = "WHAT I WANT DONE\n" + ("research this angle of the brief in depth. " * 60)
    admitted = []
    with engine.begin() as c:
        for i in range(n):
            admitted.append(agent_loop.admit_agent_run(
                c, settings, project, "You are the researcher. " * 50, brief, max_steps=4,
                thread_ref=f"workflow_step:wfr_mem:{i}",
                finalize_ctx={"agent_step": {"role_key": "researcher", "skill_ids": [],
                                             "mcp_server_ids": [], "actor": "workflow"}}))
    base = _settle()

    def one(a):
        with engine.begin() as c:
            lease = jobs.lease_owned_job(c, project_id=project, job_id=a["job_id"],
                                         worker_id=f"w_mem_{a['run_id']}", lease_ttl_seconds=120)
        agent_run_worker.execute(engine, settings, kind="agent.run", job_id=a["job_id"],
                                 run_id=a["run_id"], worker_id=f"w_mem_{a['run_id']}",
                                 lease_token=lease["lease_token"])

    with _Peak() as peak:
        threads = [threading.Thread(target=one, args=(a,)) for a in admitted]
        for t in threads:
            t.start()
        for t in threads:
            t.join(120)
    return {"kind": "kernel_agent", "n": n, "base_mb": round(base, 1),
            "peak_mb": round(peak.peak, 1), "per_agent_mb": round((peak.peak - base) / n, 1)}


def meeting_seats(engine, n: int, think: float) -> dict:
    from boss_engine.services import meeting_service

    class Adapter:
        def create_text_response(self, prompt, system_prompt=None):
            time.sleep(think)
            return "ref", "A considered position. " * 120, {"model": "scripted-v1",
                                                            "prompt_tokens": 900,
                                                            "completion_tokens": 600}

    seat = meeting_service.Seat(Adapter(), project_id="p_mem", ref="mrun_mem")
    prompt = "The directive, the research and the earlier round. " * 200
    base = _settle()
    with _Peak() as peak:
        threads = [threading.Thread(target=meeting_service._ask,
                                    args=(seat, "You are the CTO. " * 40, prompt))
                   for _ in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(120)
    return {"kind": "meeting_seat", "n": n, "base_mb": round(base, 1),
            "peak_mb": round(peak.peak, 1), "per_agent_mb": round((peak.peak - base) / n, 1)}


def cli_start(n: int) -> dict:
    base = _settle()
    with _Peak() as peak:
        procs = [subprocess.Popen(["claude", "--version"], stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL) for _ in range(n)]
        for p in procs:
            p.wait(60)
    return {"kind": "cli_start", "n": n, "base_mb": round(base, 1),
            "peak_mb": round(peak.peak, 1), "per_agent_mb": round((peak.peak - base) / n, 1)}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--n", default="1,4,16")
    parser.add_argument("--think", type=float, default=3.0)
    args = parser.parse_args()
    from apps.api.tests.db_guard import assert_safe_to_wipe
    from boss_engine.db import ensure_schema, get_engine
    from boss_engine.dev.test_databases import guard_test_url

    assert_safe_to_wipe(os.environ.get("DATABASE_URL", ""))
    guard_test_url(variable="DATABASE_URL")
    engine = get_engine()
    ensure_schema(engine)
    for n in [int(x) for x in args.n.split(",")]:
        print(json.dumps(kernel_agents(engine, n, args.think)), flush=True)
        print(json.dumps(meeting_seats(engine, n, args.think)), flush=True)
        print(json.dumps(cli_start(min(n, 4))), flush=True)


if __name__ == "__main__":
    main()
