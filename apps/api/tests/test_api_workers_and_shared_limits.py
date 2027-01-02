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


def test_the_shipped_api_serves_the_workers_asked_for():
    """The inventory has no truth left (test_the_api_keeps_no_truth_in_memory), so the API serves
    BOSS_API_WORKERS (BOSSAPP-1642)."""
    assert serve.MULTI_WORKER_READY is True
    assert serve.resolve_workers("16", cores=16)[1] == 16


def test_the_command_line_says_what_runs(capsys, monkeypatch):
    monkeypatch.setattr(serve, "available_cores", lambda: 6)
    monkeypatch.setattr(serve, "MULTI_WORKER_READY", False)
    held = serve.with_workers(["--host", "0.0.0.0", "--workers", "4", "--port", "8000"], "auto")
    assert held == ["--host", "0.0.0.0", "--port", "8000", "--workers", "1"], \
        "held to one, and said on the command line"
    assert "4 requested; serving with 1" in capsys.readouterr().out
    monkeypatch.setattr(serve, "MULTI_WORKER_READY", True)
    # A 32 GB host (its profile serves 8): the cores are what hold it here, whatever this machine is.
    monkeypatch.setattr(serve, "host_memory", lambda: (32 * 1024 ** 3, 24 * 1024 ** 3))
    monkeypatch.setattr(serve, "container_memory_limit", lambda: None)
    # A budget that holds six processes (BOSSAPP-1644: never more than the connections fit).
    monkeypatch.setenv("BOSS_API_DB_CONNECTIONS", "200")
    assert serve.with_workers(["--port", "8000"], "auto") == ["--port", "8000", "--workers", "6"]
    assert serve.with_workers(["--workers=3"], None) == ["--workers", "3"]
    # one process: the preview origin listens in it, exactly as before
    assert serve.preview_listen_env(serve.with_workers(["--port", "8000"], "1"))


def _uvicorn_workers(argv: list[str]) -> int:
    """The worker count uvicorn resolves `argv` to: its command line's --workers, handed to
    uvicorn.Config, which reads WEB_CONCURRENCY when the flag is absent."""
    import importlib

    import uvicorn

    command = importlib.import_module("uvicorn.main").main   # the click command
    ctx = command.make_context("uvicorn", ["apps.api.serve:asgi", *argv])
    return int(uvicorn.Config("apps.api.serve:asgi", workers=ctx.params["workers"]).workers)


def test_web_concurrency_cannot_start_more_workers_than_were_served(monkeypatch):
    """A base image or platform that sets WEB_CONCURRENCY=4 must not get 4 workers (racing for
    the preview port) while start-up says one."""
    monkeypatch.setenv("WEB_CONCURRENCY", "4")
    assert _uvicorn_workers([]) == 4, "the mechanism: with no --workers uvicorn takes it"
    # BOSS_API_WORKERS=1 (the rollback setting): WEB_CONCURRENCY never raises it.
    argv = serve.with_workers(["--host", "0.0.0.0", "--port", "8000"], "1")
    assert argv[-2:] == ["--workers", "1"]
    assert _uvicorn_workers(argv) == 1
    assert serve.preview_listen_env(argv), "one process: it listens on the preview origin"
    env = {"WEB_CONCURRENCY": "4", "BOSS_API_WORKERS": "auto"}
    assert serve.drop_foreign_worker_counts(env) == ["WEB_CONCURRENCY"]
    assert env == {"BOSS_API_WORKERS": "auto"}, "nothing the server starts sees it either"


def test_main_runs_uvicorn_with_the_served_count(monkeypatch):
    import importlib

    command = importlib.import_module("uvicorn.main").main   # what serve.main calls .main on
    seen: list[list[str]] = []
    monkeypatch.setenv("WEB_CONCURRENCY", "4")
    monkeypatch.setenv("BOSS_API_WORKERS", "1")          # the served count, whatever WEB_CONCURRENCY says
    monkeypatch.delenv("BOSS_PREVIEW_LISTEN", raising=False)
    monkeypatch.setattr(command, "main", lambda args, prog_name: seen.append(args))
    serve.main(["--host", "127.0.0.1", "--port", "8000"])
    import os

    assert "WEB_CONCURRENCY" not in os.environ
    assert seen and _uvicorn_workers(seen[0][1:]) == 1
    assert os.environ.get("BOSS_PREVIEW_LISTEN") == "1"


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


def _clock(monkeypatch):
    from types import SimpleNamespace

    from boss_engine.identity import ratelimit

    now = [1_900_000_000.0]
    monkeypatch.setattr(ratelimit, "time", SimpleNamespace(time=lambda: now[0]))
    return now


