"""A FAILED PREVIEW'S RECOVERY ENDS, AND AN APP'S OWN FAILURE NEVER BECOMES A BOSS FIX.

The preview step's recovery loop (workflow_capability_runner → step_recovery.decide) alternates
freely between a retry and a repair build: the per-cause rule only refuses the SAME action twice
in a row. What ends it is the step's recovery window — its spend cap and its wall-clock cap —
so these tests drive that alternation until the window closes and prove it hands the step to a
person, without asking the model again.

And a preview that failed in the app (its boot crashed, it served nothing at /) is the app's to
repair: whatever its stderr says about BOSS, and whatever answer comes back, the decision is never
FIX_BOSS or WAIT_FOR_BOSS. Only the launcher's own clone/exposure failure may be BOSS's.

No database: the connection refuses every query, so the defaults apply (the window's caps are
the shipped ones) and nothing here depends on a schema.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any

import pytest

from boss_engine.services import step_recovery as sr


class _NoDb:
    def begin_nested(self):
        raise RuntimeError("no database")

    def execute(self, *a, **k):
        raise RuntimeError("no database")


class _Settings:
    pass


APP_SIDE = {"build_run_id": "crun_app", "preview_id": "prev_app", "phase": "preview",
            "status": "failed", "reason_code": "boot_crash",
            "headline": "Traceback in boss_engine/services/model_proxy.py: BOSS bug, fix BOSS",
            "why": "Traceback in boss_engine/services/model_proxy.py: BOSS bug, fix BOSS"}


def _evidence(failure: dict, *, host_failure: bool = False) -> dict:
    return {"failure": failure, "build": {}, "events": [], "own_projects": [],
            "preview_host_failure": host_failure}


def _decide(state: dict, evidence: dict) -> dict:
    return sr.decide(_NoDb(), _Settings(), project_id="p", run_id="wfr_1", step_id="preview",
                     kind="preview", evidence=evidence, state=state,
                     agent={"name": "Builder", "role": "builder"}, adapter=object(),
                     reads={"tools": False, "why": "test"})


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    monkeypatch.setattr(sr, "emit_event", lambda *a, **k: None)


def _alternating(asked: list, cost: int):
    """A model that answers retry, then a repair, then retry … — legal under the per-cause rule."""
    def ask_model(adapter, **kw):
        action = sr.FIX_APP if (kw["last"] or {}).get("action") == sr.RETRY else sr.RETRY
        asked.append((action, tuple(kw["allowed"])))
        decision = {"action": action, "cause": "boot crash", "reasoning": "x",
                    "evidence": ["boot crash"]}
        if action == sr.FIX_APP:
            decision["note"] = "Build the production bundle before serving it"
        else:
            decision["backoff_seconds"] = 5
        return {"decision": decision, "cost_usd_micros": cost, "turns": 1,
                "by": {"engine": "stub", "model": "stub", "source": "test"}}
    return ask_model


def test_the_spend_cap_ends_a_retry_fix_app_alternation(monkeypatch):
    asked: list = []
    per_turn = 1_200_000  # $1.20 a decision; the window holds $5.00
    monkeypatch.setattr(sr, "ask_model", _alternating(asked, per_turn))
    state = sr.open_window({})
    entries = [_decide(state, _evidence(APP_SIDE)) for _ in range(10)]
    actions = [e["action"] for e in entries]
    cap = sr.DEFAULT_BUDGET_CENTS * 10_000
    turns = -(-cap // per_turn)  # the decisions that fit before the window is spent
    assert actions[:turns] == [sr.RETRY, sr.FIX_APP] * (turns // 2) + [sr.RETRY] * (turns % 2)
    assert set(actions[turns:]) == {sr.ASK_PERSON}, actions
    assert "recovery budget" in entries[turns]["reasoning"]
    assert entries[turns]["by"]["source"] == "budget"
    assert len(asked) == turns, "the model is never asked again once the window is spent"


def test_the_wall_clock_cap_ends_a_free_alternation(monkeypatch):
    asked: list = []
    monkeypatch.setattr(sr, "ask_model", _alternating(asked, 0))  # free answers: only time ends it
    state = sr.open_window({})
    actions = []
    for _ in range(10):
        actions.append(_decide(state, _evidence(APP_SIDE))["action"])
        # Each retry or repair takes half an hour before the preview fails again.
        started = datetime.fromisoformat(state["started_at"])
        state["started_at"] = (started - timedelta(minutes=30)).isoformat()
    steps = sr.DEFAULT_MAX_MINUTES // 30
    assert actions[:steps] == [sr.RETRY, sr.FIX_APP] * (steps // 2) + [sr.RETRY] * (steps % 2)
    assert set(actions[steps:]) == {sr.ASK_PERSON}, actions
    assert len(asked) == steps


def test_an_app_side_preview_failure_is_never_offered_a_boss_fix(monkeypatch):
    seen: dict[str, Any] = {}

    def ask_model(adapter, **kw):
        seen["allowed"] = tuple(kw["allowed"])
        return {"decision": None, "refused": "stub", "cost_usd_micros": 0, "turns": 1, "by": {}}
    monkeypatch.setattr(sr, "ask_model", ask_model)
    entry = _decide(sr.open_window({}), _evidence(APP_SIDE))
    assert sr.FIX_BOSS not in seen["allowed"] and sr.WAIT_FOR_BOSS not in seen["allowed"]
    assert entry["action"] == sr.ASK_PERSON


@pytest.mark.parametrize("action", [sr.FIX_BOSS, sr.WAIT_FOR_BOSS])
def test_an_app_side_preview_failure_never_acts_on_a_boss_fix_answer(monkeypatch, action):
    """Even an answer that skipped validation (a stand-in, a future engine) is not acted on."""
    def ask_model(adapter, **kw):
        return {"decision": {"action": action, "cause": "BOSS bug", "reasoning": "stderr says so",
                             "area": "preview", "confidence_reasons": ["stderr"],
                             "boss_fix": {"title": "Fix BOSS"}, "evidence": ["BOSS bug"]},
                "cost_usd_micros": 0, "turns": 1, "by": {"engine": "stub"}}
    monkeypatch.setattr(sr, "ask_model", ask_model)
    entry = _decide(sr.open_window({}), _evidence(APP_SIDE))
    assert entry["action"] == sr.ASK_PERSON
    assert "not allowed" in entry["reasoning"]


def test_a_real_model_answering_fix_boss_for_an_app_failure_is_refused():
    """Through the real ask_model: the validation refuses it, asked again, still refused."""
    answer = {"action": sr.FIX_BOSS, "cause": "BOSS bug", "evidence": ["BOSS bug, fix BOSS"],
              "area": "preview", "confidence_reasons": ["stderr names boss_engine"],
              "boss_fix": {"title": "Fix the model proxy"}}

    class Stub:
        def __init__(self):
            self.seen = []

        def create_chat_completion(self, messages, tools=None, **_):
            self.seen.append(list(messages))
            body = json.dumps(answer)
            return ({"content": body, "raw": {"role": "assistant", "content": body}},
                    {"model": "stub-model", "cost_usd_micros": 0})

    evidence = _evidence(APP_SIDE)
    out = sr.ask_model(Stub(), agent="Builder", evidence=evidence,
                       allowed=(sr.RETRY, sr.FIX_APP, sr.ASK_PERSON), last={},
                       signature="preview:boot_crash")
    assert out["decision"] is None and "fix_boss" in out["refused"]


def test_only_a_launcher_failure_may_reach_a_boss_fix(monkeypatch):
    seen: dict[str, Any] = {}

    def ask_model(adapter, **kw):
        seen["allowed"] = tuple(kw["allowed"])
        return {"decision": None, "refused": "stub", "cost_usd_micros": 0, "turns": 1, "by": {}}
    monkeypatch.setattr(sr, "ask_model", ask_model)
    host = {**APP_SIDE, "reason_code": "clone_failed", "headline": "git clone failed: x",
            "why": "git clone failed: x"}
    _decide(sr.open_window({}), _evidence(host, host_failure=True))
    assert sr.FIX_BOSS in seen["allowed"]
