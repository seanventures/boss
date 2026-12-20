"""Approvals reads a page in a fixed number of statements, whatever it holds.

core-smoke's `api.statements_per_page` (2026-12-18, main red): GET /v1/decisions/inbox answered
5 cards in 9 statements and 89 cards in 33 — a statement for every pending card (the per-card
reads in decision_card_from_row ran once per card). The page is now read with batched lookups, so
the count for a big page is the count for a small one, give or take the slack core-smoke allows
(STATEMENT_SLACK in tests/e2e/core/smoke.py).
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy import event, text
from sqlalchemy.engine import Engine

HOME = "boss-dogfood"
#: core-smoke's own slack (tests/e2e/core/smoke.py STATEMENT_SLACK): a lazily-filled cache, one
#: extra lookup for a second kind of row. One per row is the bug.
SLACK = 3


def _seed(engine, n: int, tag: str) -> None:
    """`n` decisions shaped like core-smoke's volume seed (tests/e2e/harness/perf_seed.py): one in
    four pending, the rest decided, each an `approve` recommendation."""
    now = datetime.now(timezone.utc)
    with engine.begin() as c:
        for i in range(n):
            status = "pending" if i % 4 == 0 else ("approved", "rejected", "executed")[i % 3]
            c.execute(text(
                "INSERT INTO decisions (id, project_id, question, recommendation, options, "
                "risk_tier, status, approved_by, created_at, updated_at) "
                "VALUES (:id, :p, :q, CAST(:r AS JSONB), CAST(:o AS JSONB), :t, :s, :by, :at, :at)"),
                {"id": f"dec_{tag}_{i}", "p": HOME, "q": f"Approve the plan (#{i})?",
                 "r": json.dumps({"action": "approve", "why": "Tests green, low risk."}),
                 "o": json.dumps([{"id": "approve", "label": "Approve"},
                                  {"id": "reject", "label": "Reject"}]),
                 "t": i % 4, "s": status, "by": None if status == "pending" else "ceo",
                 "at": now - timedelta(hours=i)})


def _statements(client) -> tuple[int, int]:
    seen: list[str] = []

    def before(conn, cursor, statement, parameters, context, executemany):
        seen.append(statement)

    client.get("/v1/decisions/inbox", params={"project_id": HOME})          # warm caches
    # Every engine, as the API's Server-Timing counts (request_metrics.install_sql_counters).
    event.listen(Engine, "before_cursor_execute", before)
    try:
        got = client.get("/v1/decisions/inbox", params={"project_id": HOME})
    finally:
        event.remove(Engine, "before_cursor_execute", before)
    assert got.status_code == 200, got.text
    return len(seen), len(got.json()["items"])


def test_the_inbox_reads_a_page_in_a_fixed_number_of_statements(client, engine):
    tag = uuid4().hex[:6]
    _seed(engine, 5, f"{tag}a")
    small, small_rows = _statements(client)
    _seed(engine, 84, f"{tag}b")
    big, big_rows = _statements(client)
    assert big_rows >= small_rows + 84, (small_rows, big_rows)
    assert big <= small + SLACK, (
        f"{small} statements for {small_rows} cards, {big} for {big_rows}: a statement per card")


def _card(engine, did: str, rec: dict, *, status: str = "pending", tier: int = 2,
          approved_by=None) -> None:
    with engine.begin() as c:
        c.execute(text(
            "INSERT INTO decisions (id, project_id, question, recommendation, risk_tier, status, "
            "approved_by) VALUES (:id, :p, :q, CAST(:r AS JSONB), :t, :s, :by)"),
            {"id": did, "p": HOME, "q": f"Card {did}?", "r": json.dumps(rec), "t": tier,
             "s": status, "by": approved_by})


def _guarded(engine, tag: str, mark: str, n: int) -> None:
    """`n` pending guarded cards (who may approve, the requester, the two-person progress), of
    three kinds and two tiers. The facts a page reads once per org, tier and requester are on
    the small page too, so what is counted is what a CARD costs."""
    for i in range(n):
        kind = ("review_plan_draft", "resume_code_task", "start_delivery_workflow")[i % 3]
        _card(engine, f"dec_{tag}_{mark}{i}", {"action": kind, "run_id": f"crun_{tag}{mark}{i}",
                                                "requested_by": "ceo"}, tier=2 + i % 2)


def test_the_inbox_stays_flat_with_every_kind_of_card_on_the_page(client, engine):
    """The small page carries the cards a real run raises (a merge, a plan gate, a PRD, a typed
    question, a deploy, a decided card with an approver), so a lookup one of them turns on is
    counted for the big page's rows too."""
    tag = uuid4().hex[:6]
    pr = f"https://github.com/e2e-org/e2e-app/pull/{int(tag, 16) % 9000 + 1}"
    _card(engine, f"dec_{tag}_m", {"action": "review_pull_request", "pull_request_url": pr})
    _card(engine, f"dec_{tag}_g", {"action": "resume_code_task", "run_id": f"crun_{tag}"}, tier=3)
    _card(engine, f"dec_{tag}_p", {"action": "execute_agent_tool", "kind": "prd",
                                   "args": {"title": "PRD: a thing", "markdown": "# x"}})
    _card(engine, f"dec_{tag}_f", {"action": "answer_form"})
    _card(engine, f"dec_{tag}_d", {"action": "deploy", "pull_request_url": pr})
    _card(engine, f"dec_{tag}_a", {"action": "approve"}, status="approved",
          approved_by="usr_abcdefghijk")
    _guarded(engine, tag, "s", 6)
    small, small_rows = _statements(client)
    _seed(engine, 60, f"{tag}b")
    _guarded(engine, tag, "x", 24)
    big, big_rows = _statements(client)
    assert big_rows >= small_rows + 84, (small_rows, big_rows)
    assert big <= small + SLACK, (
        f"{small} statements for {small_rows} cards, {big} for {big_rows}: a statement per card")


def test_more_tiers_and_requesters_cost_no_more_statements(client, engine):
    """core-smoke `api.statements_per_page` (2026-12-20, main red at a1834899f): "who can approve"
    was read once per (tier, requester) on the page — the waiver's active people, the seat
    holders, the identities and the names each time — so a page that gained a tier or a
    requester grew by a handful of statements (+2x the active-people read). They are read once
    per org now, whatever mix of tiers and requesters the page holds."""
    tag = uuid4().hex[:6]
    _card(engine, f"dec_{tag}_one", {"action": "resume_code_task", "run_id": f"crun_{tag}o",
                                     "requested_by": "ceo"}, tier=2)
    small, small_rows = _statements(client)
    for i in range(24):
        who = ("ceo", "cto", "vp_engineering", f"usr_{tag}{i % 4}")[i % 4]
        kind = ("review_plan_draft", "resume_code_task", "start_delivery_workflow")[i % 3]
        _card(engine, f"dec_{tag}_mix{i}", {"action": kind, "run_id": f"crun_{tag}m{i}",
                                            "requested_by": who}, tier=2 + i % 2)
    big, big_rows = _statements(client)
    assert big_rows >= small_rows + 24, (small_rows, big_rows)
    assert big <= small + SLACK, (
        f"{small} statements for {small_rows} cards, {big} for {big_rows}: a statement per "
        "tier or requester")
