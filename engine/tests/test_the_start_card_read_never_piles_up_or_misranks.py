"""The start card's walk gaps N-4, N-5 and N-6 (2026-12-08). No database.

N-4  two staffing reads answered 503 while a brief was typed. Each read could start a model
     judgment on its own thread that holds a pooled connection for the whole model call, a
     second read of the SAME prompt started a second judgment, and the read itself waited up
     to JUDGE_SECONDS: typing piled them up until the identity check could not get a connection
     (fail closed: 503). Now one judgment per start is in flight (a second caller joins it),
     a card's read starts none while every slot is busy, and the read waits only
     READ_WAIT_SECONDS before answering by rule with `pending`.
N-5  the consent sheet named "Software Engineer" twice: the 409's agents, once per build step.
N-6  Create from template ranked "AI-Generated Code Security Auditor" BEST for More tests: the
     prompt's words beat the step's kind of work.
"""
from __future__ import annotations

import inspect
import threading
import time
import types
from pathlib import Path

import pytest

from boss_engine.identity import consent
from boss_engine.services import start_card_staffing as card_mod
from boss_engine.services import step_staffing as T4

ROOT = Path(__file__).resolve().parents[2]
SETTINGS = types.SimpleNamespace(step_staffing_enabled=True, step_staffing_judgment_enabled=True,
                                 start_card_agents_enabled=True,
                                 specpack_root=str(ROOT / "packages" / "specpack"))
RUN_INPUT = {"title": "Add SLA timers", "directive": "Add SLA timers to helpdesk tickets"}


@pytest.fixture(autouse=True)
def _clean_registry():
    T4._STARTING.clear()
    yield
    T4._STARTING.clear()


# ── N-4 ──────────────────────────────────────────────────────────────────────────────────────


def test_one_judgment_per_start_in_flight_a_second_caller_joins_it(monkeypatch):
    calls: list[str] = []
    release = threading.Event()

    def slow_settle(engine, settings, project_id, brief, *, workflow_key, work_class, decide):
        calls.append(brief)
        release.wait(5)
        return {"steps": {}, "model": {"status": "decided"}, "settled": "start_door"}

    monkeypatch.setattr(T4, "_settle", slow_settle)
    answers: list = []

    def read() -> None:
        answers.append(T4.settle_for_start(None, SETTINGS, "p1", run_input=RUN_INPUT,
                                           wait_s=0.05, only_if_free=True))

    readers = [threading.Thread(target=read) for _ in range(4)]
    for t in readers:
        t.start()
    for t in readers:
        t.join(5)
    assert answers == [None] * 4                     # nobody waited past wait_s
    assert len(calls) == 1                           # ONE model judgment, not four
    assert T4.judgments_in_flight() == 1
    release.set()
    # The landed judgment is what the next read of the same start gets (it joins, not re-asks).
    deadline = time.monotonic() + 5
    while T4.judgments_in_flight() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert T4.judgments_in_flight() == 0             # the slot is freed when it lands


def test_a_card_read_starts_no_judgment_while_every_slot_is_busy(monkeypatch):
    called: list[str] = []
    monkeypatch.setattr(T4, "_settle", lambda *a, **k: called.append("x") or {"steps": {}})
    busy = threading.Thread(target=lambda: None)
    for i in range(T4.MAX_JUDGMENTS):
        T4._STARTING[("other", "", "", str(i))] = (busy, {})
    assert T4.settle_for_start(None, SETTINGS, "p1", run_input=RUN_INPUT, wait_s=1.0,
                               only_if_free=True) is None
    assert called == []
    # Start's own door (not only_if_free) still judges: it is never refused a judgment.
    got = T4.settle_for_start(None, SETTINGS, "p1", run_input=RUN_INPUT, wait_s=2.0)
    assert called == ["x"] and got == {"steps": {}}


def test_the_card_read_never_waits_on_the_model_it_answers_by_rule_pending(monkeypatch):
    seen: dict = {}

    def settle_for_start(engine, settings, project_id, **kw):
        seen.update(kw)
        return None                                  # still being judged

    monkeypatch.setattr(T4, "settle_for_start", settle_for_start)
    monkeypatch.setattr(T4, "_settle", lambda *a, **k: {"steps": {}, "settled": "rule"})
    proposal, pending = card_mod._proposal(None, SETTINGS, "p1", RUN_INPUT, workflow_key="",
                                           work_class="new_app", may_judge=True,
                                           wait_s=card_mod.READ_WAIT_SECONDS)
    assert seen["only_if_free"] is True
    assert seen["wait_s"] <= card_mod.READ_WAIT_SECONDS < T4.JUDGE_SECONDS
    assert proposal == {"steps": {}, "settled": "rule"} and pending is True
    default = inspect.signature(card_mod.card).parameters["wait_s"].default
    assert default == card_mod.READ_WAIT_SECONDS


# ── N-5 ──────────────────────────────────────────────────────────────────────────────────────


class _NamesDb:
    def execute(self, _sql, params):
        name = {"agt_se": "Software Engineer", "agt_qa": "QA"}.get(params["i"])
        return types.SimpleNamespace(scalar=lambda: name)


def test_a_consent_body_names_each_agent_once():
    P = types.SimpleNamespace
    rows = consent.agent_rows(_NamesDb(), [P(agent_id="agt_se", role_key="software_engineer"),
                                           P(agent_id="agt_qa", role_key="qa"),
                                           P(agent_id="agt_se", role_key="software_engineer")])
    assert [r["id"] for r in rows] == ["agt_se", "agt_qa"]
    assert [r["name"] for r in rows] == ["Software Engineer", "QA"]


def test_every_consent_body_builds_its_agents_through_agent_rows():
    source = inspect.getsource(consent)
    assert source.count('"agents": agent_rows(db, agents)') == 3
    assert '"agents": [{"id": p.agent_id' not in source


# ── N-6 ──────────────────────────────────────────────────────────────────────────────────────

BRIEF = ("Add an AI assistant that drafts replies to helpdesk tickets, and review the AI "
         "generated code")
KIN = {"qa", "security_reviewer"}


def _names(step_key: str, role: str) -> list[str]:
    step = {"id": step_key, "captain": role, "binding": {"capability": step_key}}
    return [t["name"] for t in card_mod.templates_for(SETTINGS, BRIEF, KIN, set(), step=step,
                                                      role=card_mod._own_role(step))]


def test_a_test_step_offers_test_templates_before_a_security_auditor():
    names = _names("more_tests", "qa")
    assert names and names[0] == "Test Automation Engineer"
    if "AI-Generated Code Security Auditor" in names:
        assert names.index("Test Automation Engineer") < names.index(
            "AI-Generated Code Security Auditor")


def test_a_security_step_still_offers_security_templates_first():
    step = {"id": "security_review", "captain": "security_reviewer",
            "binding": {"capability": "security_review"}}
    offered = card_mod.templates_for(SETTINGS, BRIEF, KIN, set(), step=step,
                                     role=card_mod._own_role(step))
    assert offered and offered[0]["division"] == "Security"
    assert all(t["role_key"] == "security_reviewer" for t in offered)
    assert "Test Automation Engineer" not in [t["name"] for t in offered]
