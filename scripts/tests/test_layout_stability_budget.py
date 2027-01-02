"""The layout stability guard bites (console-no-jank, 2027-01-02).

The operator watched recordings of the console: "many screens just show loading, and content
shakes" as panels arrive. tests/e2e/layout_stability/cls.py scores each key page's layout shift
the way Chrome does, and the core smoke's console walk fails a key page over the budget. These
tests hold the scoring and the wiring without a browser or a stack.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests"))

from e2e.layout_stability import cls  # noqa: E402


def shift(t: float, v: float, *src: str, inp: bool = False) -> dict:
    return {"t": t, "v": v, "input": inp, "src": list(src)}


def test_the_budget_is_chromes_good_line_and_the_target_is_tighter():
    assert cls.BUDGET == 0.1
    assert cls.TARGET == 0.05


def test_a_page_that_never_moves_scores_zero():
    assert cls.score([]) == 0.0


def test_shifts_close_together_add_up_in_one_window():
    assert cls.score([shift(100, 0.03), shift(600, 0.04), shift(1200, 0.05)]) == 0.12


def test_a_quiet_second_starts_a_new_window_and_the_largest_window_counts():
    # 0.03 + 0.04 in the first window; 2 s of quiet; 0.06 alone in the second
    assert cls.score([shift(0, 0.03), shift(500, 0.04), shift(2600, 0.06)]) == 0.07


def test_a_window_is_at_most_five_seconds_long():
    steady = [shift(t, 0.02) for t in range(0, 8000, 800)]   # one every 0.8 s for 8 s
    assert cls.score(steady) < sum(s["v"] for s in steady)
    assert cls.score(steady) == round(0.02 * 7, 4)          # 0, 0.8 ... 4.8 s: seven shifts


def test_a_shift_right_after_a_press_is_not_counted():
    assert cls.score([shift(100, 0.5, inp=True), shift(200, 0.01)]) == 0.01


def test_a_failure_names_what_moved_most():
    r = {"supported": True, "cls": 0.14, "shifts": 2,
         "movers": cls.movers([shift(0, 0.1, "div#command-center"), shift(300, 0.04, "nav#bx-strip")])}
    said = cls.verdict("command_center", r)
    assert "0.14" in said and "over the 0.1 budget" in said
    assert said.index("div#command-center") < said.index("nav#bx-strip")


def test_within_budget_or_unmeasurable_is_not_a_failure():
    assert cls.verdict("x", {"supported": True, "cls": 0.1, "movers": []}) == ""
    assert cls.verdict("x", {"supported": False, "cls": None, "movers": []}) == ""


def test_the_core_smoke_walk_watches_and_fails_the_key_pages():
    smoke = (ROOT / "tests/e2e/core/smoke.py").read_text()
    assert "layout_cls.install(self.context)" in smoke
    assert "layout_cls.verdict(page.name, shift)" in smoke
    names = set(re.findall(r'a\("([a-z_]+)"', smoke))
    keys = set(re.findall(r'"([a-z_]+)"', smoke[smoke.index("LAYOUT_KEY_PAGES = "):smoke.index("def console_pages")]))
    assert keys and keys <= names, f"a key page the walk never opens: {sorted(keys - names)}"
    assert {"command_center", "projects", "project", "build_detail", "workflows", "approvals", "setup"} <= keys


def test_the_standalone_walk_covers_every_key_page_the_operator_named():
    from e2e.layout_stability import run

    names = {p.name for p in run.key_pages()}
    assert {"command_center", "projects", "project", "build", "meetings", "decisions",
            "prd_review", "setup", "workflows"} <= names
    assert {n for n in names if n.startswith("project_")} >= {"project_work", "project_runs", "project_settings"}