def test_a_steady_caller_over_the_limit_still_gets_the_limit_through(engine, monkeypatch):
    """Only allowed calls count (as the in-memory limiter did): 2 a minute, asked every 20 s,
    gets 2 through every minute — a refused call does not push the next one out."""
    from apps.api.app import main

    now = _clock(monkeypatch)
    key = f"203.0.113.10:proj-{uuid.uuid4().hex[:6]}:ceo"
    limiter = main.DbRateLimiter(rpm=2)
    got = []
    for at in (0, 20, 40, 61, 81, 101, 122):
        now[0] = 1_900_000_000.0 + at
        got.append(limiter.is_allowed(key))
    assert got == [True, True, False, True, True, False, True], got


def test_the_judgment_comes_back_while_someone_keeps_typing(engine, monkeypatch):
    """The start card's judgment: once per JUDGE_EVERY_S, and a refused ask (typing on) does not
    keep the next window shut."""
    from apps.api.app.routers import project_experience as px

    now = _clock(monkeypatch)
    project = f"proj-{uuid.uuid4().hex[:6]}"
    asks = []
    for at in (0, 3, 5, 7, 10, 14):
        now[0] = 1_900_000_000.0 + at
        asks.append(px._may_judge_now("usr_typist", project))
    assert asks == [True, False, False, True, False, True], asks


def test_the_sign_in_throttle_still_counts_every_attempt(engine, monkeypatch):
    """Abuse throttles keep counting refused attempts: someone who keeps trying stays out."""
    from boss_engine.identity import ratelimit

    now = _clock(monkeypatch)
    who = f"signin-{uuid.uuid4().hex}"
    got = []
    with engine.begin() as db:
        for at in (0, 20, 40, 61):
            now[0] = 1_900_000_000.0 + at
            got.append(ratelimit.hit("signin.ip", who, limit=2, window_seconds=60, db=db).allowed)
    assert got == [True, True, False, False], got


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



# ── auto follows the host profile, held to the memory (BOSSAPP-1642 #536 review; perf audit) ───

def test_auto_is_held_to_the_memory_and_says_why(monkeypatch, capsys):
    """On upgrade every install goes from one worker to `auto`: never more workers than the
    memory reasons hold (the host profile, a container limit, the memory available), whatever
    the cores and connections allow. An explicit count is the operator's word."""
    monkeypatch.setenv("BOSS_API_DB_CONNECTIONS", "400")       # connections never the limit here
    assert serve.capped_workers(8, auto=True, caps=[(2, "the container's limit")]) == 2
    said = capsys.readouterr().out
    assert "serving with 2 worker(s)" in said and "the container's limit holds 2" in said
    assert serve.capped_workers(8, auto=True, caps=[(1, "x")]) == 1, "at least one"
    assert serve.capped_workers(3, auto=True, caps=[(8, "x")]) == 3, "cores first"
    assert serve.capped_workers(8, auto=False, caps=[(1, "x")]) == 8, \
        "a number set by the operator is not second-guessed on memory"
    assert serve.workers_by_memory(None) is None


def test_the_memory_figure_is_read_from_somewhere():
    total, available = serve.host_memory()
    assert total is None or total > 0
    assert available is None or available > 0
    limit = serve.container_memory_limit()
    assert limit is None or limit > 0


@pytest.mark.parametrize("docker_gb, workers", [(7.65, 2), (8, 2), (16, 4), (32, 8)])
def test_the_command_line_serves_the_host_profiles_count(monkeypatch, capsys, docker_gb, workers):
    """perf audit 2027-01-01: BOSS_API_WORKERS=auto served ONE process on the 8 GB laptop (the
    host's memory less 4 GB, at 2 GB a worker). `auto` is now the #644 profile's count."""
    gb = 1024 ** 3
    monkeypatch.setattr(serve, "available_cores", lambda: 12)
    monkeypatch.setattr(serve, "host_memory", lambda: (int(docker_gb * gb), int(docker_gb * gb * 0.6)))
    monkeypatch.setattr(serve, "container_memory_limit", lambda: None)
    monkeypatch.setenv("BOSS_API_DB_CONNECTIONS", "400")
    assert serve.with_workers(["--port", "8000"], "auto")[-2:] == ["--workers", str(workers)]
    assert f"holds {workers}" in capsys.readouterr().out
    assert serve.with_workers(["--port", "8000"], "1")[-2:] == ["--workers", "1"], "the rollback"


def test_with_workers_applies_a_container_limit_to_auto(monkeypatch, capsys):
    monkeypatch.setattr(serve, "available_cores", lambda: 8)
    monkeypatch.setattr(serve, "host_memory", lambda: (32 * 1024 ** 3, 20 * 1024 ** 3))
    monkeypatch.setattr(serve, "container_memory_limit", lambda: int(1.6 * 1024 ** 3))
    monkeypatch.setenv("BOSS_API_DB_CONNECTIONS", "400")
    assert serve.with_workers(["--port", "8000"], "auto")[-2:] == ["--workers", "2"]
    assert "the container's memory limit (1638 MB) at 768 MB each holds 2" in capsys.readouterr().out
