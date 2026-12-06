"""T10's nav budget after T12 (BOSSAPP-1575): each project job is one press from the project page.

The journeys themselves walk a real stack (`scripts/e2e.sh budget --project <id>`); this pins what
they press, what they wait for, and that a breach fails the budget.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # tests/, as run.py imports `e2e.*`

from e2e.harness import nav_budget as nb  # noqa: E402


def test_every_job_is_walked_within_one_press():
    jobs = {job: presses for job, presses, _target in nb.PROJECT_JOURNEYS}
    assert set(jobs) == {"preview", "last_good_run", "run_history", "change", "build"}
    assert nb.PROJECT_CLICKS == 1
    assert all(len(p) <= nb.PROJECT_CLICKS for p in jobs.values())
    assert "px-head-new-work" in jobs["change"][0] and "px-head-build" in jobs["build"][0]
    assert "px-tab-runs" in jobs["run_history"][0]


def test_a_breach_or_an_unreached_surface_fails_the_budget():
    ok = {"change": {"clicks": 1, "reached": True, "ms": 300.0}}
    assert nb.check_project(ok) == []
    assert nb.check_project({"build": {"clicks": 3, "reached": True}}) == ["project job build: 3 presses > 1"]
    assert nb.check_project({"preview": {"clicks": 0, "reached": False}}) == [
        "project job preview: never reached its surface"]
    assert nb.check({"project": {"build": {"clicks": 2, "reached": True}}}) == [
        "project job build: 2 presses > 1"]
