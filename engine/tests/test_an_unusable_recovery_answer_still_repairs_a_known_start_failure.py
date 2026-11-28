"""An unusable recovery answer is kept, and a known start failure is still repaired.

Enterprise validation, November 27 replay: the Recipe Box preview failed on a missing Next.js
production build. The recovery agent "returned an unusable structured answer", BOSS handed the
step to a person without starting an app repair, and the model's own answer was not kept, so
nobody could say why it was refused. Now the answer is kept (redacted, capped) on the decision
and its event, and a cause BOSS knows how to repair — missing build output, missing virtualenv
or dependencies, the wrong port — is repaired on the app's branch instead of handed off.
"""
from __future__ import annotations

import pytest

from boss_engine.services import agent_decision as ad
from boss_engine.services import step_recovery as sr

NEXT_MISSING = ("the app exited (code 1) before serving HTTP: Error: Could not find a production "
                "build in the '.next' directory. Try building your app with 'next build' before "
                "starting the production server.")
VENV_MISSING = ("the app exited (code 127) before serving HTTP: sh: 1: .venv/bin/python: "
                "not found")
WRONG_PORT = ("the app is listening on 5000, expected $PORT (41234): it did not answer HTTP on "
              "the port BOSS assigned.")
SECRET = "sk-" + "abcdefghijklmnopqrstuvwxyz0123456789ABCD"
UNUSABLE = f'I would repair it. {{"action": "fix the app", "note": "use {SECRET}"'


def _preview_failure(why: str) -> dict:
    return {"build_run_id": "crun_1", "preview_id": "prev_1", "headline": why, "why": why,
            "phase": "preview", "status": "failed", "reason_code": "boot_crash"}


@pytest.fixture
def offline(monkeypatch):
    """decide() with no database: its budget, read tools and event are the seams."""
    events: list[dict] = []
    monkeypatch.setattr(sr, "limits", lambda *_a, **_k: {"budget_usd_micros": 1_000_000})
    monkeypatch.setattr(sr, "budget_left", lambda *_a, **_k: (True, ""))
    monkeypatch.setattr(sr, "spent", lambda *_a, **_k: 0)
    monkeypatch.setattr(sr, "_read_tools", lambda *_a, **_k: (None, None))
    monkeypatch.setattr(sr, "emit_event", lambda *a, **_k: events.append(a[-1]) or "evt")
    monkeypatch.setattr(sr, "recovery_threshold", lambda *_a, **_k: 0.7)
    return events


def _unusable(*_a, **_k):
    return {"decision": None, "refused": "not the JSON object asked for",
            "answered": ad.answered_text(UNUSABLE), "cost_usd_micros": 12, "turns": 3,
            "by": {"engine": "codex", "model": "stub", "source": "routed"}}


def _decide(why: str, *, state: dict | None = None) -> dict:
    return sr.decide(object(), object(), project_id="p", run_id="wfr_1", step_id="preview",
                     kind="preview", evidence={"failure": _preview_failure(why)},
                     state=state if state is not None else {},
                     agent={"name": "Helm", "role": "engineer"}, adapter=object())


def test_a_missing_next_build_is_repaired_when_the_answer_is_unusable(monkeypatch, offline):
    monkeypatch.setattr(sr, "ask_model", _unusable)
    entry = _decide(NEXT_MISSING)
    assert entry["action"] == sr.FIX_APP, entry
    assert entry["known_cause"] == "missing_build_output"
    assert "next build" in entry["note"]
    assert entry["by"]["source"] == "known start failure"
    assert "unusable" in entry["reasoning"]


def test_the_models_unusable_answer_is_kept_redacted_on_the_decision(monkeypatch, offline):
    monkeypatch.setattr(sr, "ask_model", _unusable)
    entry = _decide(NEXT_MISSING)
    assert "I would repair it" in entry["model_answer"]
    assert SECRET not in entry["model_answer"]
    assert "I would repair it" in offline[-1]["model_answer"]
    assert SECRET not in offline[-1]["model_answer"]


