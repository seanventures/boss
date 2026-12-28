"""Builds never overload their host, and a retry after an infra death keeps its design (G18).

2026-12-27, the laptop (8 GB Docker VM, 1 GB swap): three governed builds of BOSS's own repo
started together. "Builds at once" counted only builds HOLDING the heavy slot, and a build that
is designing gives its slot back, so all three were admitted. The VM's swap ran out, the API's
workers were killed under the stall, and all three builds died. Five minutes later BOSS's own
automatic retry started two more (four on the host), and each retry was "a fresh, full build"
although the dead attempt had finished five minutes of design.

  * admission caps EVERY live build, thinking or working, across all projects
    (max_concurrent_builds: 1 under 12 GB, 2 under 24 GB, or BOSS_MAX_CONCURRENT_BUILDS); the
    third build is queued "waiting for capacity: 2 builds running, limit 2" and starts by itself
    when one ends;
  * BOSS's automatic retry is queued like any build and is held by the same cap;
  * swap nearly gone holds a new build;
  * a fresh retry of a build that died of an infra failure inherits the finished design, so the
    design chain does not run again (carries_design).
"""
from __future__ import annotations

import json
import uuid

import pytest
from sqlalchemy import text

from boss_engine.config import Settings
from boss_engine.services import admission
from boss_engine.services import code_task_service as cts
from boss_engine.services.admission import Capacity
from boss_engine.services.workload_profiles import DEFAULTS

from .test_an_automatic_retry_runs_under_the_persons_grant_or_not_at_all import (  # noqa: F401
    _infra_retry, _workflow_build)
from .test_identity_agents_workflow_consent import env  # noqa: F401  (full-schema fixture)
from .test_no_step_is_blocked_by_consent import staffed  # noqa: F401

CODE = DEFAULTS["code.task"]
GB = 1024.0
#: A 16 GB, 8-core host at rest: memory, CPU and slots would admit four builds at once.
ROOMY_16 = Capacity(total_mb=16 * GB, available_mb=13 * GB, cores=8, disk_free_gb=200.0,
                    load_per_core=0.05)


# ── the cap, pure ───────────────────────────────────────────────────────────────────────────

def test_the_build_cap_defaults_from_the_host_size(monkeypatch):
    monkeypatch.delenv("BOSS_MAX_CONCURRENT_BUILDS", raising=False)
    assert admission.default_max_builds(Capacity(total_mb=7.6 * GB, available_mb=5 * GB)) == 1
    assert admission.default_max_builds(Capacity(total_mb=16 * GB, available_mb=12 * GB)) == 2
    assert admission.default_max_builds(Capacity(total_mb=32 * GB, available_mb=30 * GB)) is None
    assert admission.default_max_builds(Capacity(total_mb=0, available_mb=0)) == 1
    assert admission.max_concurrent_builds(None, ROOMY_16)["value"] == 2
    monkeypatch.setenv("BOSS_MAX_CONCURRENT_BUILDS", "3")
    assert admission.max_concurrent_builds(None, ROOMY_16) == {
        "value": 3, "source": "setting", "why": "BOSS_MAX_CONCURRENT_BUILDS=3."}


def test_the_third_build_waits_with_the_reason_even_when_the_others_are_only_thinking():
    # Two builds designing: they gave their heavy slots back (in_flight 0), so slots and memory
    # alone admitted a third. The cap counts them.
    held = admission.decide(ROOMY_16, CODE, in_flight=0, slots=4, running_total=2,
                            max_builds=2, builds_running=2)
    assert not held.admitted and held.code == "max_concurrent_builds"
    assert held.shortfall == "waiting for capacity: 2 builds running, limit 2"
    assert admission.decide(ROOMY_16, CODE, in_flight=0, slots=4, running_total=1,
                            max_builds=2, builds_running=1).admitted
    # Without the cap (a big host) the old rule stands.
    assert admission.decide(ROOMY_16, CODE, in_flight=0, slots=4, running_total=2).admitted


