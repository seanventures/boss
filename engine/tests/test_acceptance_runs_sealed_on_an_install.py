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


def test_the_worker_hands_acceptance_to_the_api_container():
    import sys

    sys.path.insert(0, str(REPO / "apps" / "worker"))
    from boss_worker import runner as worker_runner
    from boss_worker.control_plane import ControlPlaneClient

    assert callable(getattr(ControlPlaneClient, "run_acceptance_check", None))
    sent = {}

    class _Client:
        def run_acceptance_check(self, payload):
            sent.update(payload)
            return {"ok": True, "verdict": "met"}

    class _Job:
        id, kind, project_id = "job_1", "acceptance.check", "p"
        payload = {"acceptance_check_id": "acc_1", "project_id": "p"}
        lease_token, attempt, task_id, data_boundary = "t", 1, None, "internal"

    got = worker_runner.execute_job(_Job(), _Client())
    assert got.get("verdict") == "met" and sent["acceptance_check_id"] == "acc_1"
    route = (REPO / "apps" / "api" / "app" / "routers" / "acceptance_console.py").read_text()
    assert '"/v1/acceptance-checks/run"' in route and "P.WORKER_LEASE" in route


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
