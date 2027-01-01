"""Determinism (G12): the same seed is the same world — across instances, across mocks, down
to the byte. A pack test that seeds a mock can assert exact values and stay green forever."""
from __future__ import annotations

import json

import pytest

from boss_engine.connectors.packs import SyntheticDataset, create_connector

from .support import all_keys, make

KEYS = all_keys()


def _world(dataset: SyntheticDataset) -> str:
    return json.dumps({
        "customers": dataset.customers, "accounts": dataset.accounts,
        "transactions": dataset.transactions, "policies": dataset.policies,
        "claims": dataset.claims, "watchlist": dataset.watchlist, "alerts": dataset.alerts,
    }, sort_keys=True)


@pytest.mark.parametrize("seed", [0, 7, 424242])
def test_the_same_seed_builds_the_same_dataset_byte_for_byte(seed):
    assert _world(SyntheticDataset(seed)) == _world(SyntheticDataset(seed))


def test_different_seeds_build_different_worlds():
    assert _world(SyntheticDataset(1)) != _world(SyntheticDataset(2))


@pytest.mark.parametrize("key", KEYS)
def test_two_instances_on_one_seed_answer_alike(key, tmp_path):
    a = make(key, tmp_path / "a", seed=11)
    b = make(key, tmp_path / "b", seed=11)
    for op in a.spec.operations:
        if not op.params and op.capability in ("read", "search", "screen"):
            assert json.dumps(a.call(op.name), sort_keys=True, default=str) \
                == json.dumps(b.call(op.name), sort_keys=True, default=str), op.name


def test_core_banking_pages_and_lookups_repeat_exactly():
    a = create_connector("mock_core_banking", seed=3)
    b = create_connector("mock_core_banking", seed=3)
    customers = a.call("list_customers", limit=5)
    assert customers == b.call("list_customers", limit=5)
    cid = customers[0]["id"]
    assert a.call("list_accounts", customer_id=cid) == b.call("list_accounts", customer_id=cid)
    account = a.call("list_accounts", customer_id=cid)[0]["id"]
    assert a.call("list_transactions", account_id=account) \
        == b.call("list_transactions", account_id=account)


def test_screening_scores_repeat_exactly():
    a = create_connector("mock_screening", seed=5)
    b = create_connector("mock_screening", seed=5)
    name = a.call("list_watchlist")[0]["name"]
    assert a.call("screen_name", name=name, threshold=0.3) \
        == b.call("screen_name", name=name, threshold=0.3)


def test_file_drops_repeat_exactly(tmp_path):
    a = make("mock_file_drop", tmp_path / "a", seed=9)
    b = make("mock_file_drop", tmp_path / "b", seed=9)
    assert a.call("seed_drop", count=4) == b.call("seed_drop", count=4)
    for name in a.call("list_drops"):
        assert a.call("read_drop", name=name) == b.call("read_drop", name=name)


def test_the_drop_cursor_only_moves_forward(tmp_path):
    drop = make("mock_file_drop", tmp_path, seed=9)
    drop.call("seed_drop", count=2)
    first = drop.call("poll_drops")
    assert len(first["files"]) == 2
    again = drop.call("poll_drops", cursor=first["cursor"])
    assert again["files"] == [] and again["cursor"] == first["cursor"]
    drop.call("seed_drop", count=1)
    third = drop.call("poll_drops", cursor=first["cursor"])
    assert len(third["files"]) == 1 and third["cursor"] > first["cursor"]


def test_disputes_on_one_seed_get_the_same_ids_and_deadlines():
    def run(connector):
        txn = connector.call("list_reason_codes") and connector.dataset.transactions[0]["id"]
        d = connector.call("open_dispute", transaction_id=txn, reason_code="13.1",
                           opened_on="2025-02-01")
        return (d["id"], d["representment_due"], d["amount_minor"])

    assert run(create_connector("mock_card_network", seed=21)) \
        == run(create_connector("mock_card_network", seed=21))


def test_an_insurance_write_never_leaks_into_a_sibling_instance():
    a = create_connector("mock_insurance_policy_admin", seed=13)
    b = create_connector("mock_insurance_policy_admin", seed=13)
    policy = next(p for p in a.call("list_policies") if p["status"] == "active")
    a.call("add_endorsement", policy_id=policy["id"], change="address_change",
           effective_at="2025-06-01")
    assert len(a.call("get_policy", policy_id=policy["id"])["endorsements"]) \
        == len(b.call("get_policy", policy_id=policy["id"])["endorsements"]) + 1
    # ... and the shared dataset itself stayed pristine
    assert _world(a.dataset) == _world(SyntheticDataset(13))