def test_swap_nearly_full_holds_a_new_build_but_never_the_only_one():
    swapped = Capacity(**{**ROOMY_16.__dict__, "swap_total_mb": 1024.0, "swap_used_mb": 1023.8,
                          "notes": []})
    held = admission.decide(swapped, CODE, in_flight=1, slots=4, running_total=1)
    assert not held.admitted and "swap nearly full" in held.shortfall
    assert admission.decide(swapped, CODE, in_flight=0, slots=4, running_total=0).admitted
    roomy_swap = Capacity(**{**ROOMY_16.__dict__, "swap_total_mb": 1024.0, "swap_used_mb": 100.0,
                             "notes": []})
    assert admission.decide(roomy_swap, CODE, in_flight=1, slots=4, running_total=1).admitted


def test_a_preview_is_not_a_build_for_the_cap():
    assert "preview.start" not in admission.ENGINE_SESSION_KINDS
    assert {"code.task", "governed.code_task"} <= set(admission.ENGINE_SESSION_KINDS)


# ── the cap at lease (Postgres) ─────────────────────────────────────────────────────────────

def _live_build(c, project_id: str) -> str:
    job_id = f"job_g18_{uuid.uuid4().hex[:10]}"
    c.execute(text("INSERT INTO jobs (id, project_id, kind, payload, status, lease_owner, "
                   "lease_expires_at) VALUES (:id, :p, 'code.task', '{}'::jsonb, 'running', "
                   "'w_g18', now() + interval '10 minutes')"), {"id": job_id, "p": project_id})
    return job_id


def _only(c, keep: list[str]) -> None:
    """Inside the test's transaction (rolled back): every other build job out of the way."""
    c.execute(text("UPDATE jobs SET status = 'succeeded' WHERE NOT (id = ANY(:keep)) AND "
                   "status IN ('queued', 'leased', 'running')"), {"keep": keep})
    c.execute(text("DELETE FROM system_state WHERE key IN ('degradation', 'builds_at_once', "
                   "'max_concurrent_builds')"))


def _job_row(c, job_id: str):
    return c.execute(text("SELECT status, last_error FROM jobs WHERE id = :id"),
                     {"id": job_id}).mappings().one()


@pytest.fixture
def roomy_host(monkeypatch):
    monkeypatch.delenv("BOSS_MAX_CONCURRENT_BUILDS", raising=False)
    monkeypatch.setattr(admission, "sample", lambda: ROOMY_16)


def test_admission_queues_the_third_build_and_starts_it_when_one_ends(env, roomy_host):  # noqa: F811
    from boss_engine.services.jobs import JobLeaseService

    third = f"job_g18_{uuid.uuid4().hex[:10]}"
    with env.engine.connect() as c:
        outer = c.begin()
        try:
            running = [_live_build(c, env.project), _live_build(c, env.project)]
            c.execute(text("INSERT INTO jobs (id, project_id, kind, payload) VALUES "
                           "(:id, :p, 'code.task', '{}'::jsonb)"), {"id": third, "p": env.project})
            _only(c, running + [third])
            leased = JobLeaseService(Settings()).claim_job(c, "w_g18", ["code.task"], 60)
            assert leased is None
            row = _job_row(c, third)
            assert row["status"] == "queued"
            assert row["last_error"]["deferred_reason"] == "host_capacity"
            assert "waiting for capacity: 2 builds running, limit 2" in row["last_error"]["message"]
            # One build ends: the third starts by itself on the next poll.
            c.execute(text("UPDATE jobs SET status = 'succeeded' WHERE id = :id"),
                      {"id": running[0]})
            c.execute(text("UPDATE jobs SET run_after = now() WHERE id = :id"), {"id": third})
            leased = JobLeaseService(Settings()).claim_job(c, "w_g18", ["code.task"], 60)
            assert leased is not None and leased["id"] == third
        finally:
            outer.rollback()


