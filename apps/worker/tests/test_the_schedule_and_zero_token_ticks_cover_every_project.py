"""The worker ticks workflow schedules and zero-token jobs install-wide (BOSSAPP-1671, 1672).

`_tick_workflow_schedules` used to pass the worker's default project, so a schedule in any other
project never fired; zero-token jobs had no tick at all. Pure call-site checks: no database.
"""
from __future__ import annotations

from types import SimpleNamespace

from apps.worker.boss_worker import main


class _Client:
    def __init__(self):
        self.calls = []

    def tick_workflow_schedules(self, project_id=""):
        self.calls.append(("schedules", project_id))
        return {"started": [], "count": 0}

    def tick_zero_token_jobs(self):
        self.calls.append(("zero_token", None))
        return {"due": 0, "ran": []}


def test_the_schedule_tick_names_no_project(monkeypatch):
    monkeypatch.setattr(main, "_last_workflow_schedule_monotonic", 0.0)
    client = _Client()
    main._tick_workflow_schedules(client, SimpleNamespace(default_project_id="boss-dogfood"))
    assert client.calls == [("schedules", "")]


def test_the_zero_token_tick_runs_once_a_minute(monkeypatch):
    monkeypatch.setattr(main, "_last_zero_token_jobs_monotonic", 0.0)
    client = _Client()
    main._tick_zero_token_jobs(client)
    main._tick_zero_token_jobs(client)     # inside the minute: not asked again
    assert client.calls == [("zero_token", None)]


def test_a_failing_zero_token_tick_never_kills_the_worker(monkeypatch):
    monkeypatch.setattr(main, "_last_zero_token_jobs_monotonic", 0.0)

    class Broken:
        def tick_zero_token_jobs(self):
            raise RuntimeError("api down")

    main._tick_zero_token_jobs(Broken())
