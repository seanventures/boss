"""The payments sandbox (G12): a credit is idempotent by key, a reused key with a different
request is a conflict (never a second movement), a payment reverses at most once, and every
payment says it is a sandbox payment. Packs that move money (disputes, claims) rely on exactly
these guarantees."""
from __future__ import annotations

import pytest

from boss_engine.connectors.packs import OperationFailed, create_connector


@pytest.fixture()
def rail():
    return create_connector("mock_payments_sandbox", seed=3)


def _account(rail):
    return rail.dataset.accounts[0]


def _credit(rail, key="k1", amount=1200, kind="provisional_credit"):
    acc = _account(rail)
    return rail.call("credit", account_id=acc["id"], amount_minor=amount,
                     currency=acc["currency"], kind=kind, idempotency_key=key,
                     on="2025-03-02")


def test_a_credit_settles_in_the_sandbox(rail):
    paid = _credit(rail)
    assert paid["status"] == "settled" and paid["sandbox"] is True
    assert rail.call("get_payment", payment_id=paid["id"]) == paid


def test_the_same_key_answers_the_same_payment(rail):
    first = _credit(rail)
    again = _credit(rail)
    assert again["id"] == first["id"]
    assert len(rail.call("list_payments")) == 1


def test_a_reused_key_for_a_different_request_is_a_conflict(rail):
    _credit(rail)
    with pytest.raises(OperationFailed) as err:
        _credit(rail, amount=9999)
    assert err.value.code == "conflict"
    assert len(rail.call("list_payments")) == 1


def test_a_payment_reverses_once(rail):
    paid = _credit(rail)
    back = rail.call("reverse", payment_id=paid["id"], idempotency_key="r1", on="2025-04-01")
    assert back["direction"] == "debit" and back["reverses"] == paid["id"]
    assert rail.call("get_payment", payment_id=paid["id"])["status"] == "reversed"
    with pytest.raises(OperationFailed) as err:
        rail.call("reverse", payment_id=paid["id"], idempotency_key="r2", on="2025-04-02")
    assert err.value.code == "invalid_transition"


@pytest.mark.parametrize("change, code", [
    ({"amount_minor": 0}, "bad_request"),
    ({"kind": "cash"}, "bad_request"),
    ({"account_id": "acc_missing"}, "not_found"),
    ({"currency": "XXX"}, "bad_request"),
    ({"on": "yesterday"}, "bad_request"),
])
def test_a_bad_credit_moves_nothing(rail, change, code):
    acc = _account(rail)
    params = {"account_id": acc["id"], "amount_minor": 100, "currency": acc["currency"],
              "kind": "refund", "idempotency_key": "bad", "on": "2025-03-02", **change}
    with pytest.raises(OperationFailed) as err:
        rail.call("credit", **params)
    assert err.value.code == code
    assert rail.call("list_payments") == []


def test_two_rails_on_one_seed_stay_independent():
    one = create_connector("mock_payments_sandbox", seed=3)
    two = create_connector("mock_payments_sandbox", seed=3)
    _credit(one)
    assert two.call("list_payments") == []
