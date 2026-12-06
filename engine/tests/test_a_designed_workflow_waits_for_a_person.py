"""A WORKFLOW BOSS DESIGNED JOINS THE LIBRARY ONLY WHEN A PERSON APPROVES IT (BOSSAPP-1572, T9;
docs/design/DYNAMIC_WORKFLOW_DESIGN.md §3.3, §4.1, §6.2).

Pure and static: no database. The Postgres half (raise, approve once, edit, reject, provenance)
is test_a_designed_workflow_is_approved_into_the_library.py.

Pinned here:

* the card's buttons and autonomy class: Approve to library (carried out), Reject (needs a
  reason), and it WAITS in every environment — dev autonomy and a setting never answer it;
* only a person approves: an agent, a role, a job, BOSS, a policy, dev autonomy and anything
  inside an agent's run are refused, at the approval itself;
* THE ENFORCING RULE: a designed workflow is published only through
  `workflow_design.publish_approved_draft`, which needs an approving decision — no other code
  passes `approved_draft=True` to `publish_version`;
* an edit may never drop a gate the meeting's draft had, and what it changed is recorded;
* the API's bodies carry no actor.
"""
from __future__ import annotations

import ast
import inspect
from pathlib import Path

import pytest

from boss_engine.services import (autonomy_gate, decision_actions, workflow_design,
                                  workflow_design_review as review, workflow_guardrails as guard)

ROOT = Path(__file__).resolve().parents[2]
CARD = {"status": "pending", "project_id": "p", "risk_tier": 2,
        "recommendation": {"action": review.ACTION, "draft_id": "wdd_1", "name": "Loan pipeline",
                           "explicit_stop": review.WHY_A_PERSON,
                           "why_a_person": review.WHY_A_PERSON, "fallback": "data_migration"}}


# ── the card ────────────────────────────────────────────────────────────────────────────────

def test_the_card_offers_approve_to_library_and_a_reject_that_says_why():
    offered = decision_actions.allowed_actions(CARD)
    by = {a["action"]: a for a in offered}
    assert [a["action"] for a in offered] == ["approve", "reject", "delegate"]
    assert by["approve"]["label"] == "Approve to library"
    assert "starts nothing" not in by["approve"]["effect"]
    assert by["reject"]["needs"] == "note" and "data_migration" in by["reject"]["effect"]
    assert decision_actions.carries_out_on_approval(CARD)
    assert review.ACTION in decision_actions.CARRIED_OUT_ON_APPROVAL
    # Request changes is not offered: nothing reads it for this card.
    assert review.ACTION not in decision_actions.REVISE_CONSUMED


def test_the_card_waits_for_a_person_in_every_environment():
    rule = autonomy_gate.rule_for(CARD)
    assert rule is not None and rule.cls == autonomy_gate.EXPLICIT_STOP
    assert rule.cls in autonomy_gate.ALLOWED_DEV_WAITS
    assert rule.cls not in autonomy_gate.ACTS_IN_DEV
    # The card itself says why it stops, so `route` asks before it reads any policy.
    assert autonomy_gate._explicit_stop(review.ACTION, CARD["recommendation"])  # noqa: SLF001


def test_the_card_names_its_subject_in_words():
    from boss_engine.services import decision_words

    assert decision_words.card_problems({**CARD, "question": "New workflow: Loan pipeline"}) == []


# ── only a person ───────────────────────────────────────────────────────────────────────────

class _NoDb:
    """A connection the person check may not need: its agent lookup is patched below."""

    def begin_nested(self):
        import contextlib

        return contextlib.nullcontext()


@pytest.fixture()
def agents(monkeypatch):
    from boss_engine.services import architecture_docs

    names = {"pm", "chief_architect"}
    monkeypatch.setattr(architecture_docs, "_is_agent", lambda _c, _p, who: who in names)
    return names


@pytest.mark.parametrize("who", ["agent:pm", "agent_pm", "role:pm", "pm", "chief_architect",
                                 "boss", "system", "worker", "job_7", "svc_bot", "sa_ci", "",
                                 "autonomy:dev:product_manager", "autonomy:full_auto"])
def test_an_agent_a_job_boss_or_a_policy_never_approves(agents, who):
    with pytest.raises(review.NotAPerson):
        review.require_a_person(_NoDb(), CARD, who)


def test_a_policy_answering_is_refused_whatever_name_it_uses(agents):
    with pytest.raises(review.NotAPerson):
        review.require_a_person(_NoDb(), CARD, "ceo", system_policy=True)


def test_a_person_inside_an_agents_run_is_refused(agents, monkeypatch):
    from types import SimpleNamespace

    from boss_engine.identity import lineage

    monkeypatch.setattr(lineage, "current", lambda: SimpleNamespace(run_id="wfr_1", chain=()))
    with pytest.raises(review.NotAPerson):
        review.require_a_person(_NoDb(), CARD, "ceo")


