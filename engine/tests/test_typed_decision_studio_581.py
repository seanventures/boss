"""BOSSAPP-581 (JEV-0c): Typed-decision branch drafting, multi-outcome routing, and validation."""
from __future__ import annotations

from boss_engine.services import workflow_capabilities as caps
from boss_engine.services.workflow_drafting import _draft_prompt, _spec_from_steps
from boss_engine.services.workflow_samples import (
    TYPED_DECISION_BRANCH_SAMPLE,
    TYPED_DECISION_MULTI_BRANCH_SAMPLE,
)
from boss_engine.services.workflows import evaluate_expression, validate_workflow_spec


def _binary_route(**overrides):
    step = {
        "id": "route",
        "typed_decision": {
            "question": "Is this ticket a bug?",
            "options": {"bug": "A defect", "other": "Not a defect"},
            "min_confidence": 0.8,
        },
        "state": {"from_input": "ticket"},
        "true_value": "bug",
        "on_true": "fix",
        "on_false": "triage",
    }
    step.update(overrides)
    return step


def _binary_arms():
    return [
        {"id": "fix", "gate": {"question": "Approve the bug fix?"}},
        {"id": "triage", "gate": {"question": "Assign triage owner?"}},
    ]


def test_binary_typed_decision_drafts_valid_condition_branch_and_input_schema():
    spec = _spec_from_steps(
        [
            {"id": "intake", "agent": True, "instructions": "Summarise the ticket", "produces": ["summary"]},
            _binary_route(state={"from_step": "intake", "field": "summary"}),
            *_binary_arms(),
        ],
        {},
    )
    assert spec.get("ok") is not False, spec
    by_id = {s["id"]: s for s in spec["steps"]}
    assert by_id["intake"]["next"] == ["route"]
    assert by_id["route"]["next"] == ["route_branch"]
    assert by_id["route"]["binding"]["inputs"]["state"] == {"from_step": "intake", "field": "summary"}

    branch = by_id["route_branch"]
    assert branch["kind"] == "condition"
    assert branch["next"] == []
    assert branch["expression"] == {
        "path": "steps.route.output.answer",
        "op": "eq",
        "value": "bug",
    }
    assert (branch["on_true"], branch["on_false"]) == ("fix", "triage")
    assert by_id["fix"]["next"] == []
    assert by_id["triage"]["next"] == []

    validated = validate_workflow_spec(spec)
    decision_step = next(s for s in validated["steps"] if s["id"] == "route")
    assert caps.validate_step_fields(decision_step) == []

    # Runtime expression evaluation routes bug -> on_true, other -> on_false
    assert evaluate_expression(branch["expression"], {"steps": {"route": {"output": {"answer": "bug"}}}}) is True
    assert evaluate_expression(branch["expression"], {"steps": {"route": {"output": {"answer": "other"}}}}) is False


def test_multi_outcome_typed_decision_branches_and_confidence_guard():
    spec = _spec_from_steps(
        [
            {
                "id": "classify",
                "typed_decision": {
                    "question": "Which team owns this ticket?",
                    "options": {
                        "billing": "Payments and invoices",
                        "technical": "Bugs and outages",
                        "account": "Access and roles",
                    },
                    "min_confidence": 0.85,
                },
                "input": {"state": {"from_input": "ticket"}},
                "branches": {
                    "billing": "handle_billing",
                    "technical": "handle_tech",
                    "account": "handle_account",
                },
                "on_low_confidence": "human_triage",
            },
            {"id": "handle_billing", "gate": {"question": "Approve refund?"}},
            {"id": "handle_tech", "gate": {"question": "Approve hotfix?"}},
            {"id": "handle_account", "gate": {"question": "Approve seat update?"}},
            {"id": "human_triage", "gate": {"question": "Route manually?"}},
        ],
        {},
    )
    assert spec.get("ok") is not False, spec
    validated = validate_workflow_spec(spec)
    by_id = {s["id"]: s for s in validated["steps"]}

    assert by_id["classify"]["next"] == ["classify_confidence"]
    conf = by_id["classify_confidence"]
    assert conf["kind"] == "condition"
    assert conf["expression"] == {"path": "steps.classify.output.confident", "op": "truthy"}
    assert conf["on_true"] == "classify_branch"
    assert conf["on_false"] == "human_triage"

    b1 = by_id["classify_branch"]
    b2 = by_id["classify_branch_2"]
    assert b1["expression"] == {"path": "steps.classify.output.answer", "op": "eq", "value": "billing"}
    assert (b1["on_true"], b1["on_false"]) == ("handle_billing", "classify_branch_2")
    assert b2["expression"] == {"path": "steps.classify.output.answer", "op": "eq", "value": "technical"}
    assert (b2["on_true"], b2["on_false"]) == ("handle_tech", "handle_account")

    # None of the arms chain into each other
    for arm_id in ("handle_billing", "handle_tech", "handle_account", "human_triage"):
        assert by_id[arm_id]["next"] == []

    # Input schema automatically includes `ticket` from `input.state`
    assert "ticket" in spec["input_schema"]["properties"]


