"""Re-walk 4 (main 53d88e629) Q-2 / N-4: a read's bound is counted from the request's ARRIVAL.

Helm's read took 23.7 s and 16.2 s against its 15 s bound, and a start card's judgment read 21.6 s,
on a host at load 11. The bounds started their clocks inside the handler (understanding.understand,
step_staffing.settle_for_start's join), so time spent before them — the queue for a worker thread,
the identity check, the route's own reads (new_work.options, start_project.view) — was never
counted. Each bound is now what is left of it since the request reached the API's outermost
middleware (request_metrics.left_of), and a bound already spent asks no model at all.
"""
from __future__ import annotations

import time

from apps.api.app.routers import project_experience as px
from apps.api.tests.test_the_start_card_answers_within_its_cap import (  # noqa: F401 — fixtures
    UI, client, project, slow_model, world)
from boss_engine.services import start_card_staffing


def _no_model_turn(seen: dict):
    from boss_engine.services import agent_service

    def turn(connection, settings, project_id, **kw):
        seen["seconds"] = kw["seconds"]

        class NoModel:
            status, action, arguments, refused, error, by = (agent_service.NO_MODEL, None, {},
                                                             "turn has run out", "", {})
        return NoModel()
    return turn


def _slow_options(monkeypatch, delay: float) -> None:
    """The route's own read before Helm's (as a busy pool or a slow DB makes it)."""
    from boss_engine.services.project_experience import new_work

    real = new_work.options

    def options(*a, **k):
        time.sleep(delay)
        return real(*a, **k)
    monkeypatch.setattr(new_work, "options", options)


def test_helms_read_counts_the_time_before_the_handler_reached_it(world, client, project, monkeypatch):
    from boss_engine.services.project_experience import understanding

    seen: dict = {}
    _slow_options(monkeypatch, 1.0)
    monkeypatch.setattr(understanding, "turn", _no_model_turn(seen))
    with world.acting_as(world.ctx(world.owner)):
        r = client.post(f"/v1/projects/{project}/work/understand", json={"kind": "feature", "text": UI})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "no_model"
    # The second spent in the route's read before understand() came off the model's share.
    assert seen["seconds"] <= understanding.READ_SECONDS - 0.9, seen


def test_a_read_whose_bound_is_spent_asks_no_model(world, client, project, monkeypatch):
    from boss_engine.services.project_experience import understanding

    seen: dict = {}
    monkeypatch.setattr(understanding, "READ_SECONDS", 1.2)
    _slow_options(monkeypatch, 1.0)
    monkeypatch.setattr(understanding, "turn", _no_model_turn(seen))
    started = time.monotonic()
    with world.acting_as(world.ctx(world.owner)):
        r = client.post(f"/v1/projects/{project}/work/understand", json={"kind": "feature", "text": UI})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "no_model"
    assert body["why"] == "Helm took too long"
    assert "seconds" not in seen, "no model may be asked past the bound"
    assert time.monotonic() - started < 5.0


def test_the_cards_judgment_wait_counts_from_the_requests_arrival(world, client, project, slow_model,
                                                                 monkeypatch):
    from boss_engine.services import start_project

    real_view = start_project.view
    seen: dict = {}

    def slow_view(*a, **k):
        time.sleep(1.0)
        return real_view(*a, **k)

    real_card = start_card_staffing.card

    def card(*a, **k):
        seen["wait_s"] = k.get("wait_s")
        return real_card(*a, **k)

    monkeypatch.setattr(start_project, "view", slow_view)
    monkeypatch.setattr(start_card_staffing, "card", card)
    monkeypatch.setattr(px, "_JUDGED_AT", {})
    with world.acting_as(world.ctx(world.owner)):
        r = client.post(f"/v1/projects/{project}/work/staffing/judge",
                        json={"kind": "feature", "text": UI, "judge": True})
    assert r.status_code == 200, r.text
    assert seen["wait_s"] is not None
    assert seen["wait_s"] <= start_card_staffing.READ_WAIT_SECONDS - 0.9, seen


def test_left_of_is_the_bound_outside_a_request():
    from apps.api.app.request_metrics import left_of, request_age_s

    assert request_age_s() == 0.0
    assert left_of(15.0) == 15.0
