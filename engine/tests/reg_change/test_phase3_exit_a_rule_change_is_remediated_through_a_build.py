"""PHASE 3 EXIT (gap analysis + remediation): a synthetic rule change → a gap list → one gap
remediated through a BOSS build on the scripted engine → the chain obligation → gap → task →
PR → approval → evidence is queryable. (docs/packs/ROADMAP.md Phase 3; docs/packs/REG-CHANGE.md.)

Runs on the pipeline harness of test_the_pipeline_runs_end_to_end.py: the bench database, a local
GitHub on loopback with real bare repositories, and the scripted conformance engine in every
build seat — the build is BOSS's real governed pipeline (start_code_task → run_code_task: stages,
review panel, gates, the pull request and its merge card), with no model and no spend.

Stood in for, and only these: the Control Assessor's model (a deterministic judge answering with
``assessor.scripted_reply`` through the real run_verdict / spend-governor path); and the person who
merges on GitHub (the local GitHub merges the PR, and BOSS OBSERVES the merge through
``pr_merge.observe`` — the same door a person's merge on github.com comes through). The merge
card is approved through BOSS's own decision transition, as a person's Approve is.
"""
from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text

from boss_engine.services.reg_change import assessor as assessor_mod
from boss_engine.services.reg_change import evidence, gaps, remediation, synthetic

from ..test_the_pipeline_runs_end_to_end import OWNER, pipeline  # noqa: F401 - fixture by name

STARTER = "compliance-lead"
APPROVER = "compliance-approver"


class _ScriptedJudge:
    """The assessor's model seat on the scripted engine: deterministic, quoting the text."""

    engine = "scripted"

    def run_role(self, prompt, cwd, *, read_only=False, max_turns=None):
        return {"summary": assessor_mod.scripted_reply(prompt),
                "usage": {"model": "scripted-judge", "billing": "local"},
                "cost_usd_micros": 0}


@pytest.fixture()
def world(pipeline, monkeypatch):  # noqa: F811 - the harness fixture, by name
    monkeypatch.setattr(assessor_mod, "_role_agent",
                        lambda *_a, **_k: (_ScriptedJudge(), "scripted"))
    repo = f"pipe-ledger-{uuid.uuid4().hex[:6]}"
    pipeline.repos[repo] = pipeline.hub.seed(OWNER, repo, {"README.md": f"# {repo}\n"})
    # The ledger control is implemented in the repository this test really builds in.
    register = synthetic.register(repo_for={"CTL-RET-01": f"{OWNER}/{repo}"})
    return {"repo": repo, "register": register, "settings": pipeline.settings(repo)}


def _analyse(pipeline, world):  # noqa: F811
    with pipeline.engine.begin() as c:
        return gaps.run_analysis(c, world["settings"], pipeline.project, world["register"],
                                 from_version="2026.1", to_version="2026.2", actor=STARTER)


def _approve(pipeline, settings, decision_id):  # noqa: F811
    """A person approves the merge card, through BOSS's own decision transition."""
    from boss_engine.services.decisions import DecisionService

    with pipeline.engine.begin() as c:
        # The approver holds the role the default safety policy asks of the card's tier.
        c.execute(text(
            "INSERT INTO project_members (id, project_id, member_id, display_name, role_keys, "
            "permissions) VALUES (:i, :p, :a, 'Compliance approver', "
            "'[\"ceo\", \"cao\"]'::jsonb, '[\"decision_resolve\"]'::jsonb) "
            "ON CONFLICT DO NOTHING"),
            {"i": f"pm_{uuid.uuid4().hex[:12]}", "p": pipeline.project, "a": APPROVER})
        return DecisionService(settings).transition(c, decision_id, action="approve",
                                                    actor=APPROVER,
                                                    note="Meets SPR-2.3 as amended.")


