"""A sample project's setup is seen, claimed and taken over across API processes (BOSSAPP-1642).

sample_projects._JOBS / _LATEST held each setup's rows, and which setup is an org's latest, in the
process that ran it: a person polling the setup on another API worker saw nothing running and could
press Set up again, starting a second setup beside the first. Setups are sample_project_jobs rows now:
the running process saves its view, one running setup per org and sample (the claim is a partial
unique index), and a setup whose process died is interrupted, never running for ever. Real separate
processes (api_process_child).

Real Postgres; no network.
"""
from __future__ import annotations

import time
import uuid

import pytest

from apps.api.tests.test_background_jobs_run_once_across_api_processes import api_workers, ask, kill
from boss_engine.services import sample_projects as sp

KEY = "gateway-config"


def _job(org: str) -> "sp.Job":
    return sp.Job(id=f"smp_{uuid.uuid4().hex[:12]}", key=KEY, org_id=org, actor="ceo",
                  principal_id=None, rows=[sp.Row("project", "Project", "a project"),
                                           sp.Row("gateway", "Gateway", "a gateway")],
                  started_at=sp._now())


def run_setup_in_sibling(engine, org: str) -> str:
    """Runs IN THE SIBLING: it claims the org's setup and runs it (its first row running)."""
    job = _job(org)
    sp._claim(job)
    with job.lock:
        job.rows[0].state, job.rows[0].line = "running", "Making the project"
    sp._save(job)
    return job.id


@pytest.fixture(autouse=True)
def _clean():
    sp.forget_jobs_for_tests()
    yield
    sp.forget_jobs_for_tests()


def test_a_setup_running_in_a_sibling_is_seen_here_and_never_started_twice(engine):
    org = f"org_{uuid.uuid4().hex[:6]}"
    with api_workers(1) as (sibling,):
        job_id = ask(sibling, "call", f"{__name__}:run_setup_in_sibling", org)
        seen = sp.latest_job(org, KEY)
        assert seen is not None and seen.id == job_id and seen.state == "running"
        assert seen.view()["rows"][0]["line"] == "Making the project"
        with pytest.raises(sp.SetupRunning) as running:
            sp._claim(_job(org))               # Set up pressed again, on this process
        assert running.value.view["id"] == job_id, "the one running is answered"
        kill(sibling)                          # its process dies mid-setup
    after = sp.latest_job(org, KEY)
    assert after.id == job_id and after.state in ("failed", "partial"), "interrupted, not running"
    assert after.view()["rows"][0]["state"] == "failed"
    mine = _job(org)
    sp._claim(mine)                            # now this process may run it
    assert sp.latest_job(org, KEY).id == mine.id


def test_a_final_save_that_fails_is_retried(engine, monkeypatch):
    org = f"org_{uuid.uuid4().hex[:6]}"
    job = _job(org)
    sp._claim(job)
    with job.lock:
        job.state = "done"
    real = sp._save
    calls = {"n": 0}

    def blip(j, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("database blip")
        return real(j, **kw)

    monkeypatch.setattr(sp, "_save", blip)
    monkeypatch.setattr(sp, "FINAL_SAVE_RETRY_SECONDS", 0.05)
    sp._final_save(job)
    from sqlalchemy import text

    def row_state():
        with engine.connect() as c:
            return c.execute(text("SELECT state FROM sample_project_jobs WHERE id = :i"),
                             {"i": job.id}).scalar()

    end = time.monotonic() + 10
    while row_state() != "done":               # the ROW, as every other process reads it
        assert time.monotonic() < end, "the final save was never retried"
        time.sleep(0.05)
    assert calls["n"] >= 2
    with sp._JOBS_GUARD:
        sp._JOBS.pop(job.id, None)              # another process reads the row, not this Job
    assert sp.latest_job(org, KEY).state == "done"
