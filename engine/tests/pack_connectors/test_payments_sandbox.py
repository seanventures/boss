"""The payments sandbox (G12, Phase 4): the rail every pack payout and credit goes through.
Idempotency never pays twice, the sandbox declines are deterministic, and a payout only moves
submitted -> settled | returned."""
from __future__ import annotations

import pytest

from boss_engine.connectors.packs import OperationFailed, create_connector


def _rail(**config):
    return create_connector("mock_payments_sandbox", config or None, seed=3)


def _pay(rail, key="k1", account="ZZ00123400001111", amount=125_000, **over):
    args = dict(idempotency_key=key, payee_name="Avery Testerman", payee_account=account,
                amount_minor=amount, currency="USD", reference="CLM-1", requested_at="2025-04-01")
    args.update(over)
    return rail.call("create_payout", **args)


def test_a_payout_is_submitted_then_settles():
    rail = _rail()
    payout = _pay(rail)
    assert payout["status"] == "submitted" and payout["decline_reason"] is None
    settled = rail.call("settle_payout", payout_id=payout["id"], settled_at="2025-04-02")
    assert settled["status"] == "settled" and settled["settled_at"] == "2025-04-02"
    with pytest.raises(OperationFailed) as caught:
        rail.call("return_payout", payout_id=payout["id"], returned_at="2025-04-03")
    assert caught.value.code == "invalid_transition"


def test_the_same_idempotency_key_never_pays_twice():
    rail = _rail()
    first = _pay(rail)
    again = _pay(rail)
    assert again["id"] == first["id"]
    assert len(rail.call("list_payouts")) == 1
    with pytest.raises(OperationFailed) as caught:
        _pay(rail, amount=999)
    assert caught.value.code == "conflict"
    assert len(rail.call("list_payouts")) == 1


@pytest.mark.parametrize("account, reason", [
    ("ZZ00123400000002", "account_closed"),
    ("ZZ00123400000003", "payee_verification_failed"),
])
def test_sandbox_accounts_decline_deterministically(account, reason):
    payout = _pay(_rail(), account=account)
    assert payout["status"] == "declined" and payout["decline_reason"] == reason


def test_the_rail_limit_declines_and_is_configurable():
    assert _pay(_rail(), amount=250_000_001)["decline_reason"] == "over_rail_limit"
    assert _pay(_rail(), key="k2", amount=250_000_000)["status"] == "submitted"
    assert _pay(_rail(max_single_payout_minor=100), amount=101)["status"] == "declined"


@pytest.mark.parametrize("bad", [0, -5, 10.5, "100", True])
def test_amounts_are_positive_whole_minor_units(bad):
    with pytest.raises(OperationFailed) as caught:
        _pay(_rail(), amount=bad)
    assert caught.value.code == "bad_request"


def test_two_rails_on_one_seed_stay_independent():
    a, b = _rail(), _rail()
    _pay(a)
    assert b.call("list_payouts") == []