def test_an_unknown_cause_still_goes_to_a_person_and_says_why(monkeypatch, offline):
    monkeypatch.setattr(sr, "ask_model", _unusable)
    entry = _decide("the app exited (code 1) before serving HTTP: TypeError: x is undefined")
    assert entry["action"] == sr.ASK_PERSON
    assert "unusable" in entry["question"] and "changed nothing" in entry["question"]
    assert "I would repair it" in entry["model_answer"]


def test_a_known_repair_that_did_not_hold_is_not_tried_again(monkeypatch, offline):
    monkeypatch.setattr(sr, "ask_model", _unusable)
    state: dict = {}
    first = _decide(NEXT_MISSING, state=state)
    assert first["action"] == sr.FIX_APP
    again = _decide(NEXT_MISSING, state=state)
    assert again["action"] == sr.ASK_PERSON, again


@pytest.mark.parametrize("why,cause", [
    (NEXT_MISSING, "missing_build_output"),
    (VENV_MISSING, "missing_dependencies"),
    ("ModuleNotFoundError: No module named 'pandas'", "missing_dependencies"),
    ("Error: Cannot find module 'express'", "missing_dependencies"),
    ("sh: 1: tsc: not found", "missing_dependencies"),
    (WRONG_PORT, "wrong_port"),
])
def test_each_known_start_failure_has_its_repair(why, cause):
    failure = _preview_failure(why)
    signature, _pattern = sr.cause_signature("preview", failure)
    got = sr.known_start_repair("preview", failure, allowed=sr.KINDS["preview"], last={},
                                signature=signature)
    assert got and got["action"] == sr.FIX_APP and got["known_cause"] == cause, got
    assert got["note"]


@pytest.mark.parametrize("why", [
    "Error: Cannot find module './routes/missing'",       # the app's own code: the model's call
    "the app needs a secret only you can set: PAYMENTS_API_KEY",
    "getaddrinfo EAI_AGAIN res-db",
])
def test_anything_else_is_not_repaired_on_a_pattern(why):
    failure = _preview_failure(why)
    signature, _ = sr.cause_signature("preview", failure)
    assert sr.known_start_repair("preview", failure, allowed=sr.KINDS["preview"], last={},
                                 signature=signature) is None


def test_no_fix_is_chosen_where_fixing_the_app_is_not_allowed():
    failure = _preview_failure(NEXT_MISSING)
    signature, _ = sr.cause_signature("preview", failure)
    assert sr.known_start_repair("preview", failure, allowed=(sr.RETRY, sr.ASK_PERSON),
                                 last={}, signature=signature) is None


class _Garbage:
    """A model that never answers with the JSON object, through either decision path."""

    def __init__(self):
        self.calls = 0

    def create_text_response(self, prompt, system_prompt=None):
        self.calls += 1
        return UNUSABLE + " " + "x" * 9000

    def create_chat_completion(self, messages, tools=None, **_k):
        self.calls += 1
        return {"role": "assistant", "content": UNUSABLE + " " + "x" * 9000}, {"model": "stub"}


def test_the_decision_keeps_the_refused_answer_capped_on_both_paths(monkeypatch):
    candidates = [ad.Candidate("fix_app", "repair the app"), ad.Candidate("ask_person", "ask")]
    model = _Garbage()
    got = ad.decide(None, object(), "p", situation="a preview failed", message="decide",
                    candidates=candidates, check=lambda answer, corpus: "", adapter=model,
                    min_confidence=0.0)
    assert got.status == ad.NO_MODEL and got.refused
    assert got.answered.startswith("I would repair it") and SECRET not in got.answered
    assert len(got.answered) <= ad.ANSWERED_CAP + 10
    assert got.to_dict()["answered"] == got.answered
    for kernel in ("1", "0"):
        monkeypatch.setenv("BOSS_KERNEL_DECISIONS", kernel)
        read = ad.ReadPhase(tools=[], run=None, max_turns=3, max_usd_micros=100_000,
                            result_chars=2000, reserve_format_retry=True)
        got = ad.decide(None, object(), "p", situation="a preview failed", message="decide",
                        candidates=candidates, check=lambda answer, corpus: "", adapter=_Garbage(),
                        min_confidence=0.0, read=read)
        assert got.status == ad.NO_MODEL, (kernel, got)
        assert got.answered.startswith("I would repair it"), (kernel, got.answered[:80])
        assert SECRET not in got.answered
