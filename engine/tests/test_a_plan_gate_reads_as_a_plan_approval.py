"""A BUILD'S PLAN GATE READS AS A PLAN APPROVAL (video 2, laptop run 4, 2026-12-03).

The corrected Lumen Pay build stopped on a card titled "Resume the work", its plan behind
Details, and "Approved by someone other than the person who asked for it" with no word that one
approval was not enough. These hold, from the engine's side (the card's words are pinned in
apps/web/tests/approvals-three-plain-lines-per-card.test.tsx):

  * the card carries the task's name, the plan in one line and the build's tier with its reason
    (plan_card.fill), on a new card and on one raised before the rule;
  * on a two-person tier the card says who approved and how many more are needed.
"""
from __future__ import annotations

import inspect

from boss_engine.services import plan_card, separation_of_duties

#: The plan the laptop's build recorded (dec_d3003ac7…), as far as the summary reads it.
PLAN = (
    "Files to change:\n"
    "- `config/tenants/lumen-pay.yaml` — insert, at the tenant top level (same indentation as "
    "`tenant:`/`owner:`), immediately before the `routes:` key:\n"
    "  ```yaml\n  rate_limit:\n    rps: 50\n  ```\n"
    "Edge cases checked against the current file (none require further edits):\n"
    "- `cors-no-wildcard-with-credentials`: not a finding.\n")
QUESTION = ("Approve the technical plan for “Lumen Pay tenant onboarding (corrected)” "
            "before BOSS writes code?")


def test_the_plan_is_one_line_naming_what_it_changes():
    said = plan_card.plan_summary(PLAN)
    assert said.startswith("Changes config/tenants/lumen-pay.yaml — insert")
    assert "cors-no-wildcard" not in said and len(said) <= 140
    many = "Files to change:\n- `a/x.py` — add\n- `b/y.py` — edit\n- `c/z.ts` — edit\n- `d/w.go` — x"
    assert plan_card.plan_summary(many) == "Changes 4 files: a/x.py, b/y.py, c/z.ts …"
    assert plan_card.plan_summary("Add a retry to the worker. Then test it.") == \
        "Add a retry to the worker"
    assert plan_card.plan_summary("") == ""


def test_a_card_raised_before_the_rule_is_filled_at_display_time():
    old = {"action": "resume_code_task", "run_id": "crun_x", "plan": PLAN}
    filled = plan_card.fill(old, question=QUESTION)
    assert filled["title"] == "Lumen Pay tenant onboarding (corrected)"
    assert filled["plan_summary"].startswith("Changes config/tenants/lumen-pay.yaml")
    assert plan_card.fill({"action": "review_pull_request"}, question=QUESTION) == \
        {"action": "review_pull_request"}


def test_the_producer_adds_only_the_plan_fields():
    got = plan_card.extras(run_id="crun_x", title="Lumen Pay", question=QUESTION,
                           design={"plan": PLAN})
    assert set(got) == {"title", "plan_summary"} and got["title"] == "Lumen Pay"


def test_the_plan_card_still_asks_a_person():
    from boss_engine.services import autonomy_gate, decision_actions

    rule = autonomy_gate.rule_for({"recommendation": {"action": "resume_code_task"}})
    assert rule is not None
    assert "resume_code_task" in decision_actions.CARRIED_OUT_ON_APPROVAL
    # Tier 3: the two-person rule holds it for people, whatever its class.
    two = autonomy_gate._two_person_tier({"risk_tier": 3}, {"action": "resume_code_task"})
    assert two == 3


def test_the_risk_reason_comes_from_the_builds_own_record():
    got = plan_card.risk_words({"tier": 1, "rule_tier": 1, "by": "lineage",
                                "reason": "tier 1 by the rules: a bounded change to existing code"})
    assert got == {"tier": 1, "rule_tier": 1,
                   "reason": "tier 1 by the rules: a bounded change to existing code"}
    assert plan_card.risk_words(None) is None


def test_the_plan_gate_and_every_card_read_go_through_plan_card():
    from boss_engine.services import governed_code_task_service as gov

    src = inspect.getsource(gov._block_for_plan_approval)
    assert "_plan_card.extras(" in src and '"action": "resume_code_task"' in src
    import pathlib

    api = (pathlib.Path(__file__).resolve().parents[2] / "apps/api/app/main.py").read_text()
    body = api[api.index("def decision_card_from_row("):api.index("def _decision_form(")]
    assert "_plan_card.fill(" in body and "_separation.with_progress(" in body


def test_the_two_person_rule_says_who_approved_and_how_many_more(monkeypatch):
    words = separation_of_duties.progress_words
    assert words([], 2) == "Needs 2 approvers (not the requester)"
    assert words(["Paramaguru"], 2) == \
        "Approved by Paramaguru · needs 1 more approver (not the requester)"
    assert words(["A", "B"], 2) == "Approved by A and B"

    from boss_engine.identity import approvals

    class _Point:
        def commit(self):
            pass

    class _Conn:
        def begin_nested(self):
            return _Point()

    monkeypatch.setattr(separation_of_duties, "_org_of", lambda c, p: "org_1")
    monkeypatch.setattr(approvals, "waiver", lambda db, org: {"effective": False})
    monkeypatch.setattr(approvals, "recorded", lambda db, d: [{"display_name": "Paramaguru"}])
    # A page's cards read their approvals in one batch (separation_of_duties.with_progress_many).
    monkeypatch.setattr(approvals, "recorded_many",
                        lambda db, ids: {d: [{"display_name": "Paramaguru"}] for d in ids})
    rule = separation_of_duties.card_rule({"recommendation": {"action": "resume_code_task"}})
    card = {"id": "dec_1", "project_id": "p", "status": "pending", "risk_tier": 3}
    got = separation_of_duties.with_progress(_Conn(), rule, card)
    assert got["progress_words"] == \
        "Approved by Paramaguru · needs 1 more approver (not the requester)"
    # Not a two-person tier, already decided, or waived: the rule's own words.
    assert "progress_words" not in separation_of_duties.with_progress(
        _Conn(), rule, {**card, "risk_tier": 2})
    assert "progress_words" not in separation_of_duties.with_progress(
        _Conn(), rule, {**card, "status": "approved"})
    monkeypatch.setattr(approvals, "waiver", lambda db, org: {"effective": True})
    assert "progress_words" not in separation_of_duties.with_progress(_Conn(), rule, card)
