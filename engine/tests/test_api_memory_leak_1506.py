"""BOSSAPP-1506: deterministic soak and tracemalloc regression tests for API & engine caches.

Proves that every long-running in-process cache, rate limiter, SSE subscriber buffer,
shadow ledger, and memoized view stays strictly bounded in both entry count and retained
heap memory across thousands of unique keys / reconnects.
"""
from __future__ import annotations

import asyncio
import gc
import time
import tracemalloc
from datetime import date, datetime, timedelta, timezone

import pytest


def test_in_memory_rate_limiter_bounds_keys_and_memory() -> None:
    from apps.api.app.main import InMemoryRateLimiter

    limiter = InMemoryRateLimiter(rpm=5, max_keys=256, window_seconds=60.0)
    # Warm-up fills to capacity.
    for i in range(300):
        assert limiter.is_allowed(f"10.0.0.{i}:proj:actor")
    assert len(limiter._hits) <= 256

    gc.collect()
    tracemalloc.start()
    try:
        base_current, _ = tracemalloc.get_traced_memory()
        for i in range(300, 5_300):
            assert limiter.is_allowed(f"10.1.{i // 256}.{i % 256}:proj_{i}:actor_{i}")
        gc.collect()
        after_current, _ = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert len(limiter._hits) <= 256
    # Net retained heap delta across 5,000 unique keys must stay tiny (< 2 MB).
    assert (after_current - base_current) < 2 * 1024 * 1024


def test_event_stream_cache_and_sse_disconnect_cleanup() -> None:
    from boss_engine.services import event_stream as es

    # 1. Viewer authz cache (_Cached) must stay bounded across thousands of projects.
    now = [100.0]
    cache = es._Cached(ttl=10.0, clock=lambda: now[0], max_entries=128)
    for i in range(2_000):
        val = cache.get(f"proj_{i}", lambda i=i: frozenset({f"perm:{i}"}))
        assert f"perm:{i}" in val
    assert len(cache.data) <= 128

    # 2. SSE stream() must always unsubscribe and release buffered items on disconnect.
    async def exercise_streams() -> None:
        hub = es.Hub()

        class AllowAllViewer:
            def allowed(self, project_id: str, permission: str) -> bool:
                return True

        interest = es.Interest.parse(None, None)
        for i in range(400):
            gen = es.stream(
                engine=None,
                hub=hub,
                viewer=AllowAllViewer(),
                interest=interest,
                max_seconds=30.0,
                heartbeat=0.05,
                queue_max=32,
            )
            first = await gen.__anext__()
            assert "connected" in first
            ready = await gen.__anext__()
            assert ready == es.SSE_READY
            assert hub.count() == 1
            # Simulate burst while client disconnects abruptly.
            for j in range(40):
                hub.publish({"source": "event", "id": f"ev_{i}_{j}", "project_id": "p1",
                             "event_type": "task.updated"})
            await gen.aclose()
            assert hub.count() == 0

    gc.collect()
    tracemalloc.start()
    try:
        base_current, _ = tracemalloc.get_traced_memory()
        asyncio.run(exercise_streams())
        gc.collect()
        after_current, _ = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert (after_current - base_current) < 4 * 1024 * 1024


