"""The linked-entities graph of a case (SPEC §2 J1 step 5, §3.2): the parties, accounts and
counterparties linked to the case's subjects, out to a depth limit, for the UI graph view.

Depth counts PARTY hops. At depth 0 the graph holds the subject customers and the accounts they
own. Each further hop crosses one money relationship:

  * customer --owns--> account                (same hop as its owner)
  * account --transacted_with--> counterparty  (one hop; an edge aggregates every transaction of
    that pair, with the transaction ids, the count and the total per currency)
  * counterparty --is_customer--> customer     (same hop: the counterparty IS a customer)
  * counterparty <--transacted_with-- account of another customer, and that customer (one hop)

So depth 1 is "who the subject dealt with", depth 2 is "who else dealt with them", depth 3 is
"who those others dealt with". The hard cap
is :data:`MAX_DEPTH`; ``max_nodes`` bounds a dense neighbourhood, and the answer says
``truncated`` (never a silent cut). Nodes and edges carry stable ids so the assistant can cite
an edge as ``edge:<id>`` and the UI can open it.

The case DB is the system of record (SPEC §3.2). The graph is computed from :class:`CaseFacts`
today; the Knowledge Graph projection (``banking-aml`` ontology) can answer the same shape
later without changing this API.
"""
from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
from typing import Any, Optional

from .common import Actor, AuditSink, Refused, require_reader
from .facts import CaseFacts, case_or_404

DEFAULT_DEPTH = 1
#: The hard ceiling, whatever a caller or an overlay asks.
MAX_DEPTH = 3
DEFAULT_MAX_NODES = 150
MAX_NODES_CEILING = 500


def _edge_txn(account_id: str, cp_id: str) -> str:
    return f"txn:{account_id}:{cp_id}"


class LinkedEntities:
    def __init__(self, facts: CaseFacts, audit: AuditSink):
        self.facts = facts
        self.audit = audit

    def graph(self, case_id: str, *, actor: Actor, depth: int = DEFAULT_DEPTH,
              max_nodes: int = DEFAULT_MAX_NODES) -> dict[str, Any]:
        require_reader(actor, self.audit, object_type="case", object_id=case_id)
        if isinstance(depth, bool) or not isinstance(depth, int) or not 0 <= depth <= MAX_DEPTH:
            raise Refused(f"depth is a whole number 0-{MAX_DEPTH}", 422, code="bad_depth")
        if isinstance(max_nodes, bool) or not isinstance(max_nodes, int) \
                or not 1 <= max_nodes <= MAX_NODES_CEILING:
            raise Refused(f"max_nodes is 1-{MAX_NODES_CEILING}", 422, code="bad_max_nodes")
        case = case_or_404(self.facts, case_id)
        return build_graph(self.facts, case.subject_customer_ids, depth=depth,
                           max_nodes=max_nodes, flagged=set(case.flagged_txn_ids),
                           case_id=case_id)


