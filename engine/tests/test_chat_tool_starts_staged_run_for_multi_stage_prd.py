"""The chat tool `request_meeting` ends in the same shared core (`convene_prd_meeting_core`) the
REST route uses, so approving a 2+-stage PRD it convened must take the same staged-run path —
never a second resolver, never a second parse of the plan.

Part 1 checks the tool really calls the shared core (so it cannot drift onto its own routing).
Part 2 checks the approval seam itself: `_start_code_task_after_prd` calls
`spec_gate.staged_plan_for_decision` and, for a 2+-stage plan, starts the staged run instead of
reaching `launch_prd_build` / `extend_run_of_prd` at all.

Criterion: #4 (staged run starts for the chat tool path), #5 (ceiling enforced), #6 ("the one
seam" — no second routing path).
"""
from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from boss_engine.services import decisions, meeting_service as ms
from boss_engine.services import spec_gate
from boss_engine.tools.builtin import _register_write_tools
from boss_engine.tools.registry import ToolRegistry


def _request_meeting_tool():
    reg = ToolRegistry()
    _register_write_tools(reg)
    return reg.get("request_meeting") if hasattr(reg, "get") else reg._tools["request_meeting"]


class _Ctx:
    settings = budget = intake = jobs = None

    @contextmanager
    def begin(self):
        yield None


class TestTheChatToolGoesThroughTheSharedConveneCore:
    def test_request_meeting_calls_convene_prd_meeting_core(self, monkeypatch):
        captured = {}

        def _convene(_connection, **kwargs):
            captured.update(kwargs)
            return {"run_id": "mrun_chat", "task_id": "tsk_chat"}

        monkeypatch.setattr(ms, "convene_prd_meeting_core", _convene)
        spec = _request_meeting_tool()
        result = spec.handler(_Ctx(), project_id="p", actor="agent",
                              args={"directive": "Build a sample store, staged."})
        assert result["status"] == "running"
        assert captured["project_id"] == "p"
        assert "Build a sample store, staged." in captured["directive"]


class _Conn:
    def __init__(self, log):
        self.log = log

    def execute(self, statement, params=None):
        self.log.append(("sql", str(statement), params))
        return SimpleNamespace(scalar=lambda: None, first=lambda: None)


@pytest.fixture
def harness(monkeypatch):
    log: list = []

    @contextmanager
    def fake_begin(_engine):
        yield _Conn(log)

    monkeypatch.setattr(decisions, "begin", fake_begin)
    monkeypatch.setattr(
        decisions, "emit_event",
        lambda _c, _p, kind, _a, _et, _eid, data: log.append(("event", kind, data)))
    return log


def _row(task_id="tsk_chat", project_id="p"):
    return {"id": "dec_chat", "project_id": project_id, "task_id": task_id}


def _recommendation(start_code_task=True):
    return {"tool": "publish_document", "start_code_task": start_code_task,
           "args": {"repo_subdir": "docs/prd"}}


class TestApprovingAChatConvenedMultiStagePrdStartsTheStagedRunAtTheSeam:
    def test_two_or_more_stages_starts_a_staged_run_not_the_legacy_launcher(
            self, harness, monkeypatch):
        svc = decisions.DecisionService.__new__(decisions.DecisionService)
        svc.settings = SimpleNamespace(auto_code_task_after_prd=True)
        svc.jobs = object()

        monkeypatch.setattr(spec_gate, "workflow_build_for_prd", lambda *a, **k: None)
        started = {"called_with": None}

        def _staged(connection, decision_row, recommendation):
            started["called_with"] = (decision_row["id"], recommendation)
            return {"workflow_run_id": "wfr_staged_1", "stage_count": 8}

        monkeypatch.setattr(spec_gate, "staged_plan_for_decision", _staged)

        never_called = {"launched": False}
        monkeypatch.setattr(
            decisions, "launch_prd_build",
            lambda *a, **k: never_called.__setitem__("launched", True))

        svc._start_code_task_after_prd(
            _Conn(harness), _row(), "op", _recommendation())

        assert started["called_with"] is not None
        assert not never_called["launched"], (
            "a 2+-stage decision must never also fall through to the single-task launcher")

    def test_exactly_one_stage_falls_through_to_todays_routing(self, harness, monkeypatch):
        """`staged_plan_for_decision` returns None for a 1-stage (or unstaged) plan, per the
        spec's criterion #11 — the function must then continue past the seam into the
        pre-existing routing instead of stopping, proved here by the very next thing that
        routing does (`new_work.require_app_choice`) actually being reached."""
        svc = decisions.DecisionService.__new__(decisions.DecisionService)
        svc.settings = SimpleNamespace(auto_code_task_after_prd=True)
        svc.jobs = object()

        monkeypatch.setattr(spec_gate, "workflow_build_for_prd", lambda *a, **k: None)
        monkeypatch.setattr(spec_gate, "staged_plan_for_decision", lambda *a, **k: None)
        monkeypatch.setattr(decisions, "extend_run_of_prd", lambda *a, **k: None)

        from boss_engine.services.project_experience import new_work

        reached = {"legacy_routing": False}

        def _require_app_choice(*_a, **_k):
            reached["legacy_routing"] = True
            raise new_work.AppChoiceNeeded([], "pick one")

        monkeypatch.setattr(new_work, "require_app_choice", _require_app_choice)

        svc._start_code_task_after_prd(
            _Conn(harness), _row(), "op", _recommendation())

        assert reached["legacy_routing"], (
            "a 1-stage decision must fall through past the staged seam into today's routing")
