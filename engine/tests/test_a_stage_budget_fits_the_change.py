"""A stage's time budget fits the change, and a stage that is working gets more time (G18).

The implement stage had one 25-minute budget whatever the change: an eight-package feature on
BOSS's own repository got what a one-file fix got, and a stage still streaming turns at minute
25 was stopped like a stalled one (stage_time_budget).
"""
from __future__ import annotations

import inspect

from boss_engine.services import governed_code_task_service as governed
from boss_engine.services import stage_time_budget as stb

BASE = 25 * 60


def test_a_small_change_keeps_the_configured_budget():
    assert stb.scaled_budget_seconds(BASE, files=3, packages=1) == BASE
    assert stb.scaled_budget_seconds(BASE) == BASE
    assert stb.scaled_budget_seconds(0, files=40, packages=8) == 0     # no budget stays none


def test_a_bigger_change_gets_more_time_up_to_a_bound():
    assert stb.scaled_budget_seconds(BASE, files=12, packages=1) == BASE + 4 * 120
    assert stb.scaled_budget_seconds(BASE, files=8, packages=3) == BASE + 2 * 300
    assert stb.scaled_budget_seconds(BASE, files=200, packages=20) == int(BASE * stb.MAX_SCALE)


def test_the_change_size_is_read_from_the_design():
    design = {"plan": "Edit `apps/api/app/main.py` and engine/boss_engine/services/jobs.py;\n"
                      "add engine/tests/test_jobs.py. Then apps/api/app/main.py again.",
              "packages": ""}
    assert stb.planned_change(design) == {"files": 3, "packages": 0}
    assert stb.planned_change(None) == {"files": 0, "packages": 0}


def test_a_stage_that_is_working_is_extended_and_a_silent_one_is_not():
    assert stb.may_extend(seconds_since_activity=30, extensions_used=0)
    assert not stb.may_extend(seconds_since_activity=stb.PROGRESS_WINDOW_SECONDS + 1,
                              extensions_used=0)
    assert not stb.may_extend(seconds_since_activity=None, extensions_used=0)
    assert not stb.may_extend(seconds_since_activity=5, extensions_used=stb.MAX_EXTENSIONS)


def test_the_implement_stage_uses_both():
    src = inspect.getsource(governed._run_governed_code_task)
    assert "_stage_time.scaled_budget_seconds(_impl_budget_base_s, **_impl_change)" in src
    body = src[src.index("def _impl_over_budget"):src.index("def _within_budget")]
    assert "_stage_time.may_extend(" in body and '"code_task.stage_extended"' in body
