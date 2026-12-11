"""Vigil retention sweeps on ONE API process per pass, and another takes over when it stops
(BOSSAPP-1675; the stateless rule, BOSSAPP-1640/1643).

Real separate processes (apps/api/tests/api_process_child.py: spawned, own pid, own
api_processes heartbeat) on the run's database and one shared store directory: each runs the real
`retention.tick` under the `vigil.retention` lease. Exactly one sweeps each pass, every expired
folder is deleted once with one audit event, and when the holder is killed a sibling takes the
lease once its ttl runs out.
"""
from __future__ import annotations

import time
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from sqlalchemy import text

from apps.api.tests.test_background_jobs_run_once_across_api_processes import api_workers, ask, kill

PROJECT = "boss-dogfood"


def vigil_tick_in_sibling(engine, root: str, lease_s: float):
    """Runs IN THE SIBLING: one retention pass on the shared store directory."""
    from boss_engine.vigil.store import LocalStore
    from boss_engine.vigil.store import retention

    settings = SimpleNamespace(vigil_store="local", vigil_root_path=root)
    out = retention.tick(engine, settings, lease_s=lease_s, store=LocalStore(root))
    return None if out is None else sorted(out["deleted"])


def _expired_runs(engine, root, org: str, task: str, n: int) -> list[str]:
    from boss_engine.vigil import runs
    from boss_engine.vigil.store import LocalStore

    store = LocalStore(root)
    made = []
    created = datetime.now(timezone.utc) - timedelta(days=40)
    with engine.begin() as c:
        for i in range(n):
            folder = runs.open_run(c, store, org_id=org, project_id=PROJECT, task_id=task,
                                   period_start=created - timedelta(days=7), period_end=created,
                                   version=i + 1, now=created)
            folder.put("findings.jsonl", b"{}\n")
            runs.complete(c, folder, counts={"findings": 1})
            made.append(folder.manifest.run_id)
    return made


def test_one_process_sweeps_each_pass_and_another_takes_over(engine, tmp_path):
    from boss_engine.config import get_settings
    from boss_engine.vigil.store import retention

    org = str(get_settings().default_org_id)
    task = f"vt_lease_{uuid.uuid4().hex[:8]}"
    root = str(tmp_path / "vigil")
    with engine.begin() as c:
        c.execute(text("DELETE FROM ha_scheduler_leases WHERE family = :f"),
                  {"f": retention.LEASE})
    first = _expired_runs(engine, root, org, task, 3)
    try:
        with api_workers(3) as workers:
            passes = [ask(w, "call", f"{__name__}:vigil_tick_in_sibling", root, 4)
                      for w in workers]
            swept = [p for p in passes if p is not None]
            assert len(swept) == 1, passes                    # one holder sweeps
            assert swept[0] == sorted(first)
            holder = workers[passes.index(swept[0])]

            # The next pass: the same holder sweeps the new expiries, the others stay out.
            second = _expired_runs(engine, root, org, task + "b", 2)
            again = [ask(w, "call", f"{__name__}:vigil_tick_in_sibling", root, 4)
                     for w in workers]
            assert [p for p in again if p is not None] == [sorted(second)], again
            assert again[workers.index(holder)] == sorted(second)

            # The holder dies: once its lease runs out, a sibling sweeps.
            kill(holder)
            third = _expired_runs(engine, root, org, task + "c", 1)
            rest = [w for w in workers if w is not holder]
            took = None
            deadline = time.monotonic() + 30
            while took is None and time.monotonic() < deadline:
                answers = [ask(w, "call", f"{__name__}:vigil_tick_in_sibling", root, 4)
                           for w in rest]
                done = [a for a in answers if a is not None]
                assert len(done) <= 1, answers
                took = done[0] if done else None
                if took is None:
                    time.sleep(1)
            assert took == sorted(third)
        with engine.connect() as c:
            events = c.execute(text(
                "SELECT entity_id, count(*) FROM events WHERE event_type = 'vigil.run.deleted' "
                "AND entity_id = ANY(:ids) GROUP BY entity_id"),
                {"ids": first + second + third}).all()
        assert sorted(e[0] for e in events) == sorted(first + second + third)
        assert all(e[1] == 1 for e in events), events      # each deletion audited once
    finally:
        with engine.begin() as c:
            c.execute(text("DELETE FROM vigil_runs WHERE task_id LIKE :t"), {"t": task + "%"})
            c.execute(text("DELETE FROM ha_scheduler_leases WHERE family = :f"),
                      {"f": retention.LEASE})
