"""HELM'S BUDGET FITS A REAL MODEL (demo run 2027-01-01, laptop install).

"Talk it through" in New work timed out with no question asked, and Add a project's "Helm is
reading your brief…" ran out, while builds on the same model completed. The model was fine: the
budget was not. On that laptop, routed to a coding CLI's login, a structured brief decision took
3-43 s (llm_calls, stage agent_decision), and the reads before the model spent 8-21 s more on a
loaded host. New work's read was bounded at 15 s (the model was left 7 s: "the turn's time ran out
while the model was still working (7s for this call)"), Add a project's at 45 s (24 s left).

One number now bounds every brief box, and it is sized from that measurement.
"""
from __future__ import annotations

import time

from boss_engine.services.project_experience import add_project, understanding

#: The slowest structured brief decision measured on a real laptop install (seconds).
MEASURED_SLOWEST_DECISION_S = 43.0
#: The longest the reads before the model took there (code graph, issue, roster), seconds.
MEASURED_SLOWEST_READS_S = 21.0


def test_one_budget_bounds_every_brief_box():
    assert understanding.READ_SECONDS == understanding.HELM_READ_SECONDS
    assert understanding.TURN_SECONDS == understanding.HELM_READ_SECONDS
    assert add_project.WAIT_S == understanding.HELM_READ_SECONDS
    # add_project.understand's default is the same budget.
    import inspect

    assert inspect.signature(add_project.understand).parameters["seconds"].default == add_project.WAIT_S


def test_the_budget_fits_the_slowest_measured_model_answer():
    assert understanding.HELM_READ_SECONDS >= MEASURED_SLOWEST_DECISION_S
    # The model's share after the reads still fits a typical (median 12 s) CLI answer.
    assert understanding.HELM_READ_SECONDS - MEASURED_SLOWEST_READS_S >= 30.0


def test_a_slow_model_still_answers_the_new_work_read(monkeypatch):
    """A model that takes most of the budget still answers: the turn is handed what is left of
    READ_SECONDS, never a shorter fixed slice. Scaled down so the test runs in a second."""
    scale = 20.0
    monkeypatch.setattr(understanding, "READ_SECONDS", understanding.HELM_READ_SECONDS / scale)
    handed: dict = {}

    def fake_turn(*_a, seconds, **_k):
        handed["seconds"] = seconds
        time.sleep(MEASURED_SLOWEST_DECISION_S / scale)

        class Decision:
            status, action, arguments, by, refused, error = "decided", "brief", {
                "title": "Sticky notes bigger on a phone", "what_changes": "Bigger notes.",
                "area": [], "done_when": ["notes are bigger on a 375 px screen"],
                "risk": "low"}, {}, "", ""
        return Decision()

    monkeypatch.setattr(understanding, "turn", fake_turn)
    monkeypatch.setattr(understanding, "agents", lambda *_a, **_k: {})
    monkeypatch.setattr(understanding, "repos", lambda *_a, **_k: [])
    monkeypatch.setattr(understanding, "code_area", lambda *_a, **_k: {
        "indexed": False, "files": [], "tables": []})
    import boss_engine.services.project_experience.common as common

    monkeypatch.setattr(common, "project_row", lambda *_a, **_k: {"name": "Idea Wall"})
    out = understanding.understand(None, object(), "p1", actor="owner", kind="feature",
                                   words="make the sticky notes bigger on a phone",
                                   seconds=understanding.READ_SECONDS)
    assert handed["seconds"] > MEASURED_SLOWEST_DECISION_S / scale, handed
    assert out["status"] != "no_model", out
    assert out["brief"]["title"] == "Sticky notes bigger on a phone"
