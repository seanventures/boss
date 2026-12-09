"""Re-walk 5 (main f672bb41e) Q-2: Helm's read answered `no_model` after 23.4 s against its 15 s
bound, although #508 counted the bound from the request's arrival.

call_deadline cuts a model call, but nothing cut what the turn does around it: a write queued
behind another turn's lock, a slow commit, an adapter or a fallback that overruns its timeout.
The read now runs on its own connection in a worker, and the request answers at the bound —
the read's own answer when it is ready, `no_model` ("Helm took too long") when it is not; the
worker finishes on its own.

Proved with a fake model that ignores the deadline entirely (it sleeps past it), with slow work
before the model too.
"""
from __future__ import annotations

import threading
import time

from apps.api.tests.test_the_start_card_answers_within_its_cap import (  # noqa: F401 — fixtures
    UI, client, project, slow_model, world)


def _stubborn_turn(release: threading.Event, sleep_s: float, done: threading.Event):
    """A model turn that never looks at the deadline: it holds the read for `sleep_s`."""
    def turn(connection, settings, project_id, **kw):
        try:
            release.wait(timeout=sleep_s)
            raise RuntimeError("the fake model gave up")
        finally:
            done.set()
    return turn


def _slow_options(monkeypatch, delay: float) -> None:
    from boss_engine.services.project_experience import new_work

    real = new_work.options

    def options(*a, **k):
        time.sleep(delay)
        return real(*a, **k)
    monkeypatch.setattr(new_work, "options", options)


def test_a_model_that_overruns_the_bound_is_answered_at_the_bound(world, client, project, monkeypatch):
    from boss_engine.services.project_experience import understanding

    release, done = threading.Event(), threading.Event()
    monkeypatch.setattr(understanding, "READ_SECONDS", 2.0)
    monkeypatch.setattr(understanding, "turn", _stubborn_turn(release, 8.0, done))
    _slow_options(monkeypatch, 0.5)
    started = time.monotonic()
    try:
        with world.acting_as(world.ctx(world.owner)):
            r = client.post(f"/v1/projects/{project}/work/understand", json={"kind": "feature", "text": UI})
        took = time.monotonic() - started
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["status"] == "no_model"
        assert body["why"] == "Helm took too long"
        assert body["brief"] is None
        # The bound (2 s) plus the grace for a read that is finishing — never the model's 8 s.
        assert took < 3.5, took
    finally:
        release.set()
        assert done.wait(10), "the worker never finished"


def test_a_read_inside_its_bound_answers_with_its_own_answer(world, client, project, monkeypatch):
    from boss_engine.services.project_experience import understanding

    seen: dict = {}

    def quick(connection, settings, project_id, **kw):
        from boss_engine.services import agent_service

        seen["seconds"] = kw["seconds"]

        class NoModel:
            status, action, arguments, refused, error, by = (agent_service.NO_MODEL, None, {}, "", "", {})
        return NoModel()

    monkeypatch.setattr(understanding, "turn", quick)
    with world.acting_as(world.ctx(world.owner)):
        r = client.post(f"/v1/projects/{project}/work/understand", json={"kind": "feature", "text": UI})
    assert r.status_code == 200, r.text
    # The worker's own answer (its turn ran, with what was left of the bound).
    assert r.json()["why"] == "no model answered"
    assert 0 < seen["seconds"] <= understanding.READ_SECONDS


def test_the_out_of_time_answer_has_the_shape_the_card_reads():
    from boss_engine.services.project_experience import understanding

    out = understanding.out_of_time([{"from": "helm", "text": "Which page?", "ask": True}], seconds=15.04)
    assert out["status"] == "no_model" and out["brief"] is None and out["ask"] is None
    assert out["applied"] == [] and out["settings"] == {} and out["seconds"] == 15.0
    assert out["agent"]["role_key"] == "engineering_captain"
