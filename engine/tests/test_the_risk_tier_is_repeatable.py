"""THE SAME INPUT GETS THE SAME RISK TIER (video 2, laptop run 4, 2026-12-03).

`model_risk_tier` rated the corrected Lumen Pay config-only remediation tier 3 (`sensitive: yes`,
no reason, no sensitive word in the task) — the same words had been tier 1 three times before.
Tier 3 brought a plan gate and the two-person rule, and the demo stalled. These hold:

  * the rule tier is the floor: the model may raise it only with a quote from the task (a path,
    a file, a sensitive word that is really there); an unexplained raise is ignored and recorded;
  * the same input gives the same tier however the model's answers vary;
  * a genuinely sensitive change keeps its rule tier whatever the model says;
  * the build's decision records the tier and its reason, and a later build of the same words
    reuses the first answer (one input, one tier).
"""
from __future__ import annotations

import itertools

from sqlalchemy import text

from boss_engine.services import risk_decision
from boss_engine.services.pipeline_profiles import (
    PROFILES, infer_risk_tier, model_risk_tier, raise_evidence, risk_context, sensitive_markers_in,
)
from boss_engine.services.typed_decisions import Decision, DecisionBatch

from ._ambient_support import eng, project  # noqa: F401

#: The corrected file's build, as the laptop recorded it (crun_5fbab0e0…): its own words only.
CONFIG_ONLY = {
    "title": "Lumen Pay tenant onboarding (corrected)",
    "repo": "northgate-gateway",
    "instructions": (
        "Fix the file this run started from so the repository's own checkers pass. Keep it a "
        "minimal edit of that file: change only what a finding asks for, add nothing it does "
        "not, and leave a finding the repository's rules say a person must decide for that "
        "person.\n\nDEPLOYABILITY (required for any network service): bind the host from the "
        "HOST env var."),
    "remediate": {"input": "config/tenants/lumen-pay.yaml",
                  "output": "config/tenants/lumen-pay.yaml"},
}


class _Varying:
    """A model whose answers change on every call, as the real one's did."""

    def __init__(self, answers):
        self._answers = itertools.cycle(answers)
        self.calls = 0

    def __call__(self, _settings):
        return self

    def decide(self, context, questions):
        self.calls += 1
        tier, sensitive, reason = next(self._answers)
        return DecisionBatch({"tier": Decision(tier, 0.9, reason),
                              "sensitive": Decision(sensitive, 0.9, reason)}, "fake", "fake", 0)


UNEXPLAINED = [("3", "yes", ""), ("1", "no", ""), ("2", "no", "it is a big change"),
               ("3", "yes", "it touches `payment` data"),     # a word that is not in the task
               ("0", "no", "trivial"), ("3", "yes", "sensitive configuration")]


def test_a_config_only_remediation_with_no_sensitive_match_stays_at_its_rule_tier():
    assert sensitive_markers_in(CONFIG_ONLY) == []
    for name in ("balanced", "lean", "strict"):
        profile = PROFILES[name]
        rule = infer_risk_tier(CONFIG_ONLY, profile)
        model = _Varying(UNEXPLAINED)
        tiers = {model_risk_tier(CONFIG_ONLY, profile, model)["tier"]
                 for _ in range(len(UNEXPLAINED) * 2)}
        assert tiers == {rule}, (name, tiers)
    assert infer_risk_tier(CONFIG_ONLY, PROFILES["balanced"]) < 3


def test_an_unexplained_raise_is_ignored_and_recorded_as_ignored():
    got = model_risk_tier(CONFIG_ONLY, PROFILES["balanced"], _Varying([("3", "yes", "")]))
    assert got["tier"] == got["rule_tier"] < 3
    assert got["ignored_raise"]["wanted"] == 3
    assert got["reason"].startswith(f"tier {got['rule_tier']} by the rules")


