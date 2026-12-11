"""API worker processes boot one at a time, and N of them leave what one leaves (BOSSAPP-1642).

With several workers every process ran the start-up's one-time work (schema, seeds, backfills,
catalogue syncs, repairs) at the same moment. They take the install's boot lock in turn now
(apps/api/app/boot_lock.py): no overlap, nobody serves before a full boot, a bounded wait.
Real separate processes; the real lifespan on fresh databases.
"""
from __future__ import annotations

import time

from sqlalchemy import text

from apps.api.tests.test_background_jobs_run_once_across_api_processes import api_workers, ask


def boot_window_in_sibling(engine, folder: str, hold: float) -> list[float]:
    """Runs IN THE SIBLING: take the boot lock, 'boot' for `hold` seconds, release."""
    from apps.api.app.boot_lock import take_boot_lock

    lock = take_boot_lock(engine, poll_s=0.05)
    held = float(lock.held)
    start = time.time()
    time.sleep(hold)
    end = time.time()
    lock.release()
    return [start, end, held]


def test_three_processes_boot_one_after_another(engine, tmp_path):
    with api_workers(3) as workers:
        for w in workers:
            ask(w, "id")
        for w in workers:
            w[1].put(("call", f"{__name__}:boot_window_in_sibling", str(tmp_path), 0.5))
        windows = sorted(w[2].get(timeout=60) for w in workers)
    assert all(held == 1.0 for _s, _e, held in windows), "each took the lock"
    for (s1, e1, _), (s2, _e2, _) in zip(windows, windows[1:]):
        assert s2 >= e1 - 0.01, "two boots overlapped"


def test_a_boot_waits_a_bounded_time_then_boots_anyway(engine):
    from apps.api.app.boot_lock import BOOT_LOCK_KEY, take_boot_lock

    with engine.connect() as holder:
        holder.execute(text("SELECT pg_advisory_lock(:k)"), {"k": BOOT_LOCK_KEY})
        holder.commit()
        began = time.monotonic()
        lock = take_boot_lock(engine, wait_s=1.0, poll_s=0.1)
        assert not lock.held and 0.9 <= time.monotonic() - began < 5
        holder.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": BOOT_LOCK_KEY})
        holder.commit()
    again = take_boot_lock(engine, wait_s=1.0, poll_s=0.1)
    assert again.held
    again.release()


# ── N concurrent real boots leave what one boot leaves ──────────────────────────────────────────

#: Tables that record each boot or each process by design (a start, a heartbeat, a lease, a log
#: line): their counts follow the number of boots and processes, not what the boot seeds.
PER_BOOT = {"api_processes", "install_history", "install_starts", "schema_apply_runs",
            "ha_scheduler_leases", "system_state", "app_logs", "events", "owner_requests",
            "model_call_slots", "model_call_lanes", "telemetry_spans", "llm_calls",
            "resource_ledger", "owned_processes", "boss_starts",
            # each boot asks one decision of the model (agent_decision.decide), one worker or many:
            # its route, policy check, messages, reservation and receipt are that boot's record
            "model_routes", "policy_eval_log", "agent_messages", "budget_reservations", "receipts",
            # what the (leased) system doctor observed of the host meanwhile: one open row per kind
            "system_findings", "system_doctor_actions"}


#: How long each booted process stays up (serving nothing) before its shutdown: what the boot
#: started in the background (identity and onboarding seeds) finishes, in both arms alike.
LINGER_S = 30.0


def boot_in_sibling(_engine) -> bool:
    """Runs IN THE SIBLING: the API's real start-up (main.lifespan), up for LINGER_S as a serving
    worker would be, then its shutdown."""
    import asyncio

    from apps.api.app import main
    from boss_engine.identity import maintenance
    from boss_engine.services import system_threads, workflow_advancer

    # The PERIODIC jobs a boot starts (each leased to one process: test_background_jobs_run_once_
    # across_api_processes) write on their timers, one worker or many; off here, so what is
    # compared is the boot's own one-time work (and the one-shot backfills it starts).
    system_threads.start_all = lambda *_a, **_k: {}
    maintenance.start = lambda *_a, **_k: None
    workflow_advancer.start_for_api = lambda *_a, **_k: None

    async def boot() -> None:
        async with main.lifespan(main.app):
            await asyncio.sleep(LINGER_S)

    asyncio.run(boot())
    return True


def _counts(engine) -> dict[str, int]:
    with engine.connect() as c:
        tables = [r[0] for r in c.execute(text(
            "SELECT tablename FROM pg_tables WHERE schemaname = current_schema()")).all()]
        return {t: int(c.execute(text(f'SELECT count(*) FROM "{t}"')).scalar())
                for t in tables if t not in PER_BOOT}


def test_three_concurrent_boots_leave_what_one_boot_leaves(engine):
    """Boots one at a time until a boot changes nothing (an install converges over its first two:
    the first creates the vault key the identity seed needs), then three at once: the three seed,
    backfill and sync nothing a single boot would not (every table but the per-boot records)."""
    once: dict[str, int] = {}
    for _ in range(3):
        with api_workers(1) as (first,):
            assert ask(first, "call", f"{__name__}:boot_in_sibling", timeout=600)
        settled, once = once == _counts(engine), _counts(engine)
        if settled:
            break
    assert settled, "a single boot at a time never settled"
    with api_workers(3) as workers:
        for w in workers:
            w[1].put(("call", f"{__name__}:boot_in_sibling"))
        assert all(w[2].get(timeout=900) for w in workers)
    thrice = _counts(engine)
    differ = {t: (once.get(t), thrice.get(t)) for t in set(once) | set(thrice)
              if once.get(t) != thrice.get(t)}
    assert not differ, f"three concurrent boots added rows one boot did not: {differ}"


# ── a failed unlock never leaves the lock on a pooled connection (#536 re-check) ────────────────

class _Connection:
    def __init__(self, fail: bool) -> None:
        self.fail, self.closed, self.invalidated = fail, False, False

    def execute(self, *_a, **_k):
        if self.fail:
            raise RuntimeError("unlock failed")

    def commit(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True

    def invalidate(self) -> None:
        self.invalidated = True


def test_a_failed_unlock_drops_the_connection_instead_of_pooling_it():
    from apps.api.app.boot_lock import BootLock

    failed = _Connection(fail=True)
    lock = BootLock(failed, 0.0)
    lock.release()
    assert failed.invalidated and not failed.closed, "a pooled connection would keep the lock"
    assert not lock.held
    lock.release()                                  # idempotent

    fine = _Connection(fail=False)
    BootLock(fine, 0.0).release()
    assert fine.closed and not fine.invalidated


def test_the_lifespan_releases_the_boot_lock_when_a_boot_step_raises(engine, monkeypatch):
    """A boot that fails still lets the next worker boot (the finally around _lifespan)."""
    import asyncio

    from apps.api.app import boot_lock, main

    def boom(*_a, **_k):
        raise RuntimeError("a boot step failed")

    monkeypatch.setattr(main, "ensure_schema", boom)
    monkeypatch.setattr(main, "_install_shipped_cast", boom)

    async def boot() -> None:
        async with main.lifespan(main.app):
            pass

    try:
        asyncio.run(boot())
    except RuntimeError:
        pass
    again = boot_lock.take_boot_lock(engine, wait_s=2.0, poll_s=0.1)
    assert again.held, "the failed boot kept the lock"
    again.release()