def test_an_automatic_retry_respects_admission(env, staffed, roomy_host):  # noqa: F811
    from boss_engine.services.jobs import JobLeaseService

    _wf, crun, _grant = _workflow_build(env)
    out = _infra_retry(env, crun)
    child = out.get("auto_retry_run_id")
    assert child, out
    with env.engine.begin() as c:
        retry_job = c.execute(text("SELECT id FROM jobs WHERE kind = 'code.task' AND "
                                   "payload->>'run_id' = :r"), {"r": child}).scalar_one()
    try:
        with env.engine.connect() as c:
            outer = c.begin()
            try:
                running = [_live_build(c, env.project), _live_build(c, env.project)]
                _only(c, running + [retry_job])
                c.execute(text("UPDATE jobs SET run_after = now() WHERE id = :id"),
                          {"id": retry_job})
                assert JobLeaseService(Settings()).claim_job(c, "w_g18", ["code.task"], 60) is None
                row = _job_row(c, retry_job)
                assert row["status"] == "queued"
                assert "waiting for capacity: 2 builds running, limit 2" in \
                    row["last_error"]["message"]
            finally:
                outer.rollback()
    finally:
        with env.engine.begin() as c:
            c.execute(text("UPDATE jobs SET status = 'cancelled' WHERE id = :id"),
                      {"id": retry_job})


# ── a retry after an infra death keeps its design ───────────────────────────────────────────

PLAN = "1. Add `apps/api/app/routers/orders.py`.\n2. Test it in `apps/api/tests/test_orders.py`."


def test_carries_design_only_when_the_design_was_never_judged():
    design = {"plan": PLAN}
    dropped = "Server disconnected without sending a response"
    assert cts.carries_design(design, fresh=True, prior_error=dropped)
    assert cts.carries_design(design, fresh=True, prior_error=(
        "the API process running this build went away (RemoteProtocolError); "
        "the build resumes on the next attempt"))
    assert not cts.carries_design(design, fresh=True, prior_error="tests failed: 3 of 9")
    assert cts.carries_design(design, fresh=False, prior_error="tests failed: 3 of 9")
    assert not cts.carries_design({"plan": "  "}, fresh=True, prior_error=dropped)
    assert not cts.carries_design(None, fresh=False, prior_error=None)


def test_resume_skips_a_completed_design(env, staffed):  # noqa: F811
    """The attempt died after its design (the API worker hosting it was killed). BOSS's
    automatic retry is a fresh build (no file was kept) and still inherits the design, so the
    pipeline resumes it (resume_design) instead of running the design chain again."""
    from boss_engine.services.build_files import files_of

    _wf, crun, _grant = _workflow_build(
        env, error="Server disconnected without sending a response")
    with env.engine.begin() as c:
        c.execute(text("UPDATE code_task_runs SET state = CAST(:s AS jsonb), finalize_ctx = "
                       "finalize_ctx || CAST(:f AS jsonb) WHERE id = :i"),
                  {"s": json.dumps({"design": {"plan": PLAN, "spec": "orders API"}}),
                   "f": json.dumps({"completed_stages": ["design"]}), "i": crun})
    out = _infra_retry(env, crun)
    child = out.get("auto_retry_run_id")
    assert child, out
    with env.engine.begin() as c:
        run = c.execute(text("SELECT * FROM code_task_runs WHERE id = :i"),
                        {"i": child}).mappings().one()
        c.execute(text("UPDATE jobs SET status = 'cancelled' WHERE kind = 'code.task' AND "
                       "payload->>'run_id' = :r"), {"r": child})
    fctx = run["finalize_ctx"] or {}
    assert fctx.get("fresh_build") is True, "no file was kept: a fresh build"
    inherited = files_of(dict(run)).get("inherited_design")
    # The pipeline's resume reads exactly this (governed: `resume_design = inherited` when its
    # plan is non-empty), and a resumed design skips standards, spec, plan and review_plan.
    assert isinstance(inherited, dict) and inherited.get("plan") == PLAN


def test_the_pipeline_resumes_an_inherited_design_instead_of_designing():
    import inspect

    from boss_engine.services import governed_code_task_service as governed

    src = inspect.getsource(governed._run_governed_code_task)
    assert 'inherited = _kept_files.get("inherited_design")' in src
    assert "resume_design = inherited" in src
    assert "if do_design and resume_design:" in src