def build_graph(facts: CaseFacts, subjects: Any, *, depth: int, max_nodes: int,
                flagged: Optional[set] = None, case_id: str = "") -> dict[str, Any]:
    flagged = flagged or set()
    nodes: dict[str, dict[str, Any]] = {}
    edges: dict[str, dict[str, Any]] = {}
    truncated = False

    def add_node(node_id: str, kind: str, label: str, at: int, **extra: Any) -> bool:
        nonlocal truncated
        if node_id in nodes:
            nodes[node_id]["depth"] = min(nodes[node_id]["depth"], at)
            return True
        if len(nodes) >= max_nodes:
            truncated = True
            return False
        nodes[node_id] = {"id": node_id, "kind": kind, "label": label, "depth": at, **extra}
        return True

    def add_edge(edge_id: str, kind: str, source: str, target: str, **extra: Any) -> None:
        if source in nodes and target in nodes and edge_id not in edges:
            edges[edge_id] = {"id": edge_id, "kind": kind, "source": source, "target": target,
                              **extra}

    def add_customer(customer_id: str, at: int, *, subject: bool = False) -> bool:
        c = facts.customer(customer_id)
        if c is None:
            return False
        if not add_node(f"customer:{customer_id}", "customer", c.display_name, at,
                        subject=subject, kyc_risk_rating=c.kyc_risk_rating,
                        pep_status=c.pep_status):
            return False
        for a in facts.accounts_of(customer_id):
            if add_node(f"account:{a.account_id}", "account", f"{a.product} ({a.currency})", at,
                        owner=customer_id):
                add_edge(f"own:{a.account_id}", "owns", f"customer:{customer_id}",
                         f"account:{a.account_id}")
        return True

    def money_edges(account_id: str, txns: list) -> None:
        by_cp: dict[str, list] = defaultdict(list)
        for t in txns:
            by_cp[t.counterparty_id].append(t)
        for cp_id, items in sorted(by_cp.items()):
            totals: dict[str, Decimal] = defaultdict(Decimal)
            for t in items:
                totals[t.currency] += t.amount
            add_edge(_edge_txn(account_id, cp_id), "transacted_with", f"account:{account_id}",
                     f"counterparty:{cp_id}",
                     txn_ids=[t.txn_id for t in items], count=len(items),
                     totals={k: format(v, "f") for k, v in sorted(totals.items())},
                     flagged=any(t.txn_id in flagged for t in items))

    frontier_customers = [str(s) for s in subjects]
    for cid in frontier_customers:
        add_customer(cid, 0, subject=True)
    seen_customers = set(frontier_customers)
    seen_cps: set[str] = set()
    frontier_cps: list[str] = []
    for hop in range(1, depth + 1):
        if hop % 2:
            # Odd hop: the counterparties the frontier customers' accounts dealt with.
            frontier_cps = []
            for cid in frontier_customers:
                for a in facts.accounts_of(cid):
                    txns = facts.transactions_of(a.account_id)
                    for cp_id in sorted({t.counterparty_id for t in txns}):
                        cp = facts.counterparty(cp_id)
                        if cp is None or cp_id in seen_cps:
                            continue
                        if add_node(f"counterparty:{cp_id}", "counterparty", cp.name, hop,
                                    country=cp.country):
                            seen_cps.add(cp_id)
                            frontier_cps.append(cp_id)
                    money_edges(a.account_id, txns)
            continue
        # Even hop: the customers behind the frontier counterparties — the counterparty that
        # IS a customer, and every other customer whose account dealt with it.
        frontier_customers = []
        for cp_id in frontier_cps:
            cp = facts.counterparty(cp_id)
            if cp and cp.customer_id:
                if cp.customer_id not in seen_customers and add_customer(cp.customer_id, hop):
                    seen_customers.add(cp.customer_id)
                    frontier_customers.append(cp.customer_id)
                add_edge(f"same:{cp_id}:{cp.customer_id}", "is_customer",
                         f"counterparty:{cp_id}", f"customer:{cp.customer_id}")
            for t in facts.transactions_with(cp_id):
                acc = facts.account(t.account_id)
                if acc is None:
                    continue
                if acc.customer_id not in seen_customers:
                    if not add_customer(acc.customer_id, hop):
                        continue
                    seen_customers.add(acc.customer_id)
                    frontier_customers.append(acc.customer_id)
                money_edges(acc.account_id, facts.transactions_of(acc.account_id))
    # Money edges to counterparties outside the depth are dropped by add_edge (no node).
    return {
        "case_id": case_id,
        "depth": depth,
        "max_depth": MAX_DEPTH,
        "max_nodes": max_nodes,
        "truncated": truncated,
        "nodes": sorted(nodes.values(), key=lambda n: (n["depth"], n["kind"], n["id"])),
        "edges": sorted(edges.values(), key=lambda e: e["id"]),
    }


__all__ = ["DEFAULT_DEPTH", "DEFAULT_MAX_NODES", "LinkedEntities", "MAX_DEPTH", "build_graph"]
