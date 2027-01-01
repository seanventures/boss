"""Card dispute deadline logic (G12): the representment deadline follows the reason code's
window exactly (inclusive), a late representment is refused as deadline_passed, and the
representment flow only moves forward (open -> represented -> closed; open past the deadline
closes issuer_won by default)."""
from __future__ import annotations

from datetime import date, timedelta

import pytest

from boss_engine.connectors.packs import OperationFailed, create_connector
from boss_engine.connectors.packs.mocks.card_network import (
    REASON_CODES,
    representment_deadline,
)

OPENED = "2025-03-01"


@pytest.fixture()
def network():
    return create_connector("mock_card_network", seed=7)


def _open(network, code="10.4", opened_on=OPENED):
    txn = network.dataset.transactions[0]["id"]
    return network.call("open_dispute", transaction_id=txn, reason_code=code,
                        opened_on=opened_on)


def test_every_reason_code_names_its_windows(network):
    codes = network.call("list_reason_codes")
    assert {c["code"] for c in codes} == set(REASON_CODES)
    for code in codes:
        assert code["representment_days"] > 0
        assert code["chargeback_days"] >= code["representment_days"]
        assert code["label"] and code["category"]


@pytest.mark.parametrize("code", sorted(REASON_CODES))
def test_the_deadline_is_opened_on_plus_the_codes_window(network, code):
    dispute = _open(network, code=code)
    want = date.fromisoformat(OPENED) + timedelta(days=REASON_CODES[code]["representment_days"])
    assert dispute["representment_due"] == want.isoformat()
    assert representment_deadline(code, date.fromisoformat(OPENED)) == want


def test_a_representment_on_the_deadline_day_is_accepted(network):
    dispute = _open(network)
    on_the_day = dispute["representment_due"]
    answered = network.call("submit_representment", dispute_id=dispute["id"], on=on_the_day,
                            evidence="signed delivery receipt")
    assert answered["status"] == "represented"
    assert answered["representment"]["on"] == on_the_day


def test_a_representment_one_day_late_is_refused(network):
    dispute = _open(network)
    late = (date.fromisoformat(dispute["representment_due"]) + timedelta(days=1)).isoformat()
    with pytest.raises(OperationFailed) as caught:
        network.call("submit_representment", dispute_id=dispute["id"], on=late)
    assert caught.value.code == "deadline_passed"
    assert network.call("get_dispute", dispute_id=dispute["id"])["status"] == "open"


def test_a_represented_dispute_decides_and_stays_decided(network):
    dispute = _open(network)
    network.call("submit_representment", dispute_id=dispute["id"], on="2025-03-10")
    decided = network.call("decide", dispute_id=dispute["id"], on="2025-04-15")
    assert decided["status"] == "closed_won" and decided["outcome"] == "merchant_won"
    with pytest.raises(OperationFailed) as caught:
        network.call("decide", dispute_id=dispute["id"], on="2025-04-16")
    assert caught.value.code == "invalid_transition"
    with pytest.raises(OperationFailed) as again:
        network.call("submit_representment", dispute_id=dispute["id"], on="2025-03-11")
    assert again.value.code == "invalid_transition"


def test_an_unanswered_dispute_defaults_to_the_issuer_after_the_deadline(network):
    dispute = _open(network)
    inside = dispute["representment_due"]
    with pytest.raises(OperationFailed) as caught:
        network.call("decide", dispute_id=dispute["id"], on=inside)
    assert caught.value.code == "invalid_transition"       # the merchant still has time
    after = (date.fromisoformat(inside) + timedelta(days=1)).isoformat()
    decided = network.call("decide", dispute_id=dispute["id"], on=after)
    assert decided["status"] == "closed_lost" and decided["outcome"] == "issuer_won"


def test_the_issuer_can_win_a_represented_dispute_when_named(network):
    dispute = _open(network)
    network.call("submit_representment", dispute_id=dispute["id"], on="2025-03-05")
    decided = network.call("decide", dispute_id=dispute["id"], on="2025-04-01",
                           outcome="issuer_won")
    assert decided["status"] == "closed_lost"


def test_garbage_is_refused_with_named_codes(network):
    with pytest.raises(OperationFailed) as unknown_code:
        _open(network, code="99.9")
    assert unknown_code.value.code == "bad_request"
    with pytest.raises(OperationFailed) as unknown_txn:
        network.call("open_dispute", transaction_id="txn_nowhere", reason_code="10.4",
                     opened_on=OPENED)
    assert unknown_txn.value.code == "not_found"
    with pytest.raises(OperationFailed) as bad_date:
        _open(network, opened_on="March 1st")
    assert bad_date.value.code == "bad_request"
    with pytest.raises(OperationFailed) as missing:
        network.call("get_dispute", dispute_id="dsp_nowhere")
    assert missing.value.code == "not_found"
    dispute = _open(network)
    network.call("submit_representment", dispute_id=dispute["id"], on="2025-03-02")
    with pytest.raises(OperationFailed) as named:
        network.call("decide", dispute_id=dispute["id"], on="2025-04-01",
                     outcome="split_decision")
    assert named.value.code == "bad_request"