def test_identity_tokens_legacy_grants_and_shadow_ledger_stay_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    from boss_engine.identity import enforcement, grants, legacy, shadow_report, tokens

    # 1. tokens._local_hits fallback limiter
    from boss_engine.identity import ratelimit

    def _raise_ni(*args, **kwargs):
        raise NotImplementedError

    monkeypatch.setattr(ratelimit, "hit", _raise_ni)
    tokens._local_hits.clear()
    try:
        for i in range(tokens._LOCAL_HITS_MAX + 1_000):
            tokens._rate_limit(f"run_{i}", db=None)
        assert len(tokens._local_hits) <= tokens._LOCAL_HITS_MAX
    finally:
        tokens._local_hits.clear()

    # 2. legacy._sunsets, _usage, _events_today, _claims_noted
    legacy.forget_usage()
    legacy.forget_claimed_actor_notes()
    try:
        now = datetime.now(timezone.utc)
        for i in range(legacy._CACHE_MAX + 500):
            legacy.note_sunset("org_1", "console_api_key", f"usr_{i}", now)
        assert len(legacy._sunsets) <= legacy._CACHE_MAX

        for i in range(legacy._USAGE_MAX + 500):
            legacy._count_use("org_1", "console_api_key", f"ref_{i}", f"usr_{i}", now)
        assert len(legacy._usage) <= legacy._USAGE_MAX

        # Daily markers prune prior days when full.
        yesterday = date.today() - timedelta(days=1)
        for i in range(legacy._DAILY_SET_MAX):
            legacy._claims_noted.add((f"usr_{i}", f"claimed_{i}", yesterday))
        assert len(legacy._claims_noted) == legacy._DAILY_SET_MAX

        class _P:
            id = "usr_new"
            legacy_member_ids = ()

        class _Ctx:
            principal = _P()

        monkeypatch.setattr(legacy, "note_claimed_actor_now", lambda *a, **k: None)
        legacy.note_claimed_actor(_Ctx(), "other_actor", db=object())
        assert len(legacy._claims_noted) == 1
    finally:
        legacy.forget_usage()
        legacy.forget_claimed_actor_notes()

    # 3. grants._GUARD_CACHE
    from boss_engine.identity import github_app

    grants.clear_guard_cache()
    monkeypatch.setattr(grants, "repo_guard_active", lambda org_id, db=None: True)
    monkeypatch.setattr(grants, "_github_link_version", lambda db, person_id: "v1")
    monkeypatch.setattr(github_app, "user_repo_access", lambda *a, **k: True)
    try:
        for i in range(grants._GUARD_CACHE_MAX + 500):
            assert grants.user_repo_access_refusal(
                "org_1", f"usr_{i}", {"repos": [f"acme/repo-{i}"], "contents": "read"}, db=None
            ) is None
        assert len(grants._GUARD_CACHE) <= grants._GUARD_CACHE_MAX
    finally:
        grants.clear_guard_cache()

    # 4. ShadowLedger & shadow_report._flushed
    ledger = enforcement.ShadowLedger(max_entries=128)
    outcome = enforcement.Outcome(False, enforcement.DenyReason.MISSING_PERMISSION, "task:read", "decl", "http")
    for i in range(500):
        ledger.record(
            router_key="tasks",
            method="GET",
            path_template=f"/v1/tasks/{i}",
            outcome=outcome,
            mode=enforcement.AuthzMode.SHADOW,
        )
    assert len(ledger.snapshot()) <= 128

    shadow_report.forget_flushed()
    old_day = date.today() - timedelta(days=5)
    for i in range(200):
        shadow_report._flushed[
            enforcement.LedgerKey(old_day, "r", "GET", f"/old/{i}", "p", "missing", "user")
        ] = 1
    # Flush against an empty ledger prunes stale keys.
    empty = enforcement.ShadowLedger()

    class _DummyDB:
        def execute(self, *a, **k):
            class _R:
                def first(self):
                    return None
            return _R()

    monkeypatch.setattr(shadow_report, "_org", lambda db, settings=None: None)
    monkeypatch.setattr(legacy, "flush_usage", lambda db: 0)
    shadow_report.flush(_DummyDB(), ledger=empty)
    assert len(shadow_report._flushed) == 0


