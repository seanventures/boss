"""GET /v1/projects/summary costs a FIXED number of statements and answers inside its budget
(console perf P0, 2027-01-01).

Every console page reads the summary (the rail, the breadcrumbs, the Command Center, the bell).
On the laptop install it took 2-5 s alone: 1,940 statements for 35 projects, 630 of them one
project's week of money read one day at a time (3 ledger statements x 8 windows x every card),
plus each card's onboarding row, deploy target and merged pull requests read on their own, and
`live_work` read twice (once for the cards, once for their extras).

Breaks if:
* a project with no onboarding adds ANY statement to the read (5 projects and 30 cost the same),
  or an onboarded one adds more than its live "only you" check (ONBOARDED_STATEMENTS);
* the read is over its time budget on a seeded dataset (SUMMARY_BUDGET_MS, the perf_budget
  tier's `GET /v1/projects/summary` line);
* the batched week of money (included_spend.ledger_money_windows, overview.cost_weeks) ever
  says something other than ledger_spend window by window — receipts, metered and unmetered
  build calls, settled and in-flight builds.

Real Postgres; synthetic data only; no model, no GitHub.
"""
from __future__ import annotations

import json
import statistics
import time
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, text
from sqlalchemy.engine import Engine

from apps.api.app import main
from apps.api.tests.identity_fixtures import IdentityWorld
from apps.api.tests.project_experience_seed import seed

#: The whole read, p50 of warm calls, 30 projects (three with a full story). Also the perf_budget
#: tier's line: routes: "GET /v1/projects/summary": 200 (tests/e2e/perf_budget/budgets.yaml).
SUMMARY_BUDGET_MS = 200

#: What one onboarded project may add: its "only you" items read live (the model rows, the app's
#: secrets) in one savepoint. Everything else about a card is one read for all cards.
ONBOARDED_STATEMENTS = 12

FRESH = 30
STORIES = 3


@pytest.fixture(scope="module")
def world(engine) -> IdentityWorld:
    w = IdentityWorld.create(engine)
    w.owner = w.person("fixed-cost-owner")
    w.bind(w.owner, "owner")
    return w


@pytest.fixture(scope="module")
def client():
    return TestClient(main.app, raise_server_exceptions=False)


def _project(world, client, name: str) -> str:
    slug = f"fc-{uuid.uuid4().hex[:8]}"
    with world.acting_as(world.ctx(world.owner)):
        made = client.post("/v1/projects", json={"name": name, "slug": slug})
    assert made.status_code == 201, made.text
    return slug


def _count(fn) -> int:
    n = 0

    def on_exec(*_a, **_k):
        nonlocal n
        n += 1
    event.listen(Engine, "before_cursor_execute", on_exec)
    try:
        fn()
    finally:
        event.remove(Engine, "before_cursor_execute", on_exec)
    return n


def _summary(world, client):
    with world.acting_as(world.ctx(world.owner)):
        r = client.get("/v1/projects/summary")
    assert r.status_code == 200, r.text
    return r.json()


def test_a_fresh_project_adds_no_statement_and_a_story_adds_only_its_live_check(
        world, client, engine):
    from boss_engine.services.project_experience import overview

    ids = [_project(world, client, f"Fresh {i}") for i in range(FRESH)]
    stories = [_project(world, client, f"Story {i}") for i in range(STORIES)]
    with engine.begin() as db:
        for slug in stories:
            seed(db, slug)

    def statements(of: list[str]) -> int:
        def run():
            with engine.begin() as db:
                assert len(overview.summary(db, of)) == len(of)
        return _count(run)

    statements(ids + stories)          # imports and first-use reads out of the way
    five, thirty = statements(ids[:5]), statements(ids)
    assert thirty == five, (
        f"the summary reads {five} statements for 5 fresh projects and {thirty} for {FRESH}: "
        "a card reads its facts with every other card's, never on its own")
    told = statements(ids + stories)
    per_story = (told - thirty) / STORIES
    assert per_story <= ONBOARDED_STATEMENTS, (
        f"an onboarded project adds {per_story:.1f} statements (budget {ONBOARDED_STATEMENTS})")

    # The whole route, the same way: the rail's read does not grow with the number of projects.
    _summary(world, client)
    timings = []
    for _ in range(5):
        t0 = time.perf_counter()
        body = _summary(world, client)
        timings.append((time.perf_counter() - t0) * 1000)
    assert {i["id"] for i in body["items"]} >= set(ids + stories)
    p50 = statistics.median(timings)
    assert p50 < SUMMARY_BUDGET_MS, (
        f"GET /v1/projects/summary took {p50:.0f} ms (p50 of {[round(t) for t in timings]}) for "
        f"{len(body['items'])} projects; budget {SUMMARY_BUDGET_MS} ms")


