"""A DEPLOY CARD SAYS WHERE IT SHIPS AND, AT TIER 3, WHY TWO PEOPLE (video 2, practice run 8).

The staging approval card of "Onboard a config file" said "(it changes production)"; the
production card said "Needs 2 approvers (not the requester)" and nothing about what made it tier
3. These hold:

  * the rule's words come from the card's own target: a staging deploy says staging, production
    or an unknown name keeps "it changes production";
  * every deploy gate names the environment its step ships to (the step's binding first);
  * a tier-3 card states its reason in this run's facts — what it does, where, which file and
    what the file declares about its data — beside the two-person rule.
"""
from __future__ import annotations

from pathlib import Path

from boss_engine.services import separation_of_duties as sod
from boss_engine.services import tier_reason, workflow_capability_runner as runner

REPO = Path(__file__).resolve().parents[2]
CORRECTED = (REPO / "examples" / "api-gateway-onboarding" / "partner" /
             "lumen-pay.corrected.yaml").read_text()


def _rule(**rec):
    return sod.card_rule({"recommendation": rec})["rule"]


def test_the_rule_names_the_environment_the_card_ships_to():
    assert _rule(capability="config_deploy", environment="staging") == (
        "Approved by someone other than the person who asked for it (it deploys to staging)")
    assert _rule(capability="promote_config", environment="production").endswith(
        "(it changes production)")
    # A name that does not say staging or development is read as production.
    assert _rule(capability="config_deploy", environment="eu-west").endswith(
        "(it changes production)")
    assert _rule(capability="config_deploy").endswith("(it changes production)")
    assert _rule(action="deploy_host", environment="staging").endswith("(it deploys to staging)")


def test_every_deploy_gate_names_its_steps_environment():
    for cap in ("config_deploy", "promote_config", "rollback_config", "deploy", "redeploy"):
        assert cap in runner.DEPLOY_ENV_CAPABILITIES
    staging = {"binding": {"inputs": {"environment": "staging"}}}
    prod = {"binding": {"inputs": {"environment": "production"}}}
    assert runner.deploy_environment(staging, {"environment": "production"}) == "staging"
    assert runner.deploy_environment(prod, {}) == "production"


def test_a_tier_3_card_says_what_makes_it_tier_3():
    decl = tier_reason.data_declarations(CORRECTED, "config/tenants/lumen-pay.yaml")
    # Key names only, never the values (PR #446 review).
    assert decl == ["data_classification", "pii_fields"]
    why = tier_reason.reason(tier=3, capability="promote_config", environment="production",
                             files=["config/tenants/lumen-pay.yaml"], declarations=decl)
    assert why == ("Tier 3: it promotes the configuration staging passed "
                   "(config/tenants/lumen-pay.yaml) to production, and the file declares "
                   "data_classification, pii_fields.")
    assert "pii;" not in why and "customer_email" not in why
    assert tier_reason.reason(tier=2, capability="config_deploy", environment="staging") == ""


def test_the_two_person_line_carries_the_reason(monkeypatch):
    from boss_engine.identity import approvals

    class _Point:
        def commit(self):
            pass

    class _Conn:
        def begin_nested(self):
            return _Point()

    monkeypatch.setattr(sod, "_org_of", lambda c, p: "org_1")
    monkeypatch.setattr(approvals, "waiver", lambda db, org: {"effective": False})
    monkeypatch.setattr(approvals, "recorded", lambda db, d: [])
    # A page's cards read their approvals in one batch (separation_of_duties.with_progress_many).
    monkeypatch.setattr(approvals, "recorded_many", lambda db, ids: {d: [] for d in ids})
    rec = {"capability": "promote_config", "environment": "production",
           "risk_reason": "Tier 3: it promotes the configuration staging passed to production."}
    card = {"id": "dec_1", "project_id": "p", "status": "pending", "risk_tier": 3,
            "recommendation": rec}
    got = sod.with_progress(_Conn(), sod.card_rule(card), card)
    assert got["progress_words"] == "Needs 2 approvers (not the requester)"
    assert got["why"] == rec["risk_reason"]
    # No reason recorded (a card raised before): no invented one.
    plain = {**card, "recommendation": {"capability": "promote_config"}}
    assert "why" not in sod.with_progress(_Conn(), sod.card_rule(plain), plain)


def test_the_gate_opener_records_the_reason():
    import inspect

    src = inspect.getsource(runner)
    assert "_tier_reason.for_gate(" in src and 'recommendation_extra["risk_reason"]' in src