def test_service_caches_stay_bounded_under_soak(monkeypatch: pytest.MonkeyPatch) -> None:
    from apps.api.app.routers import improve as improve_router
    from boss_engine.services import (
        agents_org_board,
        cicd_pipelines,
        command_center_view,
        intake_guards,
        obs_view,
        people_names,
        pr_merge,
        preview_service,
        repo_access,
        repo_creation,
        security_scan,
        setup_view,
        subscription_headroom,
    )
    from boss_engine.services.knowledge import service as kg_service

    # 1. security_scan._RUNS & _RUNS_BY_PROJECT
    security_scan.reset_store()
    try:
        for i in range(security_scan._MAX_TOTAL_RUNS + 250):
            pid = f"proj_{i % 10}"
            rid = f"scan_{i}"
            security_scan._store_run(pid, rid, {"id": rid, "project_id": pid, "findings": ["x" * 200]})
        assert len(security_scan._RUNS) <= security_scan._MAX_TOTAL_RUNS
        assert all(len(v) <= security_scan._MAX_RUNS_PER_PROJECT for v in security_scan._RUNS_BY_PROJECT.values())
    finally:
        security_scan.reset_store()

    # 2. cicd_pipelines._RUNS across > _MAX_PROJECTS projects
    cicd_pipelines.reset_for_tests()
    try:
        for i in range(cicd_pipelines._MAX_PROJECTS + 80):
            cicd_pipelines.record_run(
                project_id=f"proj_{i}",
                vendor="github_actions",
                status="passed",
                dedupe_key=f"dedupe_{i}",
            )
        assert len(cicd_pipelines._RUNS) <= cicd_pipelines._MAX_PROJECTS
        assert len(cicd_pipelines._DEDUPE) <= cicd_pipelines._MAX_PROJECTS
    finally:
        cicd_pipelines.reset_for_tests()

    # 3. people_names._CACHE
    class _Conn:
        def execute(self, *a, **k):
            class _R:
                def scalar(self):
                    return "Alice Example"
            return _R()

    people_names._CACHE.clear()
    try:
        for i in range(people_names._CACHE_MAX + 500):
            assert people_names._lookup(f"usr_abc{i:06d}", _Conn()) == "Alice Example"
        assert len(people_names._CACHE) <= people_names._CACHE_MAX
    finally:
        people_names._CACHE.clear()

    # 4. command_center_view memos
    command_center_view._DELIVERY_MEMO.clear()
    command_center_view._PULSE_MEMO.clear()
    try:
        now = time.monotonic()
        for i in range(command_center_view._MEMO_MAX + 200):
            command_center_view._memo_prune(command_center_view._DELIVERY_MEMO, now, 60.0)
            command_center_view._DELIVERY_MEMO[f"proj_{i}"] = (now, {"ok": i})
            command_center_view._memo_prune(command_center_view._PULSE_MEMO, now, 60.0)
            command_center_view._PULSE_MEMO[(f"proj_{i}", "UTC")] = (now, {"ok": i})
        assert len(command_center_view._DELIVERY_MEMO) <= command_center_view._MEMO_MAX
        assert len(command_center_view._PULSE_MEMO) <= command_center_view._MEMO_MAX
    finally:
        command_center_view._DELIVERY_MEMO.clear()
        command_center_view._PULSE_MEMO.clear()

    # 5. pr_merge._ASKED
    pr_merge._ASKED.clear()
    try:
        now = time.monotonic()
        for i in range(pr_merge._ASKED_MAX + 400):
            pr_merge._remember_asked((f"proj_{i}", f"run_{i}"), now)
        assert len(pr_merge._ASKED) <= pr_merge._ASKED_MAX
    finally:
        pr_merge._ASKED.clear()

    # 6. preview_service._SEEN_WRITTEN
    preview_service._SEEN_WRITTEN.clear()
    try:
        for i in range(preview_service._SEEN_MAX + 400):
            preview_service._touch_seen(None, f"prev_{i}")
        assert len(preview_service._SEEN_WRITTEN) <= preview_service._SEEN_MAX
    finally:
        preview_service._SEEN_WRITTEN.clear()

    # 7. obs_view caches
    obs_view._ADVICE_CACHE.clear()
    obs_view._STACK_PROBES.clear()
    obs_view._SOURCES_CACHE.clear()
    try:
        ts = time.monotonic()
        for i in range(obs_view._OBS_CACHE_MAX + 200):
            obs_view._obs_cache_put(obs_view._ADVICE_CACHE, f"p_{i}", (ts, None), ttl=60.0, now=ts)
            obs_view._obs_cache_put(obs_view._STACK_PROBES, f"p_{i}", {"at": ts})
            obs_view._obs_cache_put(obs_view._SOURCES_CACHE, f"p_{i}", (ts, {}), ttl=60.0, now=ts)
        assert len(obs_view._ADVICE_CACHE) <= obs_view._OBS_CACHE_MAX
        assert len(obs_view._STACK_PROBES) <= obs_view._OBS_CACHE_MAX
        assert len(obs_view._SOURCES_CACHE) <= obs_view._OBS_CACHE_MAX
    finally:
        obs_view._ADVICE_CACHE.clear()
        obs_view._STACK_PROBES.clear()
        obs_view._SOURCES_CACHE.clear()

    # 8. subscription_headroom._CHIP_MEMO
    subscription_headroom._CHIP_MEMO.clear()
    monkeypatch.setattr(subscription_headroom, "_header_chip", lambda c, s, p: {"accounts": []})
    try:
        for i in range(subscription_headroom._CHIP_MEMO_MAX + 200):
            subscription_headroom.header_chip(None, None, f"proj_{i}")
        assert len(subscription_headroom._CHIP_MEMO) <= subscription_headroom._CHIP_MEMO_MAX
    finally:
        subscription_headroom._CHIP_MEMO.clear()

    # 9. agents_org_board._cache
    agents_org_board.clear_cache()
    monkeypatch.setattr(agents_org_board, "_compose", lambda c, s, p, d: {"project_id": p, "days": d})
    try:
        for i in range(agents_org_board._CACHE_MAX + 200):
            agents_org_board.build(None, None, f"proj_{i}", days=7)
        assert len(agents_org_board._cache) <= agents_org_board._CACHE_MAX
    finally:
        agents_org_board.clear_cache()

    # 10. repo_access._PROBES & repo_creation._ABILITIES
    repo_access.reset_probe_cache()
    monkeypatch.setattr(repo_access, "_probe_once", lambda *a, **k: ("reaches", True))
    try:
        for i in range(repo_access._PROBES_MAX + 300):
            repo_access._probe(f"tok_{i}", "org", f"repo_{i}", "https://api.github.com", None)
        assert len(repo_access._PROBES) <= repo_access._PROBES_MAX
    finally:
        repo_access.reset_probe_cache()

    repo_creation._ABILITIES.clear()
    monkeypatch.setattr(repo_creation, "pat_abilities", lambda token, api_base: {"login": "u"})
    try:
        for i in range(repo_creation._ABILITIES_MAX + 300):
            repo_creation._abilities_cached(f"tok_{i}", "https://api.github.com")
        assert len(repo_creation._ABILITIES) <= repo_creation._ABILITIES_MAX
    finally:
        repo_creation._ABILITIES.clear()

    # 11. setup_view._CACHE
    setup_view._CACHE.clear()
    try:
        for i in range(setup_view._CACHE_MAX + 300):
            assert setup_view._cached(f"probe_{i}", lambda i=i: {"v": i}) == {"v": i}
        assert len(setup_view._CACHE) <= setup_view._CACHE_MAX
    finally:
        setup_view._CACHE.clear()

    # 12. routers/improve._RESOLVED
    import socket

    improve_router._RESOLVED.clear()
    monkeypatch.setattr(socket, "getaddrinfo", lambda name, port: [(0, 0, 0, "", ("127.0.0.1", 0))])
    try:
        for i in range(improve_router._RESOLVED_MAX + 200):
            assert improve_router._resolve(f"proxy-{i}.local") == ["127.0.0.1"]
        assert len(improve_router._RESOLVED) <= improve_router._RESOLVED_MAX
    finally:
        improve_router._RESOLVED.clear()

    # 13. knowledge/service._SCHEMA_CACHE
    kg_service._SCHEMA_CACHE.clear()
    monkeypatch.setattr(kg_service, "_has_table", lambda conn, name: False)
    monkeypatch.setattr(kg_service, "_count_schema", lambda conn, pid, layers: {"project_id": pid})

    class _Tx:
        def rollback(self):
            pass

    class _KgConn:
        def begin_nested(self):
            return _Tx()

        def exec_driver_sql(self, sql: str):
            pass

    try:
        for i in range(kg_service._SCHEMA_CACHE_MAX + 200):
            out = kg_service.graph_schema(_KgConn(), project_id=f"proj_{i}")
            assert out["project_id"] == f"proj_{i}"
        assert len(kg_service._SCHEMA_CACHE) <= kg_service._SCHEMA_CACHE_MAX
    finally:
        kg_service._SCHEMA_CACHE.clear()

    # 14. intake_guards._P95_CACHE
    intake_guards._P95_CACHE.clear()

    class _P95Conn:
        def execute(self, *a, **k):
            class _M:
                def one(self):
                    return {"minutes": 120, "p95": 3.5}
            class _R:
                def mappings(self):
                    return _M()
            return _R()

    try:
        for i in range(intake_guards._P95_MAX + 300):
            assert intake_guards._p95_per_minute(_P95Conn(), f"trg_{i}") == 3.5
        assert len(intake_guards._P95_CACHE) <= intake_guards._P95_MAX
    finally:
        intake_guards._P95_CACHE.clear()