# ── the batched week of money says what ledger_spend says ──────────────────────────────────


def _ledger(db, pid: str, now: datetime) -> None:
    """Fourteen days of synthetic spend: settled receipts on many days, a metered build whose
    calls span the windows and that settled part of them, a build from before builds were metered,
    an in-flight build with an active reservation, and subscription calls (no money)."""
    day0 = now.replace(hour=0, minute=0, second=0, microsecond=0)
    at = lambda d, h=3: day0 - timedelta(days=d) + timedelta(hours=h)  # noqa: E731
    for d in range(14):
        db.execute(text(
            "INSERT INTO cost_receipts (id, project_id, category, skill_or_model_id, "
            "estimated_usd_micros, actual_usd_micros, included_in_subscription, created_at) "
            "VALUES (:i, :p, 'model', 'model:stub', :e, :a, :inc, :t)"),
            {"i": f"cr_{uuid.uuid4().hex[:12]}", "p": pid, "e": 1_000 * (d + 1),
             "a": None if d % 3 else 700 * (d + 1), "inc": d % 5 == 4, "t": at(d)})
    metered = f"ctr_{uuid.uuid4().hex[:10]}"
    legacy = f"ctr_{uuid.uuid4().hex[:10]}"
    flight = f"ctr_{uuid.uuid4().hex[:10]}"
    res = f"res_{uuid.uuid4().hex[:10]}"
    db.execute(text(
        "INSERT INTO budget_reservations (id, project_id, category, amount_usd_micros, status, "
        "expires_at) VALUES (:i, :p, 'model', 5000000, 'active', now() + interval '1 hour')"),
        {"i": res, "p": pid})
    for run_id, ctx, reservation in (
            (metered, {"metered_since": at(9).isoformat()}, None),
            (legacy, {}, None),
            (flight, {"metered_since": at(13).isoformat()}, res)):
        db.execute(text(
            "INSERT INTO code_task_runs (id, project_id, title, status, finalize_ctx, "
            "reservation_id) VALUES (:i, :p, 'Synthetic build', 'completed', "
            "CAST(:c AS JSONB), :r)"), {"i": run_id, "p": pid, "c": json.dumps(ctx), "r": reservation})
        for d in range(0, 14, 2):
            for sub in (False, True):
                db.execute(text(
                    "INSERT INTO llm_calls (id, project_id, code_task_run_id, stage, engine, "
                    "model, cost_usd_micros, included_in_subscription, ok, created_at) VALUES "
                    "(:i, :p, :r, 'implement', 'stub', 'stub-model', :m, :s, true, :t)"),
                    {"i": f"llmc_{uuid.uuid4().hex[:12]}", "p": pid, "r": run_id,
                     "m": 30_000 + 1_000 * d, "s": sub, "t": at(d, 5)})
    # What the metered build settled, all time: less than it spent, so some is still owed.
    db.execute(text(
        "INSERT INTO cost_receipts (id, project_id, category, skill_or_model_id, "
        "estimated_usd_micros, actual_usd_micros, created_at) "
        "VALUES (:i, :p, 'model', :k, 50000, 45000, :t)"),
        {"i": f"cr_{uuid.uuid4().hex[:12]}", "p": pid, "k": f"code_task:{metered}", "t": at(20)})


def test_the_batched_week_of_money_is_ledger_spend_window_by_window(world, client, engine):
    from boss_engine.services.included_spend import ledger_money_windows, ledger_spend
    from boss_engine.services.project_experience import overview

    now = datetime.now(timezone.utc)
    pids = [_project(world, client, f"Ledger {i}") for i in range(3)]
    with engine.begin() as db:
        for pid in pids[:2]:
            _ledger(db, pid, now)     # the third spends nothing
    day0 = now.replace(hour=0, minute=0, second=0, microsecond=0)
    days = [day0 - timedelta(days=i) for i in range(6, -1, -1)]
    bounds = [days[0] - timedelta(days=7), *days]
    with engine.begin() as db:
        batched = ledger_money_windows(db, pids, bounds)
        for pid in pids:
            expected = [ledger_spend(db, pid, start, bounds[i + 1] if i + 1 < len(bounds) else None,
                                     with_calls=False)["money_usd_micros"]
                        for i, start in enumerate(bounds)]
            assert batched[pid] == expected, pid
        assert any(any(batched[p]) for p in pids[:2]), "the seed spends money"
        assert not any(batched[pids[2]])
        weeks = overview.cost_weeks(db, pids, now)
        for pid in pids:
            assert weeks[pid] == overview._cost_week(db, pid, now), pid
            assert weeks[pid]["series"] == [round(m / 1_000_000, 2) for m in batched[pid][1:]]
