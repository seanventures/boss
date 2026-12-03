"""WHAT THE ONBOARDING-CHAIN JOURNEY FOUND (tests/e2e/gate/onboarding_chain.py, 2026-12-03).

The journey plays "Onboard a config file" on BOSS's real API, worker and sealed sandbox against a
local repository. Its first runs found these, each fixed where it is decided:

  * every acceptance check of a LOCAL project failed `MissingGitHubHost` — the step's job names no
    repository, so the sandbox fell back to the install's GitHub target; it now clones the
    build's own repository, from its bare repository when BOSS keeps it on this machine;
  * a check that could never run was retried every two seconds, forever: its retry count lived
    in a column every requeue resets;
  * BOSS's own request to the run's deployed target inherited the session's taint (`go run` of the
    project's checker fills Go's build cache), so every contract-test item read "not verified";
  * the agent's wildcard CORS that BOSS put back was never said on the pull request;
  * a staging card's refusal called it "a production change";
  * a rejected config file's run report said "Not checked" and nothing about the open P0 findings;
  * the scripted conformance engine is routed like a connected engine where the gate turned it on,
    so a run can start through Start (readiness, consent) as a person starts one.
"""
from __future__ import annotations

import json
import uuid
from pathlib import Path

import pytest
from sqlalchemy import text

from boss_engine.services import input_fidelity, run_retrospective, scripted_engine
from boss_engine.services import separation_of_duties as sod
from boss_engine.services import workflow_capability_runner as runner
from boss_engine.services.acceptance import checks as acc_checks
from boss_engine.services.acceptance import session as acc_session

from .test_bossapp_1222_acceptance_step_and_policy import (  # noqa: F401 — fixtures
    _acc_workflow, _seed_code_task, eng, proj)
from .test_workflow_capability_runner import Ctx, _steps

# ── the conformance engine is connected where the gate turned it on ────────────────────────────


def test_the_scripted_engine_is_connected_only_where_the_gate_turned_it_on(monkeypatch):
    from boss_engine.services import setup_service

    found: dict = {}
    monkeypatch.delenv(scripted_engine.ENABLE_ENV, raising=False)
    setup_service._offer_conformance_engine({"scripted"}, found)  # noqa: SLF001
    assert found == {}
    monkeypatch.setenv(scripted_engine.ENABLE_ENV, "1")
    setup_service._offer_conformance_engine(set(), found)  # noqa: SLF001 — not offered: unknown
    assert found == {}
    setup_service._offer_conformance_engine({"scripted"}, found)  # noqa: SLF001
    assert found["scripted"]["kind"] == "local" and found["scripted"]["working"] is True


# ── the scripted engine's CORS fault ───────────────────────────────────────────────────────────


def test_the_loosen_cors_fault_widens_the_origins_once(tmp_path):
    target = tmp_path / "config" / "tenants" / "t.yaml"
    target.parent.mkdir(parents=True)
    target.write_text("routes:\n  - path: /v1/x\n    cors:\n"
                      "      allow_origins: [\"https://a.example\"]\n")
    eng_ = scripted_engine.ScriptedEngine(faults={"loosen_cors"})
    state = scripted_engine._RunState()  # noqa: SLF001
    prompt = f"{scripted_engine.REMEDIATION_MARKER}\nOutput: `config/tenants/t.yaml`\n"
    summary, written = eng_._play("implement", prompt, tmp_path, "", False, state, [])  # noqa: SLF001
    assert written == ["config/tenants/t.yaml"] and "allowed every origin" in summary
    assert 'allow_origins: ["*"]' in target.read_text()
    _, again = eng_._play("implement", prompt, tmp_path, "", False, state, [])  # noqa: SLF001
    assert again == []


# ── the refusal says what the card says ────────────────────────────────────────────────────────


def test_a_staging_cards_refusal_never_calls_it_a_production_change(monkeypatch):
    monkeypatch.setattr(sod, "kind_of", lambda d: ("gate:config_deploy", sod.PRODUCTION))
    monkeypatch.setattr(sod, "requesters", lambda c, d: ["usr_a"])
    monkeypatch.setattr(sod, "_org_of", lambda c, p: "org")
    monkeypatch.setattr(sod, "_same_person_keys", lambda c, o, ids: {"k"})
    monkeypatch.setattr(sod, "_break_glass", lambda c, p, a: None)
    monkeypatch.setattr(sod, "active_people", lambda c, p, identity=None: 3)
    monkeypatch.setattr(sod, "_name", lambda c, p, who: "Seed Owner")
    for env, words in (("staging", "a change that deploys to staging"),
                       ("production", "a production change")):
        decision = {"id": "dec_x", "project_id": "p", "recommendation": {"environment": env}}
        said = sod.refusal(None, decision, ["usr_a"], actor="usr_a")
        assert words in said, said
        if env == "staging":
            assert "production" not in said


# ── the pull request says the CORS BOSS put back ────────────────────────────────────────────────


def test_the_pr_lists_a_loosened_setting_put_back():
    rec = {"security_refused": [{"key": "routes.path=/v1/payments.cors.allow_origins",
                                 "old": ["https://dashboard.example"], "new": ["*"],
                                 "why": "a wildcard origin the input did not allow"}],
           "minimal_reverted": [{"line": 12, "before": "  - path: /v1/payments",
                                 "after": "  - path: \"/v1/payments\"", "why": "re-spelling"}]}
    said = input_fidelity.pr_section(rec)
    assert said.startswith("## Unrequested edits undone")
    assert "allow_origins" in said and "https://dashboard.example" in said and '"*"' in said
    assert "/v1/payments" in said
    only = input_fidelity.pr_section({"security_refused": rec["security_refused"]})
    assert "allow_origins" in only and "BOSS undid" not in only
    assert input_fidelity.pr_section({}) == ""


