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


def test_the_preview_job_waits_for_what_the_page_draws():
    """The new page's preview hero (preview-hero.tsx) draws Open as px-hero-open; the old Your
    app card as px-ov-app-open; no app, px-ov-app-none. Each must end the preview job."""
    web = Path(__file__).resolve().parents[2] / "apps" / "web" / "app" / "projects"
    target = next(t for job, _p, t in nb.PROJECT_JOURNEYS if job == "preview")
    for testid, source in (("px-hero-open", "preview-hero.tsx"), ("px-ov-app-open", "your-app.tsx"),
                           ("px-ov-app-none", "tab-overview.tsx")):
        assert f"[data-testid='{testid}']" in target
        assert testid in (web / source).read_text()


def test_a_breach_or_an_unreached_surface_fails_the_budget():
    ok = {"change": {"clicks": 1, "reached": True, "ms": 300.0}}
    assert nb.check_project(ok) == []
    assert nb.check_project({"build": {"clicks": 3, "reached": True}}) == ["project job build: 3 presses > 1"]
    assert nb.check_project({"preview": {"clicks": 0, "reached": False}}) == [
        "project job preview: never reached its surface"]
    assert nb.check({"project": {"build": {"clicks": 2, "reached": True}}}) == [
        "project job build: 2 presses > 1"]
