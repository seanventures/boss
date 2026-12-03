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
from types import SimpleNamespace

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


REMEDIATION = {"input": "config/tenants/lumen-pay.yaml", "output": "config/tenants/lumen-pay.yaml",
               "validator": {"check": "python3 tools/tenantlint.py {file} --json"}}
PRE_EXISTING = SimpleNamespace(caused=(), pre_existing=("tests/test_x.py::test_gw",), environment=())
CAUSED = SimpleNamespace(caused=("tests/test_x.py::test_paths",), pre_existing=(), environment=())


def _ships(*, passed=False, base=PRE_EXISTING, paths=("config/tenants/lumen-pay.yaml",),
           lane=True, tmp=None):
    seen = []

    def classify(output):
        seen.append(output)
        if isinstance(base, Exception):
            raise base
        return base

    return gov.reverify_ships(passed=passed, output="FAILED tests/test_x.py::test_gw",
                              remediation=REMEDIATION, config_only_lane=lane,
                              landing_paths=list(paths), root=tmp, classify=classify), seen


def test_a_reverify_whose_failures_are_all_on_base_ships_and_a_caused_one_blocks(tmp_path):
    # Not config-only (a code file landed): the base compare decides.
    code = ("config/tenants/lumen-pay.yaml", "src/gateway.py")
    ok, seen = _ships(base=PRE_EXISTING, paths=code, tmp=tmp_path)
    assert ok is True and seen, "pre-existing failures only: it ships, and the base was asked"
    blocked, _ = _ships(base=CAUSED, paths=code, tmp=tmp_path)
    assert blocked is False, "a failure the change caused blocks"
    unknown, _ = _ships(base=None, paths=code, tmp=tmp_path)
    assert unknown is False and _ships(base=RuntimeError("x"), paths=code, tmp=tmp_path)[0] is False
    assert _ships(passed=True, base=CAUSED, paths=code, tmp=tmp_path)[0] is True


def test_config_only_is_read_from_the_tree_that_lands(tmp_path):
    # The config file alone landed: its checker is its gate, the suite is not.
    ok, seen = _ships(base=CAUSED, tmp=tmp_path)
    assert ok is True and not seen
    # A code file landed after the gate: no longer config-only, the caused failure blocks.
    blocked, seen = _ships(base=CAUSED, paths=("config/tenants/lumen-pay.yaml", "src/gw.py"),
                           tmp=tmp_path)
    assert blocked is False and seen
    # Not the config-only lane at all: the base compare decides.
    assert _ships(base=CAUSED, lane=False, tmp=tmp_path)[0] is False


def test_the_barrier_asks_reverify_ships_with_the_landing_diff():
    src = inspect.getsource(gov._run_governed_code_task)
    barrier = src[src.index("_integrity = _gate_tracker.check_integrity("):
                  src.index("if _gate_tracker.verified_tree_sha:")]
    assert "_reverify_ok = reverify_ships(" in barrier
    assert "landing_paths=[p for p, _c in _landing_pairs_check" in barrier
    assert "if not _reverify_ok:" in barrier and "impl_files" not in barrier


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
