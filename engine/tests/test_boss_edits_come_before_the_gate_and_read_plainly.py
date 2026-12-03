"""BOSS'S OWN EDITS COME BEFORE THE GATE, AND THE PANEL SAYS THEM PLAINLY (video 2, laptop run 7).

The integration path (a real build that reverts an edit and opens its PR) is
test_a_reverted_edit_still_ships_through_the_gate. These pin the rules beside it:

  * the minimal-diff revert, the autofix policy and the no-loosening rule run in ONE place,
    before the implement loop's verify, and the later fidelity check shapes the same way;
  * a re-verify of a tree that changed after the gate is judged like the gate: config-only or
    failures the base commit has too never block (only a caused failure does);
  * what BOSS undid stays on the record after the second check, for the PR and the card;
  * the run panel never shows a code file, a hunk id or a hash, and never cuts a word.
"""
from __future__ import annotations

import inspect

from boss_engine.services import governed_code_task_service as gov
from boss_engine.services import input_fidelity, step_recovery

RAW = ("BOSS's post-review revert of an unrequested edit (re-quoting '/v1/payments' in "
       "config/tenants/lumen-pay.yaml, hunk h-02) ran after the gate test's tree hash was "
       "captured, so the verified tree (18d3f9832e8a) no longer matches the current tree "
       "(9fb1c3846490), tripping gate_integrity.py's re-verification check")


def test_boss_shapes_the_file_before_the_verify_in_one_place():
    src = inspect.getsource(gov._run_governed_code_task)
    loop = src[src.index("for attempt in range(implement_attempts(max_repair)):"):]
    assert loop.index("_shape_remediation_tree(engine, run_id, root, _remediation, sandbox)") \
        < loop.index("test_result = _run_verify()")
    shaping = inspect.getsource(gov._shape_remediation_tree)
    for step in ("enforce_autofix(", "enforce_no_loosening(", "enforce_minimal("):
        assert step in shaping
    assert "_shape_remediation_tree(" in inspect.getsource(gov._fidelity_check)
    assert "enforce_minimal(" not in inspect.getsource(gov._fidelity_check)


def test_a_reverify_is_judged_like_the_gate():
    src = inspect.getsource(gov._run_governed_code_task)
    barrier = src[src.index("def _suite_not_the_changes("):src.index("if _gate_tracker.verified_tree_sha:")]
    assert "classify_against_base(" in barrier and "_config_only" in barrier
    assert "_reverify_ok = tests_passed or _suite_not_the_changes(last_verify_output)" in barrier
    assert "if not _reverify_ok:" in barrier and "if not tests_passed:\n" not in barrier


def test_what_boss_undid_survives_the_second_check(tmp_path):
    c = {"input": "a.yaml", "output": "a.yaml", "_input_text": "x: 1\n"}
    (tmp_path / "a.yaml").write_text("x: 1\n")
    rec = {"fixes": [], "findings": []}
    c["_minimal_reverted"] = [{"hunk": "h-02", "line": 9, "before": "  - path: /v1/payments",
                               "after": '  - path: "/v1/payments"', "why": "a re-spelling"}]
    out = input_fidelity.enforce_minimal(tmp_path, c, rec, None)
    assert out["minimal_reverted"] == c["_minimal_reverted"]
    assert "kept the partner's `- path: /v1/payments`" in input_fidelity.pr_section(out)


def test_the_panel_says_it_plainly():
    assert input_fidelity.reverted_words(
        [{"before": "  - path: /v1/payments", "after": '  - path: "/v1/payments"'}]) == \
        "BOSS undid 1 unrequested edit to the partner's file (a quote change on /v1/payments)"
    said = step_recovery.plain_cause(RAW)
    for raw in ("h-02", ".py", ".yaml", "18d3f98", "9fb1c38", "lumen-pay"):
        assert raw not in said, raw
    assert said.endswith("…") or said.endswith("check")
    assert not step_recovery.plain_cause("x " * 200).endswith(" …")
    line = step_recovery.sentence("Helm", {"cause": RAW, "action": step_recovery.FIX_BOSS})
    assert "gate_integrity.py" not in line and "hunk" not in line
