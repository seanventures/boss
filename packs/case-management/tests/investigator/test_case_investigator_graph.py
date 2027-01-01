"""The linked-entities graph API: parties, accounts and counterparties linked to a case, with
depth limits, for the UI graph (SPEC §2 J1.5, §3.2)."""
from __future__ import annotations

import pytest

from _case_investigator_support import ADMIN, AGENT, INVESTIGATOR, world
from case_investigator import Refused
from case_investigator.facts import Account, Case, Counterparty, Customer, MemoryCaseFacts, \
    Transaction
from case_investigator.graph import MAX_DEPTH, build_graph
from decimal import Decimal


def _chain_facts() -> MemoryCaseFacts:
    """A -> CP1 <- B -> CP2, and CP3 is customer C (a counterparty that is a customer)."""
    f = MemoryCaseFacts()
    for cid in ("A", "B", "C"):
        f.customers[cid] = Customer(cid, f"Customer {cid}", "individual", "ZZ", None, "low",
                                    "none")
        f.accounts[f"acc_{cid}"] = Account(f"acc_{cid}", cid, "checking", "USD", "2024-01-01")
    for cp, owner in (("CP1", None), ("CP2", None), ("CP3", "C")):
        f.counterparties[cp] = Counterparty(cp, f"Counterparty {cp[-1]}", customer_id=owner)

    def txn(i, acc, cp, amount):
        f.add_transaction(Transaction(f"t{i}", acc, f"2025-01-0{i}T10:00:00Z",
                                      Decimal(amount), "USD", "debit", "wire", cp))
    txn(1, "acc_A", "CP1", "100.00")
    txn(2, "acc_A", "CP1", "50.00")
    txn(3, "acc_B", "CP1", "70.00")
    txn(4, "acc_B", "CP2", "20.00")
    txn(5, "acc_A", "CP3", "5.00")
    f.add_case(Case("CASE-T", "aml", ("A",), flagged_txn_ids=("t1",)))
    return f


def _ids(g):
    return {n["id"]: n["depth"] for n in g["nodes"]}


def test_depth_zero_is_the_subject_and_its_accounts():
    g = build_graph(_chain_facts(), ("A",), depth=0, max_nodes=50)
    assert _ids(g) == {"customer:A": 0, "account:acc_A": 0}
    assert [e["kind"] for e in g["edges"]] == ["owns"]


def test_each_hop_crosses_one_money_relationship():
    f = _chain_facts()
    one = build_graph(f, ("A",), depth=1, max_nodes=50, flagged={"t1"})
    assert _ids(one) == {"customer:A": 0, "account:acc_A": 0, "counterparty:CP1": 1,
                         "counterparty:CP3": 1}
    edge = next(e for e in one["edges"] if e["id"] == "txn:acc_A:CP1")
    assert edge["txn_ids"] == ["t1", "t2"] and edge["count"] == 2
    assert edge["totals"] == {"USD": "150.00"} and edge["flagged"] is True

    two = build_graph(f, ("A",), depth=2, max_nodes=50)
    ids = _ids(two)
    assert ids["customer:B"] == 2 and ids["customer:C"] == 2   # who else dealt with them
    assert "counterparty:CP2" not in ids                         # beyond depth 2
    kinds = {e["id"]: e["kind"] for e in two["edges"]}
    assert kinds["same:CP3:C"] == "is_customer"
    assert kinds["txn:acc_B:CP1"] == "transacted_with"
    assert "txn:acc_B:CP2" not in kinds                          # its target is out of depth

    three = build_graph(f, ("A",), depth=3, max_nodes=50)
    assert _ids(three)["counterparty:CP2"] == 3


def test_every_edge_joins_two_returned_nodes_and_ids_are_stable():
    facts, case, inv, _audit = world()
    a = inv.graph.graph(case.case_id, actor=INVESTIGATOR, depth=2)
    b = inv.graph.graph(case.case_id, actor=INVESTIGATOR, depth=2)
    assert a == b
    nodes = {n["id"] for n in a["nodes"]}
    assert all(e["source"] in nodes and e["target"] in nodes for e in a["edges"])
    subject = f"customer:{case.subject_customer_ids[0]}"
    assert next(n for n in a["nodes"] if n["id"] == subject)["subject"] is True


def test_max_nodes_bounds_the_graph_and_says_it_was_truncated():
    _facts, case, inv, _audit = world()
    g = inv.graph.graph(case.case_id, actor=INVESTIGATOR, depth=2, max_nodes=5)
    assert len(g["nodes"]) == 5 and g["truncated"] is True
    full = inv.graph.graph(case.case_id, actor=INVESTIGATOR, depth=1)
    assert full["truncated"] is False


@pytest.mark.parametrize("depth", [-1, MAX_DEPTH + 1, True])
def test_a_depth_outside_the_limit_is_refused(depth):
    _facts, case, inv, _audit = world()
    with pytest.raises(Refused) as e:
        inv.graph.graph(case.case_id, actor=INVESTIGATOR, depth=depth)
    assert e.value.status == 422


def test_only_case_roles_and_the_assistant_read_the_graph():
    _facts, case, inv, audit = world()
    assert inv.graph.graph(case.case_id, actor=AGENT)["nodes"]
    with pytest.raises(Refused) as e:
        inv.graph.graph(case.case_id, actor=ADMIN)
    assert e.value.status == 404
    assert audit.actions()[-1] == "auth.denied"
    with pytest.raises(Refused) as e:
        inv.graph.graph("CASE-NOPE", actor=INVESTIGATOR)
    assert e.value.status == 404
