"""THE ONBOARDING CHAIN JUDGES THE CARDS A RUN RAISED FROM THE RECORD, never from what its poller
happened to catch pending (tests/e2e/gate/onboarding_chain.py).

`2.corrected.staging_card_says_staging` failed on the installed laptop right after an upgrade
(3 of 4 runs) with "no staging card was raised", while staging deployed and every other row
passed; in the merge gate it passed. The driver answers cards by polling for PENDING ones about
once a second, and the row looked for the staging card only among the cards the poller answered.
The staging gate card is one dev autonomy decides itself (autonomy_gate: a tier-2 config deploy
to a non-production environment), about half a second after it is written
(`_decide_after_commit`). On an idle machine the poller won that race; on a busy one it lost it,
and the card the run raised was never looked at. Instrumented run: the staging card was approved
by a person 0.26 s after it was written, the merge card by the Release manager 0.55 s after.

The class fix: every card a row reads comes from `cards_of_run` (the run's decisions read after
it ended), and the staging card's requester refusal is judged on the card itself when dev autonomy
decided it before anyone was asked.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

from boss_engine.services import autonomy_gate, autonomy_policy

GATE = Path(__file__).resolve().parents[2] / "tests" / "e2e" / "gate" / "onboarding_chain.py"


@pytest.fixture(scope="module")
def chain():
    spec = importlib.util.spec_from_file_location("onboarding_chain_under_test", GATE)
    module = importlib.util.module_from_spec(spec)
    saved = list(sys.path)
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path[:] = saved
    return module


STAGING_RULE = "Approved by someone other than the person who asked for it (it deploys to staging)"
STAGING_REFUSAL = ("Separation of duties: Seed Owner asked for this, so someone else approves it — "
                   "the person who requests a change that deploys to staging never also approves it.")


def _rows():
    return [
        {"id": "dec_merge", "question": "Approve code change: Lumen Pay tenant onboarding (change #2)",
         "status": "executed", "approved_by": "autonomy:dev:release_manager", "recommendation": {}},
        {"id": "dec_staging", "question": "Staging — Lumen Pay tenant onboarding",
         "status": "approved", "approved_by": "autonomy:dev:deployment_manager",
         "recommendation": {"capability": "config_deploy", "environment": "staging"}},
        {"id": "dec_prod", "question": "Production — Lumen Pay tenant onboarding",
         "status": "approved", "approved_by": "usr_admin",
         "recommendation": {"capability": "promote_config", "environment": "production"}},
        {"id": "dec_cs", "question": "Approve ProviderOps ChangeSet: Deploy config · production",
         "status": "withdrawn", "approved_by": None, "recommendation": {}},
    ]


def _fetch(did):
    return {"dec_staging": {"question": "Staging — Lumen Pay tenant onboarding",
                            "separation": {"rule": STAGING_RULE}}}.get(did, {})


def _answers():
    # What the poller caught: only the production card (dev autonomy decided staging first).
    return {"dec_prod": {"question": "Production — Lumen Pay tenant onboarding",
                         "env": "production", "card": {"separation": {"rule": "x"}},
                         "got": [("owner", 409, "refused"), ("admin", "ok", "approved")]}}


def test_the_staging_gate_card_is_one_dev_autonomy_decides_itself():
    """Why the poller can miss it: BOSS answers this card on its own, half a second later."""
    card = {"id": "dec_staging", "project_id": "p", "risk_tier": 2,
            "recommendation": {"capability": "config_deploy", "environment": "staging",
                               "workflow_run_id": "wfr_x", "step_id": "staging"}}
    found = autonomy_gate.route(None, card, policy=autonomy_policy.DEFAULT)
    assert found.acts, found


def test_a_card_dev_autonomy_decided_before_the_poller_saw_it_is_still_judged(chain):
    cards = chain.cards_of_run(_rows(), _answers(), _fetch)
    staging = chain.card_for(cards, "staging")
    assert staging["id"] == "dec_staging" and not staging["answered"]
    assert staging["card"]["separation"]["rule"] == STAGING_RULE
    said = chain.judge_staging_card(staging, lambda: STAGING_REFUSAL)
    assert "deploys to staging" in said and "autonomy:dev:deployment_manager" in said
    # The production card keeps what the poller did on it.
    assert chain.card_for(cards, "production")["got"][0] == ("owner", 409, "refused")


def test_the_refusal_on_a_card_nobody_was_asked_is_still_held_to_staging_words(chain):
    staging = chain.card_for(chain.cards_of_run(_rows(), {}, _fetch), "staging")
    with pytest.raises(chain.CheckFailed, match="says production"):
        chain.judge_staging_card(staging, lambda: "… the person who requests a production change …")
    with pytest.raises(chain.CheckFailed, match="could approve their own"):
        chain.judge_staging_card(staging, lambda: None)


def test_a_card_still_waiting_that_nobody_asked_fails(chain):
    rows = _rows()
    rows[1] = {**rows[1], "status": "pending", "approved_by": None}
    staging = chain.card_for(chain.cards_of_run(rows, {}, _fetch), "staging")
    with pytest.raises(chain.CheckFailed, match="never asked"):
        chain.judge_staging_card(staging, lambda: STAGING_REFUSAL)


def test_a_card_the_poller_answered_is_judged_on_the_apis_refusal(chain):
    answers = {"dec_staging": {"card": _fetch("dec_staging"),
                               "got": [("owner", 409, STAGING_REFUSAL), ("admin", "ok", "approved")]}}
    staging = chain.card_for(chain.cards_of_run(_rows(), answers, _fetch), "staging")
    assert "the requester refused" in chain.judge_staging_card(staging, lambda: None)
    answers["dec_staging"]["got"] = [("owner", "ok", "approved")]
    staging = chain.card_for(chain.cards_of_run(_rows(), answers, _fetch), "staging")
    with pytest.raises(chain.CheckFailed, match="not refused"):
        chain.judge_staging_card(staging, lambda: STAGING_REFUSAL)


def test_a_409_that_is_not_the_separation_refusal_is_judged_on_the_record(chain):
    """Dev autonomy decided the card between the poller's read and the requester's Approve: the
    API's 409 says the card is no longer pending, which is not a refusal of the requester."""
    answers = {"dec_staging": {"card": _fetch("dec_staging"),
                               "got": [("owner", 409, "Decision is not pending (approved)")]}}
    staging = chain.card_for(chain.cards_of_run(_rows(), answers, _fetch), "staging")
    with pytest.raises(chain.CheckFailed, match="could approve their own"):
        chain.judge_staging_card(staging, lambda: None)
    assert "would be refused" in chain.judge_staging_card(staging, lambda: STAGING_REFUSAL)


def test_a_withdrawn_card_is_no_ones_question_and_a_missing_one_says_so(chain):
    rows = [r for r in _rows() if r["id"] != "dec_staging"]
    rows.append({"id": "dec_old", "question": "Staging — x", "status": "withdrawn",
                 "approved_by": None, "recommendation": {"environment": "staging"}})
    with pytest.raises(chain.CheckFailed, match="no staging card was raised"):
        chain.card_for(chain.cards_of_run(rows, {}, _fetch), "staging")


def test_no_row_judges_only_the_cards_the_poller_answered(chain):
    """The class: a row that reads the poller's answers instead of the run's cards races dev
    autonomy again. Step 2's rows read `cards()`; `answers` only feeds `cards_of_run`."""
    source = GATE.read_text()
    assert 'f2["answers"]' not in source and "f2['answers']" not in source
    assert "f[\"cards\"] = self.run_cards(f)" in source
