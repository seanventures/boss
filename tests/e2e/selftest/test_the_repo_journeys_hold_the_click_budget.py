"""The nav budget's repo journeys (BOSSAPP-1577, T14) fail when a repo job takes more presses
than the wireframes allow, or when a job or the review journey was not walked; a stack with no
repository says so instead of failing."""
from __future__ import annotations

from e2e.harness.nav_budget import REPO_CLICKS, REPO_JOBS, REVIEW_CLICKS, presses, repo_failures


def _report(**over):
    jobs = {job: {"clicks": presses(steps), "ms": 100.0} for job, steps, _ in REPO_JOBS}
    base = {"project": "p1", "jobs": jobs, "review": {"clicks": 3, "route": []}}
    base.update(over)
    return base


def test_every_job_is_within_two_presses_by_design():
    assert all(presses(steps) <= REPO_CLICKS for _, steps, _ in REPO_JOBS)
    assert {j for j, _, _ in REPO_JOBS} == {"files", "commit", "blame", "blame_any_file", "diff"}


def test_typing_a_name_is_not_a_press():
    assert presses(["@tab", "@type:[data-testid='rp-goto']", "[data-testid='rp-goto-blame']"]) == 2
    assert repo_failures(_report()) == []


def test_a_job_over_budget_or_missing_fails():
    over = _report()
    over["jobs"]["blame"]["clicks"] = REPO_CLICKS + 1
    assert any("repo blame" in f for f in repo_failures(over))
    missing = _report()
    del missing["jobs"]["diff"]
    assert any("not measured" in f for f in repo_failures(missing))


def test_the_review_journey_is_required_and_budgeted():
    assert any("not walked" in f for f in repo_failures(_report(review=None)))
    long = _report(review={"clicks": REVIEW_CLICKS + 1, "route": []})
    assert any("review a change" in f for f in repo_failures(long))


def test_a_stack_without_a_repository_is_named_not_failed():
    assert repo_failures({"skipped": "no project", "jobs": {}}) == []
    assert repo_failures(None) == []