def test_boss_background_work_is_refused_whatever_name_it_carries(agents, monkeypatch):
    """A job runs as lineage.SYSTEM_ACTING: no run id, no chain, but never a person."""
    from boss_engine.identity import lineage

    monkeypatch.setattr(lineage, "current", lambda: lineage.SYSTEM_ACTING)
    with pytest.raises(review.NotAPerson):
        review.require_a_person(_NoDb(), CARD, "ceo")


def test_an_unreadable_agent_check_refuses_rather_than_assumes_a_person(monkeypatch):
    from boss_engine.services import architecture_docs

    def broken(*_a):
        raise RuntimeError("roles table unreadable")

    monkeypatch.setattr(architecture_docs, "_is_agent", broken)
    with pytest.raises(review.NotAPerson):
        review.require_a_person(_NoDb(), CARD, "ceo")


def test_a_setting_and_a_delegate_key_never_approve_it():
    from boss_engine.identity import approval_delegations

    assert review.ACTION in autonomy_gate.SETTING_NEVER_APPROVES
    limit = approval_delegations.hard_limit(None, CARD)
    assert limit is not None and limit[0] == "governance_never_delegated"


def test_a_person_may_and_other_cards_are_not_judged(agents):
    review.require_a_person(_NoDb(), CARD, "ceo")
    review.require_a_person(_NoDb(), {"recommendation": {"action": "decide"}}, "agent:pm")


def test_the_approval_refuses_before_anything_is_recorded():
    """DecisionService.transition runs the person check inside `if action == "approve"` and
    BEFORE the UPDATE that records the approval."""
    from boss_engine.services import decisions

    source = inspect.getsource(decisions.DecisionService.transition)
    check = source.index("_designed_by_person(connection, row, actor")
    recorded = source.index("SET status = 'approved'")
    assert check < recorded


# ── the one door ────────────────────────────────────────────────────────────────────────────

def test_publish_approved_draft_needs_an_approving_decision():
    params = inspect.signature(workflow_design.publish_approved_draft).parameters
    assert params["decision_id"].kind is inspect.Parameter.KEYWORD_ONLY
    assert params["decision_id"].default is inspect.Parameter.empty
    source = inspect.getsource(workflow_design.publish_approved_draft)
    assert "require_approver(" in source
    assert "decision[\"status\"] != \"approved\"" in source
    assert "approved_by" in source and "review.ACTION" in source


def _calls_with_approved_draft():
    found = []
    for base in ("engine/boss_engine", "apps/api/app", "apps/worker"):
        root = ROOT / base
        if not root.exists():
            continue
        for path in root.rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            parents = {c: p for p in ast.walk(tree) for c in ast.iter_child_nodes(p)}
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                if not any(kw.arg == "approved_draft" and not (
                        isinstance(kw.value, ast.Constant) and kw.value.value is False)
                        for kw in node.keywords):
                    continue
                owner = node
                while owner in parents and not isinstance(owner, ast.FunctionDef):
                    owner = parents[owner]
                found.append((str(path.relative_to(ROOT)),
                              getattr(owner, "name", "<module>")))
    return found


def test_only_the_approval_door_publishes_a_designed_workflow():
    """THE ENFORCING TEST (design §6.2, T9): `publish_version(approved_draft=True)` — the only
    way past the draft refusal — is called from `publish_approved_draft` and nowhere else, so
    nothing designed is published without a person's approving decision."""
    assert _calls_with_approved_draft() == [
        ("engine/boss_engine/services/workflow_design.py", "publish_approved_draft")]


def test_the_only_caller_of_the_door_is_the_cards_approval():
    callers = []
    for base in ("engine/boss_engine", "apps/api/app", "apps/worker"):
        for path in (ROOT / base).rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            if "publish_approved_draft(" in text:
                callers.append(str(path.relative_to(ROOT)))
    assert sorted(callers) == ["engine/boss_engine/services/workflow_design.py",
                               "engine/boss_engine/services/workflow_design_review.py"]
    assert "publish_approved_draft(" in inspect.getsource(review.on_approved)


# ── an edit before approving ────────────────────────────────────────────────────────────────

def _step(sid, cap=None, *, kind="capability", approval=None, nxt=()):
    step = {"id": sid, "kind": kind, "next": list(nxt),
            "binding": {"capability": cap, "inputs": {}} if cap else {}}
    if approval:
        step["approval"] = approval
    return step


REVIEWED = {"steps": [
    _step("research", "research", nxt=["spec_review"]),
    _step("spec_review", "spec_review", nxt=["build"]),
    _step("build", "build", nxt=["acceptance"]),
    _step("acceptance", "acceptance", nxt=["deploy"]),
    _step("deploy", "deploy", approval={"mode": "manual", "approver_role": "release_manager"}),
]}