def test_a_rule_change_is_remediated_through_a_build_and_the_chain_is_queryable(
        pipeline, world):  # noqa: F811
    # 1. THE SYNTHETIC RULE CHANGE → THE GAP LIST.
    analysis = _analyse(pipeline, world)
    assert analysis["reused"] is False
    outcomes = {(r["obligation_id"], r["control_id"]): r["outcome"]
                for r in analysis["results"]}
    assert outcomes == {("SPR-2.3", "CTL-RET-01"): "impacted",
                        ("SPR-3.4", "CTL-ACC-02"): "satisfied",
                        ("SPR-4.2", "CTL-PAY-01"): "impacted",
                        ("SPR-5.1", None): "missing",
                        ("SPR-6.0", "CTL-LEG-09"): "retired"}
    assert {g["obligation_id"] for g in analysis["gaps"]} == {"SPR-2.3", "SPR-4.2", "SPR-5.1"}
    # Deterministic: the same inputs are the same analysis, never re-judged.
    again = _analyse(pipeline, world)
    assert again["reused"] is True and again["id"] == analysis["id"]
    assert again["gap_list_digest"] == analysis["gap_list_digest"]

    # 2. ONE GAP → A GOVERNED BOSS BUILD on the affected repository, at its risk tier.
    gap = next(g for g in analysis["gaps"] if g["obligation_id"] == "SPR-2.3")
    assert gap["repo"] == f"{OWNER}/{world['repo']}" and gap["risk_tier"] == 2
    pipeline._engine_env("")
    with pipeline.engine.begin() as c:
        started = remediation.remediate(
            c, world["settings"], pipeline.jobs(world["repo"]), pipeline.project, gap["id"],
            actor=STARTER, test_commands=["npm test"], base_branch="main", profile="balanced",
            build_options={"model_config": {"default": "scripted"}, "open_pr": True,
                           "allow_duplicate": True})
    run_id = started["run_id"]
    assert started["repository"] == f"{OWNER}/{world['repo']}"
    # Linked both ways before a line is written: gap → task and task → gap.
    with pipeline.engine.begin() as c:
        run = dict(c.execute(text("SELECT spec, finalize_ctx FROM code_task_runs WHERE id = :i"),
                             {"i": run_id}).mappings().one())
        assert gaps.get_result(c, pipeline.project, gap["id"])["code_task_run_id"] == run_id
    assert run["finalize_ctx"]["reg_change"]["gap_id"] == gap["id"]
    assert run["finalize_ctx"]["reg_change"]["obligation_id"] == "SPR-2.3"
    assert "SPR-2.3" in run["spec"]["instructions"]
    # A second press is the same build, not another one.
    with pipeline.engine.begin() as c:
        assert remediation.remediate(c, world["settings"], pipeline.jobs(world["repo"]),
                                     pipeline.project, gap["id"], actor=STARTER)["run_id"] == run_id

    error = pipeline.run(run_id, world["repo"])
    built = pipeline.result(run_id)["run"]
    assert error is None, error
    assert built["status"] == "completed", (built["status"], built.get("error"))
    assert built["pull_request_url"] and built["decision_id"], "the build opened no PR/merge card"

    # 3. APPROVAL, then the merge — observed from GitHub, as a person's merge would be.
    _approve(pipeline, world["settings"], built["decision_id"])
    status, merged = pipeline.hub.api.handle(
        "PUT", f"/repos/{OWNER}/{world['repo']}/pulls/{built['pull_request_number']}/merge",
        "", {"commit_title": "Remediate SPR-2.3"})
    assert status == 200 and merged["merged"], merged
    from boss_engine.services import pr_merge

    class _GitHubReader:   # GitHub's own answer about the pull request (the local GitHub's)
        def pull_request(self, number):
            return pipeline.hub.api.handle(
                "GET", f"/repos/{OWNER}/{world['repo']}/pulls/{number}", "", None)[1]

    with pipeline.engine.begin() as c:
        observed = pr_merge.observe(c, world["settings"], pipeline.project, run_id,
                                    reader=_GitHubReader())
    assert observed["state"] == "merged", observed

    # 4. THE CHAIN IS QUERYABLE: obligation → gap → task → PR → approval → evidence.
    with pipeline.engine.begin() as c:
        by_obligation = evidence.chain(c, pipeline.project, obligation_id="SPR-2.3")["links"]
        by_run = evidence.chain(c, pipeline.project, run_id=run_id)["links"]
        assert evidence.sync(c, pipeline.project) == []      # the merge hook already recorded it
    link = next(li for li in by_obligation if li["gap"]["id"] == gap["id"])
    assert by_run[0]["gap"]["id"] == gap["id"]
    assert link["obligation"]["id"] == "SPR-2.3" and link["obligation"]["version"] == "2026.2"
    assert "7 years" in link["obligation"]["text"]
    assert link["gap"]["status"] == "remediated" and link["gap"]["outcome"] == "impacted"
    assert link["task"]["run_id"] == run_id and link["task"]["status"] == "completed"
    assert link["pull_request"]["url"] == built["pull_request_url"]
    assert link["pull_request"]["merged"] is True
    assert link["approval"]["decision_id"] == built["decision_id"]
    assert link["approval"]["approved_by"] == APPROVER
    [sealed] = link["evidence"]
    assert sealed["verified"] is True
    record = sealed["record"]
    assert record["obligation_id"] == "SPR-2.3" and record["run_id"] == run_id
    assert record["change"]["pull_request_url"] == built["pull_request_url"]
    assert record["change"]["merged_sha"] == observed["sha"]
    assert record["tests"]["commands"] == ["npm test"]
    assert record["tests"]["passed"] is True
    assert record["approval"]["approved_by"] == APPROVER
    with pipeline.engine.begin() as c:
        kinds = [r[0] for r in c.execute(text(
            "SELECT event_type FROM events WHERE project_id = :p AND event_type LIKE 'reg_change.%' "
            "ORDER BY created_at, id"), {"p": pipeline.project})]
    assert kinds == ["reg_change.gap_list_computed", "reg_change.remediation_started",
                     "reg_change.evidence_linked"]
    # ...and the attestation/report stream reads the same chain in its own record shapes.
    shown = evidence.gap_record(link["gap"], [sealed["id"]])
    assert (shown["kind"], shown["status"], shown["remediation_build"]) == \
        ("impacted", "remediated", run_id)
    proof = evidence.evidence_record(sealed)
    assert proof["uri"] == built["pull_request_url"] and proof["obligation_ids"] == ("SPR-2.3",)
