"""A REPAIR ROUND, OR A PRICIER MODEL, ONLY FOR A FAILURE THE CHANGE CAUSED (video 2, run 6).

crun_2caf37b3 (Lumen Pay, corrected file): every attempt reported `tests_passed: false` for the
25 tests that fail on main too (its base compare said so: caused 0, pre_existing 25). With
`repair_max: 1` it ran THREE attempts and escalated the last to Opus — $1.51 of implement for a
file that needed one block. These hold:

  * one cap (`implement_attempts`): the first attempt plus repair_max, the escalation included;
  * `failure_caused` reads the same base compare as nothing_broke and the merge gate: a failure
    that is pre-existing or could not run here is never repaired or escalated; a remediation
    whose file needs no change is not a failure; a weakened test or an input-fidelity violation
    always is;
  * the loop asks it before another round and before any escalation.
"""
from __future__ import annotations

import inspect
from types import SimpleNamespace

from boss_engine.services import governed_code_task_service as gov

PRE_EXISTING = SimpleNamespace(caused=(), pre_existing=tuple(range(25)), environment=())
CAUSED = SimpleNamespace(caused=("northgate/cmd/gwlint::TestX",), pre_existing=(), environment=())
REMEDIATION = {"input": "config/tenants/lumen-pay.yaml"}


def _caused(**over):
    args = dict(tests_passed=False, impl_files=["config/tenants/lumen-pay.yaml"],
                tests_untouched=True, baseline=PRE_EXISTING, fidelity_ok=True,
                remediation=REMEDIATION)
    args.update(over)
    return gov.failure_caused(**args)


def test_the_cap_is_the_first_attempt_plus_repair_max_and_nothing_more():
    assert gov.implement_attempts(1) == 2
    assert gov.implement_attempts(0) == 1
    assert gov.implement_attempts(None) == 1
    assert gov.implement_attempts("x") == 1


def test_failures_the_base_commit_has_too_are_never_the_changes():
    assert _caused() is False                                     # run 6: 25 pre-existing
    assert _caused(baseline=CAUSED) is True
    assert _caused(baseline=None) is True                          # unknown counts as caused
    assert _caused(tests_passed=True) is False


def test_a_remediation_that_needs_no_change_is_not_a_failure_but_an_empty_build_is():
    assert _caused(impl_files=[]) is False
    assert _caused(impl_files=[], remediation=None) is True


def test_a_weakened_test_or_a_fidelity_violation_is_always_the_attempts_own():
    assert _caused(tests_untouched=False) is True
    assert _caused(fidelity_ok=False) is True


def test_the_loop_asks_it_before_another_round_and_before_any_escalation():
    src = inspect.getsource(gov._run_governed_code_task)
    loop = src[src.index("for attempt in range(implement_attempts(max_repair)):"):]
    loop = loop[:loop.index("stage_router.signal(\"implement\", \"tests_failed\")")]
    assert "max_repair + 2" not in src and "max_repair + 1" not in src
    assert "escalate_impl = (attempt == max_repair and attempt > 0 and _caused[0]" in loop
    assert "_caused[0] = (not ok) and failure_caused(" in loop
    # Not caused: the loop stops before a repair round (and before the router is told).
    assert loop.index("if not _caused[0]:") < loop.index("repair_attempts += 1")
    assert "code_task.repair_skipped" in loop