def test_a_raise_that_quotes_the_task_is_kept_with_its_reason():
    spec = {"title": "Add a retry to the payout worker",
            "instructions": "Retry a failed call in services/payout/worker.py, existing code."}
    profile = PROFILES["balanced"]
    rule = infer_risk_tier(spec, profile)
    said = "it changes `services/payout/worker.py`, which moves money"
    got = model_risk_tier(spec, profile, _Varying([("3", "yes", said)]))
    assert raise_evidence(said, risk_context(spec)) == "services/payout/worker.py"
    assert got["tier"] == 3 > rule and "services/payout/worker.py" in got["reason"]
    # The recorded answers re-derive the same tier (a retry, a later build of the same words).
    assert model_risk_tier(spec, profile, None, answers=got["answers"])["tier"] == 3


def test_a_sensitive_change_keeps_its_tier_whatever_the_model_says():
    for spec in ({"title": "Rotate the stripe secret"},
                 {"title": "Deploy the gateway to production"},
                 {"title": "Change the login session timeout"}):
        rule = infer_risk_tier(spec, PROFILES["balanced"])
        assert rule >= 2
        for answer in (("0", "no", "just a config tweak"), ("1", "no", "")):
            assert model_risk_tier(spec, PROFILES["balanced"], _Varying([answer]))["tier"] == rule


def test_the_build_records_its_tier_and_reason_and_the_same_words_get_the_same_tier(
        eng, project):  # noqa: F811
    def run():
        rid = f"crun_rr_{__import__('uuid').uuid4().hex[:12]}"
        with eng.begin() as c:
            c.execute(text(
                "INSERT INTO code_task_runs (id, project_id, status, phase, title, spec, "
                "finalize_ctx) VALUES (:id, :p, 'running', 'queued', 't', '{}'::jsonb, "
                "'{}'::jsonb)"), {"id": rid, "p": project})
        return rid

    first = run()
    tiers = [risk_decision.decide(eng, None, project_id=project, run_id=first, spec=CONFIG_ONLY,
                                  profile=PROFILES["balanced"], fctx={},
                                  decider_factory=_Varying([("1", "no", "")]))]
    with eng.connect() as c:
        rec = risk_decision.recorded(c, first)
    assert rec["tier"] == tiers[0] and rec["reason"].startswith("tier ") and rec["rule_tier"] == tiers[0]
    # Unrelated builds (no lineage) asking the same words: the first answer, not a new one.
    later = _Varying([("3", "yes", "it is sensitive")])
    for _ in range(3):
        rid = run()
        tiers.append(risk_decision.decide(eng, None, project_id=project, run_id=rid,
                                          spec=CONFIG_ONLY, profile=PROFILES["balanced"],
                                          fctx={}, decider_factory=later))
    assert len(set(tiers)) == 1 and later.calls == 0


def test_a_webhook_signature_task_is_raised_to_tier_3_when_the_model_says_so():
    spec = {"title": "Check the partner callback before handling it",
            "instructions": "Reject a callback whose X-Partner-Sig header does not match the body."}
    profile = PROFILES["balanced"]
    rule = infer_risk_tier(spec, profile)
    assert rule < 3 and sensitive_markers_in(spec) == []
    # A listed word (webhook / signature / verify, singular or plural) in a quote from the task.
    word = {**spec, "instructions": "Verify webhook signatures on every partner callback."}
    got = model_risk_tier(word, profile, _Varying([("3", "yes", "it adds `webhook signatures`")]))
    assert got["tier"] == 3 and "webhook signatures" in got["reason"]
    # No listed word: an exact phrase of the task plus the sensitive category it names.
    said = "`does not match the body` is webhook signature verification, an authentication check"
    got = model_risk_tier(spec, profile, _Varying([("3", "yes", said)]))
    assert got["tier"] == 3 and "does not match the body" in got["reason"]
    # The same quote with no category named is still not a reason.
    bare = model_risk_tier(spec, profile, _Varying([("3", "yes", "`does not match the body`")]))
    assert bare["tier"] == rule and bare["ignored_raise"]
