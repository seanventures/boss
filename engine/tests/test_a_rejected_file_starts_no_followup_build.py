"""A file the repository's checker still rejects is the INPUT's to fix (video 2 chain,
2026-12-02): the bad tenant file broke the repo's own Go tests, the build's finalize deferred
"2 existing tests failing" and started "Follow-up: deferred review findings" while the
onboarding run was being rejected. A remediation whose checker reports open P0/P1 findings
starts no follow-up; a checker that could not run is not a rejection; other builds are not
judged by this rule."""
from boss_engine.services import governed_code_task_service as g

REMEDIATION = {"input": "config/tenants/lumen-pay.yaml", "output": "config/tenants/lumen-pay.yaml"}


def _rec(**kw):
    return {"findings": [], "error": None, **kw}


def test_open_blocking_findings_reject_the_input():
    rec = _rec(findings=[{"status": "open", "severity": "P0"}])
    assert g._remediation_rejects_input(REMEDIATION, rec) is True


def test_a_passing_or_unvalidated_file_is_not_rejected():
    assert g._remediation_rejects_input(REMEDIATION, _rec()) is False
    assert g._remediation_rejects_input(REMEDIATION, _rec(
        error="the validator's output on the input is not a report",
        could_not_run={"phase": "before", "reason": "no network"})) is False
    assert g._remediation_rejects_input(REMEDIATION, None) is False


def test_only_a_remediation_is_judged():
    rec = _rec(findings=[{"status": "open", "severity": "P1"}])
    assert g._remediation_rejects_input(None, rec) is False
    assert g._remediation_rejects_input(REMEDIATION, {**rec, "kind": "repo_check"}) is False


def test_the_finalize_consults_it_before_any_followup():
    import inspect

    src = inspect.getsource(g._run_governed_code_task)
    guard = src.index("_remediation_rejects_input(_remediation")
    assert guard < src.index("_spawn_deferred_findings_task(")


def test_a_remediation_never_starts_a_followup_for_review_notes():
    """Round 3 (live engine): two reviewer nits on the partner's CORRECT file started a paid
    follow-up that edited lines no checker finding asked for. Any remediation's deferred
    review findings are listed, never built by BOSS on its own."""
    import inspect

    src = inspect.getsource(g._run_governed_code_task)
    guard = src.index("elif deferred_findings and _followup_ok and _remediation:")
    assert guard < src.index("_spawn_deferred_findings_task(")
    block = src[guard:guard + 1200]
    assert "_followup_ok = False" in block and "code_task.followup_skipped" in block
