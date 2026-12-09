"""How many API worker processes run, and the high-cost limit every one of them shares
(API capacity, BOSSAPP-1640, 2026-12-09).

BOSS_API_WORKERS is read by apps/api/serve.py: `auto` (the default in compose, Helm and the
installer's .env) is the cores this process may use, capped by a container's CPU limit; a number is
that many. The API serves with ONE until every piece of state it keeps in memory as a source of
truth has moved to the database (serve.MULTI_WORKER_READY; the inventory is
test_the_api_keeps_no_truth_in_memory.py). Start-up says what was asked and what runs.

The high-cost paths' limit (BOSSAPP-1506) was counted in each process's memory: N workers let
N x the limit through, and a restart forgot every window. It is counted in Postgres now
(identity_rate_limits, the sign-in throttle's own sliding window), so two limiters with no
memory in common still refuse together.
"""
from __future__ import annotations

import uuid

import pytest

from apps.api import serve


# ── the worker count ──────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("value, cores, requested", [
    (None, 8, 8), ("", 8, 8), ("auto", 8, 8), ("AUTO", 3, 3), ("4", 8, 4), ("0", 8, 1),
    ("-2", 8, 1), ("lots", 6, 6),
])
def test_the_setting_resolves_to_cores_or_a_number(value, cores, requested):
    asked, served, why = serve.resolve_workers(value, cores=cores, ready=True)
    assert (asked, served) == (requested, requested)
    assert "BOSS_API_WORKERS" in why


def test_one_worker_serves_until_the_api_keeps_no_truth_in_memory():
    asked, served, why = serve.resolve_workers("auto", cores=12, ready=False)
    assert (asked, served) == (12, 1)
    assert "serving with 1" in why and serve.WORKERS_TICKET in why
    assert serve.resolve_workers("1", cores=12, ready=False)[1] == 1


def test_the_shipped_api_is_held_to_one_worker():
    """Flipping this is the decision the inventory guards (test_the_api_keeps_no_truth_in_memory)."""
    assert serve.MULTI_WORKER_READY is False
    assert serve.resolve_workers("16", cores=16)[1] == 1


def test_the_command_line_says_what_runs(capsys, monkeypatch):
    monkeypatch.setattr(serve, "available_cores", lambda: 6)
    held = serve.with_workers(["--host", "0.0.0.0", "--workers", "4", "--port", "8000"], "auto")
    assert held == ["--host", "0.0.0.0", "--port", "8000"], "held to one: no --workers at all"
    assert "4 requested; serving with 1" in capsys.readouterr().out
    monkeypatch.setattr(serve, "MULTI_WORKER_READY", True)
    assert serve.with_workers(["--port", "8000"], "auto") == ["--port", "8000", "--workers", "6"]
    assert serve.with_workers(["--workers=3"], None) == ["--workers", "3"]
    # one process: the preview origin listens in it, exactly as before
    assert serve.preview_listen_env(serve.with_workers(["--port", "8000"], "1"))


def test_cores_are_at_least_one():
    assert serve.available_cores() >= 1


def test_every_way_of_running_the_api_names_the_setting():
    from pathlib import Path

    root = Path(__file__).resolve().parents[3]
    compose = (root / "scripts/install/community-compose.yml").read_text()
    assert "BOSS_API_WORKERS: ${BOSS_API_WORKERS:-auto}" in compose
    assert "BOSS_API_WORKERS=${BOSS_API_WORKERS}" in (root / "install.sh").read_text()
    helm = root / "deploy/helm/boss"
    assert "BOSS_API_WORKERS:" in (helm / "templates/configmap.yaml").read_text()
    assert 'workers: "auto"' in (helm / "values.yaml").read_text()


# ── the high-cost limit, shared ───────────────────────────────────────────────────────────────

def test_two_processes_share_one_high_cost_window(engine):
    """Two limiters with nothing in memory in common (two API processes) count one window."""
    from apps.api.app import main

    key = f"203.0.113.7:proj-{uuid.uuid4().hex[:6]}:ceo"
    first, second = main.DbRateLimiter(rpm=3), main.DbRateLimiter(rpm=3)
    assert [first.is_allowed(key), second.is_allowed(key), first.is_allowed(key)] == [True] * 3
    assert not second.is_allowed(key), "the fourth hit, on the other process, is over the limit"
    assert not first.is_allowed(key)
    assert main.DbRateLimiter(rpm=3).is_allowed(f"{key}-another-caller")


def test_a_restart_does_not_forget_the_window(engine):
    from apps.api.app import main

    key = f"203.0.113.8:proj-{uuid.uuid4().hex[:6]}:ceo"
    before = main.DbRateLimiter(rpm=1)
    assert before.is_allowed(key)
    assert not main.DbRateLimiter(rpm=1).is_allowed(key), "a new process sees the same window"


def test_the_window_is_stored_hashed_never_as_the_caller_address(engine):
    from sqlalchemy import text

    from apps.api.app import main

    key = f"198.51.100.{uuid.uuid4().int % 200}:proj-x:ceo"
    main.DbRateLimiter(rpm=5).is_allowed(key)
    with engine.connect() as db:
        rows = db.execute(text("SELECT key_hash FROM identity_rate_limits WHERE bucket = :b"),
                          {"b": main.DbRateLimiter.BUCKET}).scalars().all()
    assert rows and all(key not in r and "198.51.100" not in r for r in rows)


def test_the_test_helpers_still_reset_it(engine):
    from apps.api.app import main

    key = f"203.0.113.9:proj-{uuid.uuid4().hex[:6]}:ceo"
    main.configure_rate_limiter_for_testing(1)
    try:
        assert main._rate_limiter.is_allowed(key)
        assert not main._rate_limiter.is_allowed(key)
        main.reset_rate_limiter_hits()
        assert main._rate_limiter.is_allowed(key)
    finally:
        main.configure_rate_limiter_for_testing(1000)
        main.reset_rate_limiter_hits()


def test_no_limiter_keeps_its_count_in_this_process():
    """Static: the high-cost limiter holds no hits of its own (BOSSAPP-1640)."""
    import inspect

    from apps.api.app import main

    source = inspect.getsource(main.DbRateLimiter)
    assert "deque" not in source and "_hits" not in source
    assert not hasattr(main, "InMemoryRateLimiter")
