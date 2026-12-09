"""The Projects summary reads each fact once for every card, not once per card (console
navigation perf, 2026-12-08).

GET /v1/projects/summary is what the console's rail, breadcrumbs, Command Center and bell read on
every load. On the laptop install (28 projects) it was the API's slowest read, ~1-4.6 s, and three
or four copies of it at once stalled every other read of the page: a 15 ms read took 1.3 s beside
them. It built each project's whole onboarding page (~42 statements) just to count its "only you"
items, and asked the waiting decisions, the prod-host wait and the sample flag one project at a
time: ~60 statements per project, 1,000+ per call.

Breaks if the summary's statement count grows per project beyond the per-project budget again,
or if the batched readers ever disagree with the single-project readers every other surface uses.
Real Postgres and the HelpDesk seed; no model, no GitHub.
"""
from __future__ import annotations

import json
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, text
from sqlalchemy.engine import Engine

from apps.api.app import main
from apps.api.tests.identity_fixtures import IdentityWorld
from apps.api.tests.project_experience_seed import seed

#: Statements one more project may add to the summary, at most. Measured: 47 before this fix, 30
#: after. What is left per project is its week of cost (the open day's ledger, the plan's list
#: price) and, for a project that ran onboarding, its "only you" items (the model rows, read live);
#: everything else is one read for all cards. Per-project reads creeping back in fail here.
PER_PROJECT_STATEMENTS = 36

#: Which of the 8 projects carry a full HelpDesk story (onboarding with "only you" items, a staging
#: deploy, decisions waiting). The two-project baseline is two FRESH projects, so the six added
#: on top — three of them full stories — are what the per-project budget measures, onboarding's
#: `only_you` path included.
SEEDED = (2, 4, 6)


@pytest.fixture(scope="module")
def world(engine) -> IdentityWorld:
    w = IdentityWorld.create(engine)
    w.owner = w.person("summary-owner")
    w.bind(w.owner, "owner")
    return w


@pytest.fixture(scope="module")
def client():
    return TestClient(main.app, raise_server_exceptions=False)


@pytest.fixture  # per test: the suite's clean_tables empties decisions before each one
def projects(world, client, engine) -> list[str]:
    ids = []
    for i in range(8):
        slug = f"sum-{uuid.uuid4().hex[:6]}"
        with world.acting_as(world.ctx(world.owner)):
            made = client.post("/v1/projects", json={"name": f"Summary {i}", "slug": slug})
        assert made.status_code == 201, made.text
        if i in SEEDED:  # full HelpDesk stories: a staging deploy, onboarding, decisions
            with engine.begin() as db:
                seed(db, slug)
                # and a question asked just now, so something is certainly waiting on a person
                db.execute(text(
                    "INSERT INTO decisions (id, project_id, question, recommendation, status, "
                    "risk_tier, created_at) VALUES (:i, :p, 'Merge PR #9?', CAST(:r AS JSONB), "
                    "'pending', 2, now())"),
                    {"i": f"dec_{uuid.uuid4().hex[:10]}", "p": slug, "r": json.dumps(
                        {"action": "review_pull_request",
                         "pull_request_url": f"https://github.com/acme/{slug}/pull/9"})})
        ids.append(slug)
    return ids


def _statements(engine, fn) -> int:
    count = 0

    def on_exec(*_a, **_k):
        nonlocal count
        count += 1
    event.listen(Engine, "before_cursor_execute", on_exec)
    try:
        fn()
    finally:
        event.remove(Engine, "before_cursor_execute", on_exec)
    return count


def test_one_more_project_costs_a_bounded_number_of_statements(engine, projects, monkeypatch):
    from boss_engine.services.project_experience import onboarding, overview

    asked: list[str] = []
    real_only_you = onboarding.only_you

    def only_you(connection, project_id, *a, **k):
        asked.append(project_id)
        return real_only_you(connection, project_id, *a, **k)
    monkeypatch.setattr(onboarding, "only_you", only_you)

    def summary_of(ids):
        def run():
            with engine.begin() as db:
                assert len(overview.summary(db, ids)) == len(ids)
        return run

    # Warm the per-process caches (closed days of the ledger) so both sides compare like for like.
    summary_of(projects)()
    small = _statements(engine, summary_of(projects[:2]))
    large = _statements(engine, summary_of(projects))
    # The onboarding path is in the measured difference: every seeded project read its items.
    assert {projects[i] for i in SEEDED} <= set(asked)
    with engine.begin() as db:
        assert all(onboarding.only_you(db, projects[i]) for i in SEEDED), \
            "the seeded projects have items only a person can do"
    per_project = (large - small) / (len(projects) - 2)
    assert per_project <= PER_PROJECT_STATEMENTS, (
        f"the summary costs {per_project:.1f} statements per extra project "
        f"({small} for 2, {large} for {len(projects)}); read it once for every card")


def test_the_batched_readers_say_what_the_single_project_readers_say(engine, projects):
    from boss_engine.services.decision_actions import (waiting_on_operator,
                                                       waiting_on_operator_by_project)
    from boss_engine.services.project_experience.needs import (_is_sample, prod_waits,
                                                               prod_waits_by_project, samples_of)

    with engine.begin() as db:
        waiting = waiting_on_operator_by_project(db, projects)
        waits = prod_waits_by_project(db, projects)
        samples = samples_of(db, projects)
        assert any(waiting[p] for p in projects), "the seed has decisions waiting on a person"
        for p in projects:
            assert [d["id"] for d in waiting[p]] == [d["id"] for d in waiting_on_operator(db, p)], p
            assert waits[p] == prod_waits(db, p), p
            assert (p in samples) == _is_sample(db, p), p


def test_only_you_is_the_onboarding_pages_own_list(engine, projects):
    from boss_engine.services.project_experience import onboarding

    with engine.begin() as db:
        for p in projects:
            page = onboarding.view(db, p)["only_you"]
            assert [(i["key"], i.get("state"), i.get("owner")) for i in onboarding.only_you(db, p)] == \
                [(i["key"], i.get("state"), i.get("owner")) for i in page], p


def test_the_card_counts_what_the_project_page_counts(world, client, engine, projects):
    from boss_engine.services.decision_actions import count_waiting_on_operator
    from boss_engine.services.project_experience.needs import setup_cards

    with world.acting_as(world.ctx(world.owner)):
        r = client.get("/v1/projects/summary")
    assert r.status_code == 200, r.text
    cards = {c["id"]: c for c in r.json()["items"]}
    with engine.begin() as db:
        for p in [projects[i] for i in SEEDED]:
            expected = count_waiting_on_operator(db, p) + len(setup_cards(db, p))
            card = cards[p]
            failed = card.get("build_failed")
            assert card["needs_you"] - (1 if failed and not failed.get("owner") else 0) == expected, p