def test_multi_outcome_typed_decision_with_default_and_routes_alias():
    spec = _spec_from_steps(
        [
            {
                "id": "route_sev",
                "typed_decision": {
                    "question": "How severe is this incident?",
                    "options": {"sev1": "Outage", "sev2": "Degraded", "sev3": "Minor"},
                },
                "state": {"from_input": "alert"},
                "routes": {"sev1": "page_oncall"},
                "default": "log_ticket",
            },
            {"id": "page_oncall", "gate": {"question": "Acknowledge page?"}},
            {"id": "log_ticket", "gate": {"question": "Review ticket?"}},
        ],
        {},
    )
    assert spec.get("ok") is not False, spec
    validate_workflow_spec(spec)
    by_id = {s["id"]: s for s in spec["steps"]}
    cond = by_id["route_sev_branch"]
    assert cond["expression"] == {"path": "steps.route_sev.output.answer", "op": "eq", "value": "sev1"}
    assert (cond["on_true"], cond["on_false"]) == ("page_oncall", "log_ticket")


def test_typed_decision_refusals_catch_invalid_specs_early():
    # Empty question
    bad_q = _binary_route(typed_decision={"question": "   ", "options": {"bug": "A", "other": "B"}})
    res = _spec_from_steps([bad_q, *_binary_arms()], {})
    assert res["ok"] is False and "question" in res["error"]

    # Fewer than 2 options
    bad_opts = _binary_route(typed_decision={"question": "Bug?", "options": {"bug": "A"}})
    res = _spec_from_steps([bad_opts, *_binary_arms()], {})
    assert res["ok"] is False and "options" in res["error"]

    # Invalid min_confidence
    bad_conf = _binary_route(
        typed_decision={"question": "Bug?", "options": {"bug": "A", "other": "B"}, "min_confidence": 1.5}
    )
    res = _spec_from_steps([bad_conf, *_binary_arms()], {})
    assert res["ok"] is False and "min_confidence" in res["error"]

    # Missing option in multi-outcome branches without default
    bad_multi = {
        "id": "route",
        "typed_decision": {
            "question": "Category?",
            "options": {"a": "A", "b": "B", "c": "C"},
        },
        "state": {"from_input": "ticket"},
        "branches": {"a": "fix", "b": "triage"},
    }
    res = _spec_from_steps([bad_multi, *_binary_arms()], {})
    assert res["ok"] is False and "missing: c" in res["error"]

    # Unknown on_low_confidence target
    bad_low = _binary_route(on_low_confidence="ghost_step")
    res = _spec_from_steps([bad_low, *_binary_arms()], {})
    assert res["ok"] is False and "on_low_confidence" in res["error"]


def test_linear_drafts_remain_strictly_linear():
    spec = _spec_from_steps(
        [
            {"id": "step_one", "agent": True, "instructions": "Draft brief"},
            {"id": "step_two", "gate": {"question": "Approve brief?"}},
            {"id": "step_three", "wait_seconds": 60},
        ],
        {},
    )
    assert spec.get("ok") is not False, spec
    assert [s["kind"] for s in spec["steps"]] == ["capability", "decision", "timer"]
    assert spec["steps"][0]["next"] == ["step_two"]
    assert spec["steps"][1]["next"] == ["step_three"]
    assert spec["steps"][2]["next"] == []
    validate_workflow_spec(spec)


def test_both_typed_decision_samples_validate_and_prompt_teaches_branching():
    for sample in (TYPED_DECISION_BRANCH_SAMPLE, TYPED_DECISION_MULTI_BRANCH_SAMPLE):
        validated = validate_workflow_spec(sample)
        decisions = [
            s for s in validated["steps"]
            if isinstance((s.get("binding") or {}).get("typed_decision"), dict)
        ]
        assert len(decisions) == 1
        assert caps.validate_step_fields(decisions[0]) == []

    prompt = _draft_prompt("classify and route tickets", {"capabilities": [], "custom_steps": [], "agents": []})
    for token in ("typed_decision", "true_value", "on_true", "on_false", "branches", "on_low_confidence"):
        assert token in prompt