# ── a rejected config file's report names its open gaps ────────────────────────────────────────


def test_the_report_names_the_checkers_open_blocking_findings():
    validation = {"validator": {"id": "gwlint"}, "findings": [
        {"id": "V-01", "severity": "P0", "status": "open", "fix_kind": "human",
         "title": "No API keys inlined", "source": {"rule_id": "no-inlined-secrets"},
         "location": {"file": "config/tenants/t.yaml", "line": 25}},
        {"id": "V-02", "severity": "P1", "status": "fixed",
         "source": {"rule_id": "rate-limit-required"}},
        {"id": "V-03", "severity": "P2", "status": "open", "source": {"rule_id": "pii"}}]}
    rows = [{"step_id": "fix", "output": {"validation": validation}},
            {"step_id": "review", "output": json.dumps({"validation": validation})}]
    found = run_retrospective.open_check_findings(rows)
    assert len(found) == 1
    assert found[0]["severity"] == "blocker"
    assert "no-inlined-secrets" in found[0]["finding"] and "a person" in found[0]["finding"]
    assert run_retrospective.open_check_findings([{"output": {}}]) == []


# ── BOSS's request to the deployed target carries no session taint ──────────────────────────────


class _Rec:
    def __init__(self):
        self.rows = []
        self.n = 0

    def next_id(self):
        self.n += 1
        return f"E{self.n}"

    def add(self, cmd):
        self.rows.append(cmd)
        return cmd


def test_a_request_to_the_deployed_target_is_not_tainted_by_the_clone(tmp_path, monkeypatch):
    sbx = acc_session.AcceptanceSandbox.__new__(acc_session.AcceptanceSandbox)
    sbx.record = _Rec()
    sbx.egress = acc_session.LOOPBACK_TARGET
    sbx.target_hosts = ("gateway.internal",)
    sbx.tainted_by = "E1"
    sbx.runner = object()
    monkeypatch.setattr(acc_session.AcceptanceSandbox, "tree_dirty", lambda self: True)

    class _Resp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self, n):
            return b"ok"

    class _Opener:
        def open(self, req, timeout=None):
            return _Resp()
    import urllib.request

    monkeypatch.setattr(urllib.request, "build_opener", lambda *a: _Opener())
    cmd = sbx.http("GET", "http://gateway.internal:8080/healthz")
    assert cmd.status == 200 and cmd.tainted_by is None and cmd.tree_dirty is False


# ── the acceptance sandbox clones a local project's own repository ──────────────────────────────


def test_a_local_projects_acceptance_clones_its_bare_repository(tmp_path, monkeypatch):
    from boss_engine.services import local_repo, sandbox_identity

    bare = tmp_path / "repos" / "p1" / "app.git"
    bare.mkdir(parents=True)
    (bare / "HEAD").write_text("ref: refs/heads/main\n")
    monkeypatch.setattr(local_repo, "root", lambda settings=None: tmp_path / "repos")
    monkeypatch.setattr(acc_session, "fence_problem", lambda s: None)
    seen = {}

    class _Ident:
        sealed = True

        def workspace(self, prefix):
            seen["workspace"] = True
            raise RuntimeError("stop after the source was chosen")

    monkeypatch.setattr(sandbox_identity, "acquire", lambda *a, **k: _Ident())
    monkeypatch.setattr(sandbox_identity, "release", lambda *a, **k: None)
    owner = local_repo.owner_for("p1")
    with pytest.raises(RuntimeError, match="source was chosen"):
        acc_session.open_sandbox(object(), run_id="r", owner=owner, repo="app")
    assert seen.get("workspace"), "a local repository is cloned as a source, never from GitHub"


# ── an acceptance check that cannot run is retried once, then fails with its reason ────────────


def test_a_check_that_cannot_run_is_retried_once_then_fails(eng, proj):  # noqa: F811
    build_id = f"crun_nr_{uuid.uuid4().hex[:8]}"
    with eng.begin() as c:
        _seed_code_task(c, proj, build_id)
        wf = _acc_workflow(c, proj, {"run_id": build_id, "profile": "lean"})
        outcomes = []
        for _ in range(4):
            runner.tick(c, Ctx(eng), project_id=proj)
            st = _steps(c, wf["id"])["acc"]
            if st["status"] != "waiting":
                break
            acc_checks.finalize_check(c, st["output"]["acceptance_check_id"], record={
                "verdict": "not_run", "why": "MissingGitHubHost: no host",
                "counts": {"met": 0, "partial": 0, "missing": 0, "unjudged": 0}, "items": []})
            outcomes += [r.get("outcome") for r in runner.resume_awaited(
                c, project_id=proj, run_id=wf["id"], worker_id="w1", ctx=Ctx(eng))]
        st = _steps(c, wf["id"])["acc"]
        retries = c.execute(text("SELECT count(*) FROM events WHERE project_id = :p AND "
                                 "event_type = 'acceptance.retrying'"), {"p": proj}).scalar()
    assert outcomes.count("retrying") == 1, outcomes
    assert "failed" in outcomes and st["status"] == "failed"
    assert "MissingGitHubHost" in str(st.get("last_error") or "")
    assert retries == 1


def test_the_journey_is_a_release_gate_tier():
    repo = Path(__file__).resolve().parents[2]
    gate = (repo / "scripts" / "e2e-gate.sh").read_text()
    assert "onboarding_chain)" in gate and "gate/$TIER.py" in gate
    assert "--cap-add NET_ADMIN" in gate, "the Acceptance sandbox must be sealed as on an install"
    tiers = (repo / "docs" / "operations" / "TEST_TIERS.md").read_text()
    assert "scripts/e2e-gate.sh onboarding_chain" in tiers