def _gates_dropped(edited):
    return guard.removed_gate_problems(
        guard.base_gates(REVIEWED), {s["id"]: s for s in edited["steps"]},
        who="your edit", base="the draft the meeting agreed")


def test_an_edit_that_adds_or_rewords_keeps_every_gate():
    edited = {"steps": [*REVIEWED["steps"][:4],
                        _step("document", "document", nxt=["deploy"]), REVIEWED["steps"][4]]}
    assert _gates_dropped(edited) == []


@pytest.mark.parametrize("change", ["drop_review", "deploy_auto", "other_approver",
                                    "follows_policy", "drop_deploy"])
def test_an_edit_that_drops_a_gate_is_refused(change):
    import copy

    edited = copy.deepcopy(REVIEWED)
    by = {s["id"]: s for s in edited["steps"]}
    if change == "drop_review":
        edited["steps"] = [s for s in edited["steps"] if s["id"] != "spec_review"]
    elif change == "deploy_auto":
        by["deploy"]["approval"]["mode"] = "auto"
    elif change == "other_approver":
        by["deploy"]["approval"]["approver_role"] = "software_engineer"
    elif change == "follows_policy":
        by["deploy"]["approval"]["follows_policy"] = True
    else:
        edited["steps"] = [s for s in edited["steps"] if s["id"] != "deploy"]
    problems = _gates_dropped(edited)
    assert problems and all("your edit removes" in p["detail"].lower() for p in problems)
    assert all("the draft the meeting agreed" in p["detail"] for p in problems)


def test_an_edit_that_drops_separation_of_duties_is_refused():
    """A gate answered by somebody other than whoever approved an earlier gate stays so."""
    import copy

    reviewed = copy.deepcopy(REVIEWED)
    deploy = reviewed["steps"][4]
    deploy["approval"]["distinct_from"] = ["spec_review"]
    gates = guard.base_gates(reviewed)
    assert [g.get("distinct_from") for g in gates if g["id"] == "deploy"] == [["spec_review"]]
    # Without distinct_from, the gate's record is what it always was (forks' markers unchanged).
    assert all("distinct_from" not in g for g in guard.base_gates(REVIEWED))
    for dropped in ({}, {"distinct_from": []}, {"distinct_from": ["research"]}):
        edited = copy.deepcopy(reviewed)
        approval = edited["steps"][4]["approval"]
        approval.pop("distinct_from")
        approval.update(dropped)
        problems = guard.removed_gate_problems(
            gates, {s["id"]: s for s in edited["steps"]}, who="your edit", base="the draft")
        assert problems and problems[0]["step_id"] == "deploy", dropped
    kept = copy.deepcopy(reviewed)
    kept["steps"][4]["approval"]["distinct_from"] = ["spec_review", "research"]
    assert guard.removed_gate_problems(
        gates, {s["id"]: s for s in kept["steps"]}, who="your edit", base="the draft") == []


def test_the_fork_superset_words_are_unchanged():
    """The superset rule moved into `removed_gate_problems`; a fork still says it the same way."""
    problems = guard.removed_gate_problems(
        guard.base_gates(REVIEWED), {}, who="the fork", base="minor_feature")
    assert problems[0]["detail"] == "The fork removes the spec_review gate from minor_feature."


def test_what_an_edit_changed_is_recorded():
    import copy

    edited = copy.deepcopy(REVIEWED)
    edited["steps"].insert(4, _step("document", "document", nxt=["deploy"]))
    edited["steps"][0]["binding"]["inputs"] = {"topic": "loans"}
    edited["steps"][1], edited["steps"][2] = edited["steps"][2], edited["steps"][1]
    diff = review.edit_diff(REVIEWED, edited)
    assert diff["added"] == ["document"] and diff["removed"] == []
    assert "research" in diff["changed"] and diff["reordered"]
    assert diff["reviewed_hash"] != diff["published_hash"]
    same = review.edit_diff(REVIEWED, copy.deepcopy(REVIEWED))
    assert same["reviewed_hash"] == same["published_hash"] and not same["changed"]


def test_the_marker_never_counts_as_a_change():
    marked = guard.mark(dict(REVIEWED), origin="designed", risk=["auth"])
    diff = review.edit_diff(marked, dict(REVIEWED))
    assert diff["reviewed_hash"] == diff["published_hash"]


# ── the API's bodies ────────────────────────────────────────────────────────────────────────

def test_the_api_bodies_carry_no_actor():
    from pydantic import ValidationError

    from apps.api.app.routers.workflow_design_review import DesignApproveBody, DesignRejectBody

    for model in (DesignApproveBody, DesignRejectBody):
        assert "actor" not in model.model_fields
    with pytest.raises(ValidationError):
        DesignApproveBody(project_id="p", actor="ceo")
    with pytest.raises(ValidationError):
        DesignRejectBody(project_id="p", reason="no", actor="ceo")
    with pytest.raises(ValidationError):
        DesignRejectBody(project_id="p", reason="")
