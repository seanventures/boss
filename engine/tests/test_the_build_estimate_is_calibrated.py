"""THE MINUTES TO A PR ARE CALIBRATED FROM HISTORY (first-run walk 2027-01-01: "≈ 140 min to PR" for
a small three-part app: the steps' typical minutes summed, one confident number nobody measured).

  * a new project never borrows the open project's runs: the install's runs of the workflow,
  * with no runs anywhere, the typical minutes are a RANGE, never one figure,
  * one or two runs are a range too (low–high of what they took); three or more are a median.
"""
from __future__ import annotations

import pytest

from boss_engine.services import start_project
from boss_engine.services.project_experience import new_work


@pytest.fixture
def history(monkeypatch):
    runs: dict = {}
    asked: list = []

    def values(_connection, project_id, workflow_key):
        asked.append(project_id)
        return list(runs.get(project_id, []))

    monkeypatch.setattr(new_work, "_history_values", values)
    monkeypatch.setattr(start_project, "minutes_to_pr", lambda spec: 140)
    return runs, asked


def test_no_runs_anywhere_is_a_range_from_the_typical_minutes(history):
    est = new_work.minutes_estimate(None, "open-project", "standard", {}, for_a_new_project=True)
    assert est["minutes_basis"] == "typical" and est["minutes_runs"] == 0
    assert (est["minutes_low"], est["minutes_high"]) == start_project.minutes_range(140) == (70, 175)


def test_a_new_project_reads_the_installs_runs_never_the_open_projects(history):
    runs, asked = history
    runs["open-project"] = [300.0, 310.0, 320.0]       # a big codebase's builds
    runs[None] = [18.0, 22.0, 26.0, 30.0]                # every run of it on this install
    est = new_work.minutes_estimate(None, "open-project", "standard", {}, for_a_new_project=True)
    assert asked == [None]
    assert est["minutes_basis"] == "install_history" and est["minutes"] == 25
    assert est["minutes_runs"] == 4 and est["minutes_low"] is None and est["minutes_high"] is None


def test_work_in_a_project_reads_its_own_runs_first(history):
    runs, _ = history
    runs["open-project"] = [40.0, 44.0, 52.0]
    runs[None] = [18.0, 22.0]
    est = new_work.minutes_estimate(None, "open-project", "standard", {})
    assert est["minutes_basis"] == "history" and est["minutes"] == 45


def test_one_or_two_runs_are_a_range_not_a_promise(history):
    runs, _ = history
    runs[None] = [12.0, 34.0]
    est = new_work.minutes_estimate(None, "p", "standard", {}, for_a_new_project=True)
    assert est["minutes_basis"] == "install_history" and est["minutes_runs"] == 2
    assert est["minutes_low"] == 10 and est["minutes_high"] == 35
