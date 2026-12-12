"""Ended runs are closed by the leased pass even when retention sweeping is off
(BOSS_VIGIL_RETENTION_MINUTES=0): the pass skips the file sweep and still closes the index."""
from __future__ import annotations

from boss_engine.vigil import tasks
from boss_engine.vigil.store import retention


def test_close_only_pass_closes_ended_runs(monkeypatch):
    calls = []
    monkeypatch.setattr("boss_engine.services.api_processes.holds", lambda *a, **k: True)
    monkeypatch.setattr(retention, "sweep", lambda *a, **k: calls.append("sweep") or {})
    monkeypatch.setattr(tasks, "reconcile_all", lambda *a, **k: calls.append("close") or 2)
    out = retention.tick(object(), object(), lease_s=60, sweep_files=False)
    assert calls == ["close"] and out["runs_closed"] == 2
    calls.clear()
    retention.tick(object(), object(), lease_s=60)
    assert calls == ["sweep", "close"]


def test_retention_off_still_starts_the_close_pass(monkeypatch):
    started = []

    class FakeThread:
        def __init__(self, target, name, daemon):
            started.append(name)

        def start(self):
            pass

    monkeypatch.setattr(retention, "_STARTED", type(retention._STARTED)())
    monkeypatch.setattr(retention.threading, "Thread", FakeThread)

    class S:
        vigil_retention_minutes = 0

    assert retention.start(object(), S()) is True and started == ["boss-vigil-retention"]
