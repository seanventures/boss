"""Re-walk 3 (main de8495457): the start card's reads keep their caps on the real routes.

* N-4 / M-6: one staffing read took 8.48 s (the others 0.30-3.40 s). The read path TOUCHED the
  kept judgment (`UPDATE … SET used_at`), so it queued behind any transaction holding that row —
  a start's own transaction holds it from `staff_run` to its commit, and so does Start's early
  consent check. A read now never waits on a row lock (SKIP LOCKED, then read as it is) and a
  read by rule is bounded by READ_LOCK_TIMEOUT_MS.
* Q-2: Helm's read waited 43-45 s before answering `no_model`. The whole read — the code graph,
  the issue, the model — is bounded by understanding.READ_SECONDS from its start.
"""
from __future__ import annotations

import threading
import time

import pytest
from sqlalchemy import text

from apps.api.app.routers import project_experience as px
from apps.api.tests.test_the_start_card_answers_within_its_cap import (  # noqa: F401 — fixtures
    MARGIN_S, UI, _timed, client, project, world)
from boss_engine.services import start_card_staffing, step_staffing


@pytest.fixture
def slow_model(monkeypatch):
    """A decision model that answers at once (the `project` fixture asks for this name)."""
    calls: list = []

    def judge(connection, settings, project_id, brief, close, **_):
        calls.append(time.monotonic())
        return {"status": "decided", "assignments": {"build": "frontend_engineer"},
                "reasons": {"build": "the screen is UI work"}}

    judge.calls = calls
    monkeypatch.setattr(step_staffing, "_model_ready", lambda *a, **k: True)
    monkeypatch.setattr(step_staffing, "ask_model", judge)
    monkeypatch.setattr(px, "_JUDGED_AT", {})
    yield judge
    deadline = time.monotonic() + 10
    while step_staffing.judgments_in_flight() and time.monotonic() < deadline:
        time.sleep(0.05)


def _hold_kept_rows(engine, project_id: str):
    """Another transaction holding the project's kept judgments (as a start's transaction does
    from staff_run to its commit) until the returned release is called."""
    held, done = threading.Event(), threading.Event()

    def hold():
        with engine.begin() as db:
            rows = db.execute(text(f"SELECT id FROM {step_staffing.TABLE} WHERE project_id = :p "
                                   "FOR UPDATE"), {"p": project_id}).fetchall()
            held.rows = len(rows)
            held.set()
            done.wait(30)

    thread = threading.Thread(target=hold, daemon=True)
    thread.start()
    assert held.wait(10)

    def release():
        done.set()
        thread.join(10)

    return held, release


def test_a_card_read_never_waits_on_a_kept_judgment_another_transaction_holds(
        world, client, engine, project, slow_model):
    cap = start_card_staffing.READ_WAIT_SECONDS + MARGIN_S
    path = f"/v1/projects/{project}/work/staffing"
    with engine.connect() as db:
        pid = db.execute(text("SELECT id FROM projects WHERE slug = :s"), {"s": project}).scalar()
    with world.acting_as(world.ctx(world.owner)):
        first = client.post(path, json={"kind": "feature", "text": UI})
        assert first.status_code == 200, first.text
        assert first.json()["pending"] is False, "the quick judgment landed and was kept"
        held, release = _hold_kept_rows(engine, pid)
        try:
            assert held.rows >= 1, "the judgment was kept, and is now held"
            px._JUDGED_AT.clear()  # noqa: SLF001 — past the per-person window
            again, took = _timed(lambda: client.post(path, json={"kind": "feature", "text": UI}))
        finally:
            release()
    assert again.status_code == 200, again.text
    assert took < cap, f"the card read waited {took:.1f}s on a kept row (cap {cap:.1f}s)"
    assert again.json()["pending"] is False, "the kept judgment is still read, as it is"
    assert len(slow_model.calls) == 1, "no second model call: the kept judgment answered"


def test_a_read_by_rule_is_bounded_on_every_lock():
    """The rule's read (the card's, the proposal in hand) sets a lock timeout under its cap."""
    assert step_staffing.READ_LOCK_TIMEOUT_MS / 1000 < start_card_staffing.READ_WAIT_SECONDS
    import inspect

    src = inspect.getsource(step_staffing._settle)  # noqa: SLF001
    assert "SET LOCAL lock_timeout" in src and "if decide is None" in src
    kept = inspect.getsource(step_staffing.stored_proposal)
    assert "FOR UPDATE SKIP LOCKED" in kept


def test_helms_read_is_bounded_from_its_start(world, client, project, monkeypatch):
    """The model gets what is left of READ_SECONDS after the graph and the issue were read."""
    from boss_engine.services import agent_service
    from boss_engine.services.project_experience import understanding

    assert understanding.READ_SECONDS <= 15.0
    real_area = understanding.code_area
    seen: dict = {}

    def slow_area(*a, **k):
        time.sleep(1.0)
        return real_area(*a, **k)

    def turn(connection, settings, project_id, **kw):
        seen["seconds"] = kw["seconds"]

        class NoModel:
            status, action, arguments, refused, error, by = (agent_service.NO_MODEL, None, {},
                                                             "turn has run out", "", {})
        return NoModel()

    monkeypatch.setattr(understanding, "code_area", slow_area)
    monkeypatch.setattr(understanding, "turn", turn)
    with world.acting_as(world.ctx(world.owner)):
        r = client.post(f"/v1/projects/{project}/work/understand",
                        json={"kind": "feature", "text": UI})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "no_model"
    assert r.json()["why"] == "Helm took too long"
    assert seen["seconds"] <= understanding.READ_SECONDS - 0.9, seen
