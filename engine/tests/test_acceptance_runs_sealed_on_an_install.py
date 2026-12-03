"""ACCEPTANCE RUNS IN THE SEALED SANDBOX ON AN INSTALL, OR WAITS ON ONE BLOCKER (laptop run 9).

wfr_8650fe6c's Acceptance retried for 53 minutes with "the acceptance sandbox will not run
commands unfenced": the worker leased `acceptance.check` and ran it in ITS container, which the
installer's compose starts with no sandbox entrypoint and no NET_ADMIN — only the api container
has the fence. These hold:

  * the worker hands the job to the API (POST /v1/acceptance-checks/run), as it hands a security
    scan or an engine check: the sealed sandbox is there;
  * a check that could not run for want of the sandbox says so in one recognisable way;
  * such a check parks its step on ONE environment blocker, "Waiting on sandbox isolation · …
    Fix: …", resumes when the probe finds the sandbox, and fails after the blockers' cap —
    never a retry storm, never a raw path on the panel, never unfenced.
"""
from __future__ import annotations

import uuid
from pathlib import Path

from sqlalchemy import text

from boss_engine.services import environment_blockers as eb
from boss_engine.services import workflow_capability_runner as runner
from boss_engine.services.acceptance import checks as acc_checks
from boss_engine.services.acceptance import session as acc_session

from .test_bossapp_1222_acceptance_step_and_policy import (  # noqa: F401 — fixtures
    _acc_workflow, _seed_code_task, eng, proj)
from .test_workflow_capability_runner import Ctx, _steps

REPO = Path(__file__).resolve().parents[2]


def test_the_worker_hands_only_its_lease_to_the_api_container():
    import sys

    sys.path.insert(0, str(REPO / "apps" / "worker"))
    from boss_worker import runner as worker_runner
    from boss_worker.control_plane import ControlPlaneClient

    assert callable(getattr(ControlPlaneClient, "run_acceptance_check", None))
    sent = {}

    class _Client:
        worker_id = "w-1"

        def run_acceptance_check(self, payload):
            sent.update(payload)
            return {"ok": True, "verdict": "met"}

    class _Job:
        id, kind, project_id = "job_1", "acceptance.check", "p"
        payload = {"acceptance_check_id": "acc_1", "project_id": "p", "source": "/etc"}
        lease_token, attempt, task_id, data_boundary = "t", 1, None, "internal"

    got = worker_runner.execute_job(_Job(), _Client())
    assert got.get("verdict") == "met"
    assert sent == {"job_id": "job_1", "worker_id": "w-1", "lease_token": "t"}
    route = (REPO / "apps" / "api" / "app" / "routers" / "acceptance_console.py").read_text()
    assert '"/v1/acceptance-checks/run"' in route and "P.WORKER_LEASE" in route


def test_the_route_takes_nothing_but_a_lease():
    import pydantic

    from apps.api.app.routers.acceptance_console import AcceptanceJobLease

    AcceptanceJobLease(job_id="j", worker_id="w", lease_token="t")
    for forged in ({"job_id": "j", "worker_id": "w", "lease_token": "t", "source": "/etc"},
                   {"job_id": "j", "worker_id": "w", "lease_token": "t",
                    "deployed_url": "http://attacker.example"},
                   {"job_id": "j", "worker_id": "w"}):
        try:
            AcceptanceJobLease(**forged)
        except pydantic.ValidationError:
            continue
        raise AssertionError(f"accepted a forged body: {sorted(forged)}")


def _leased(c, proj: str, *, kind: str = "acceptance.check", payload=None,
            worker: str = "w-1") -> tuple[str, str]:
    from boss_engine.config import get_settings
    from boss_engine.services.jobs import JobLeaseService, enqueue_job

    job = enqueue_job(c, proj, kind, payload or {"acceptance_check_id": "acc_x"})
    job_id = str(job["id"] if isinstance(job, dict) else job)
    lease = JobLeaseService(get_settings()).lease_owned_job(
        c, project_id=proj, job_id=job_id, worker_id=worker, lease_ttl_seconds=600)
    return job_id, str(lease["lease_token"])


def test_a_forged_or_dead_lease_is_refused_and_nothing_runs(eng, proj):  # noqa: F811
    import threading

    import pytest

    from boss_engine.config import get_settings

    ran = []

    def run(*a, **k):
        ran.append(a)
        return {"ok": True}

    with eng.begin() as c:
        job_id, token = _leased(c, proj)
        other_id, other_token = _leased(c, proj, kind="engine.check")
        expired_id, expired_token = _leased(c, proj)
        c.execute(text("UPDATE jobs SET lease_expires_at = now() - interval '1 minute' "
                       "WHERE id = :i"), {"i": expired_id})
    for job, worker, tok in ((job_id, "w-1", "forged"), (job_id, "w-2", token),
                             ("job_missing", "w-1", token), (other_id, "w-1", other_token),
                             (expired_id, "w-1", expired_token)):
        with pytest.raises(acc_session.LeaseRefused) as got:
            acc_session.execute_leased_job(eng, get_settings(), job_id=job, worker_id=worker,
                                           lease_token=tok, run=run,
                                           slots=threading.BoundedSemaphore(2))
        assert got.value.status == 409
    assert ran == []


def test_the_payload_comes_from_the_job_row_and_the_egress_from_the_run(eng, proj):  # noqa: F811
    import threading

    from boss_engine.config import get_settings

    got = {}

    def run(_engine, _settings, payload):
        got.update(payload)
        return {"ok": True, "verdict": "met"}

    with eng.begin() as c:
        job_id, token = _leased(c, proj, payload={
            "acceptance_check_id": "acc_x", "project_id": "someone-else",
            "source": "/var/lib/boss/repos/other/x.git", "token": "ghp_x", "owner": "o",
            "repo": "r", "head_sha": "abc", "deployed_url": "http://attacker.example",
            "deployment_id": "dep_x", "workflow_run_id": "wfr_none", "policy": {"budget_usd": 1}})
    out = acc_session.execute_leased_job(eng, get_settings(), job_id=job_id, worker_id="w-1",
                                         lease_token=token, run=run,
                                         slots=threading.BoundedSemaphore(2))
    assert out["verdict"] == "met"
    assert got["project_id"] == proj, "the project is the job's, never the payload's"
    for key in ("source", "token", "owner", "repo", "head_sha", "deployed_url", "deployment_id"):
        assert key not in got, key
    assert got["policy"] == {"budget_usd": 1}, "the limits BOSS wrote on the job stand"


def test_a_busy_api_hands_the_job_back_without_spending_an_attempt(eng, proj):  # noqa: F811
    import threading

    from boss_engine.config import get_settings

    slots = threading.BoundedSemaphore(1)
    slots.acquire()
    with eng.begin() as c:
        job_id, token = _leased(c, proj)
        before = c.execute(text("SELECT attempt FROM jobs WHERE id = :i"), {"i": job_id}).scalar()
    out = acc_session.execute_leased_job(eng, get_settings(), job_id=job_id, worker_id="w-1",
                                         lease_token=token, slots=slots,
                                         run=lambda *a: (_ for _ in ()).throw(AssertionError()))
    with eng.begin() as c:
        row = c.execute(text("SELECT status, attempt, lease_owner FROM jobs WHERE id = :i"),
                        {"i": job_id}).mappings().one()
    assert out == {"job_deferred": True, "reason": "acceptance_busy"}
    assert row["status"] == "queued" and row["lease_owner"] is None
    assert int(row["attempt"] or 0) < int(before or 0), "the lease's attempt is handed back"


def test_compose_gives_the_fence_to_the_api_only():
    import yaml

    compose = yaml.safe_load((REPO / "scripts" / "install" / "community-compose.yml").read_text())
    api, worker = compose["services"]["api"], compose["services"]["worker"]
    assert "NET_ADMIN" in (api.get("cap_add") or []) and str(api.get("user")) == "0:0"
    assert "NET_ADMIN" not in (worker.get("cap_add") or []), \
        "the worker has no fence: a sealed job must run in the api container"


def test_a_check_with_no_sealed_sandbox_says_so_in_one_way():
    why = f"{acc_session.FENCE_UNAVAILABLE}: the acceptance sandbox will not run commands unfenced"
    assert acc_session.fence_unavailable(why)
    assert not acc_session.fence_unavailable("MissingGitHubHost: no host")
    blocker = eb.sandbox_blocker(why)
    assert blocker.cause == eb.SANDBOX_ISOLATION in eb.CAUSES
    assert eb.SANDBOX_ISOLATION in eb.PROBES
    assert blocker.fix.startswith("Fix:") and "/var/lib" not in blocker.headline + blocker.fix


def _finalize_unfenced(c, check_id: str) -> None:
    acc_checks.finalize_check(c, check_id, record={
        "verdict": "not_run",
        "why": f"{acc_session.FENCE_UNAVAILABLE}: the acceptance sandbox will not run commands "
               "unfenced: sandbox isolation is required but boss-sandbox-exec, "
               "/var/lib/boss/sandboxes, /run/boss-shim or the network fence is missing",
        "counts": {"met": 0, "partial": 0, "missing": 0, "unjudged": 0}, "items": []})


def test_no_sealed_sandbox_waits_on_one_blocker_then_stops(eng, proj, monkeypatch):  # noqa: F811
    monkeypatch.setattr(eb, "MAX_PARKS", 2)
    build_id = f"crun_sbx_{uuid.uuid4().hex[:8]}"
    outcomes: list = []
    with eng.begin() as c:
        _seed_code_task(c, proj, build_id)
        wf = _acc_workflow(c, proj, {"run_id": build_id, "profile": "lean"})
        for _ in range(4):
            runner.tick(c, Ctx(eng), project_id=proj)
            st = _steps(c, wf["id"])["acc"]
            if st["status"] != "waiting":
                break
            _finalize_unfenced(c, st["output"]["acceptance_check_id"])
            outcomes += [r.get("outcome") for r in runner.resume_awaited(
                c, project_id=proj, run_id=wf["id"], worker_id="w1", ctx=Ctx(eng))]
            st = _steps(c, wf["id"])["acc"]
            if st["status"] == "ready":
                sentence = (st["output"].get("waiting") or {}).get("sentence") or ""
                assert sentence.startswith("Waiting on sandbox isolation"), sentence
                assert "/var/lib" not in sentence and "Traceback" not in sentence
                blocked = c.execute(text("SELECT blocked_reason FROM workflow_runs WHERE id = :r"),
                                    {"r": wf["id"]}).scalar()
                assert blocked == sentence
                # The probe has not found the sandbox; a person's wait runs out: run it now.
                c.execute(text("UPDATE workflow_step_runs SET run_after = now() WHERE "
                               "workflow_run_id = :r AND step_id = 'acc'"), {"r": wf["id"]})
        st = _steps(c, wf["id"])["acc"]
        retried = c.execute(text("SELECT count(*) FROM events WHERE project_id = :p AND "
                                 "event_type = 'acceptance.retrying'"), {"p": proj}).scalar()
        entries = [e for e in eb.active(c) if e.get("cause") == eb.SANDBOX_ISOLATION]
    assert outcomes.count("waiting_on_environment") == 2, outcomes
    assert retried == 0, "a missing sandbox is never a retry"
    assert st["status"] == "failed" and "sandbox isolation" in str(st.get("last_error"))
    assert len(entries) <= 1, "one blocker, however many steps wait on it"
