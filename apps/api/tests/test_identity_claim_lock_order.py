"""The first Owner's claim and the shadow-report flush take the org's locks in ONE order.

P0 flake (#685 and others): `test_h2_*claim*` sometimes died with `deadlock detected`. The claim
writes identity_settings (the bound public origin) and then appends `bootstrap.claimed` under the
org's audit advisory lock; the shadow flush (a background thread in every API process) appended
`authz.shadow_deny` under that same audit lock FIRST and wrote policy.extra after. A claim landing
during a flush was an ABBA deadlock, in a customer's install as much as in the suite.

This test makes that interleaving happen every time: the claim stops right after it has written
the settings row, the flush runs until Postgres shows it waiting on a lock, then the claim goes on.
With the reverse order one side is aborted as a deadlock; with the fixed order both commit.
"""
from __future__ import annotations

import threading
import time
from datetime import date

from sqlalchemy import text

from apps.api.tests.identity_s1_world import STRONG, world  # noqa: F401,F811  (world is a fixture)
from boss_engine.config import get_settings
from boss_engine.identity import claim as claim_module
from boss_engine.identity import shadow_report
from boss_engine.identity.enforcement import LedgerKey

LOCAL = "http://localhost:3000"


class _OneDenial:
    """A ledger holding one new would-deny, so the flush appends an audit event."""

    def __init__(self) -> None:
        self.key = LedgerKey(date.today(), "lock_order_probe", "GET", "/v1/lock-order-probe",
                             "probe.read", "missing_permission", "user")

    def snapshot(self):
        return {self.key: 1}


def _wait_for_a_lock_waiter(engine, timeout: float = 20.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with engine.connect() as c:
            n = c.execute(text("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                               "AND wait_event_type = 'Lock'")).scalar()
        if n:
            return True
        time.sleep(0.05)
    return False


def test_a_claim_during_a_shadow_flush_never_deadlocks(world, engine, monkeypatch):  # noqa: F811
    from fastapi.testclient import TestClient
    from apps.api.app.main import app

    monkeypatch.setattr(get_settings(), "public_url", "")
    monkeypatch.setattr(get_settings(), "legacy_console_password", "the-old-shared-password")
    shadow_report.forget_flushed()

    bound, go = threading.Event(), threading.Event()
    real_bind = claim_module._bind_public_origin  # noqa: SLF001

    def bind_then_pause(db, org_id, origin, *, by):
        real_bind(db, org_id, origin, by=by)       # the claim now holds the settings row
        bound.set()
        assert go.wait(30), "the test never released the claim"

    monkeypatch.setattr(claim_module, "_bind_public_origin", bind_then_pause)

    results: dict[str, object] = {}

    def do_claim() -> None:
        try:
            r = TestClient(app, base_url=LOCAL).post(
                "/v1/auth/setup/claim", headers={"Origin": LOCAL, "Sec-Fetch-Site": "same-origin"},
                json={"name": "O", "email": "o@example.test", "password": STRONG,
                      "legacy_password": "the-old-shared-password"})
            results["claim"] = (r.status_code, r.text)
        except Exception as exc:  # noqa: BLE001
            results["claim"] = exc

    def do_flush() -> None:
        try:
            with engine.begin() as db:
                shadow_report.flush(db, ledger=_OneDenial())
            results["flush"] = "ok"
        except Exception as exc:  # noqa: BLE001
            results["flush"] = exc

    claimer = threading.Thread(target=do_claim, daemon=True)
    claimer.start()
    try:
        assert bound.wait(30), f"the claim never reached the origin binding: {results}"
        flusher = threading.Thread(target=do_flush, daemon=True)
        flusher.start()
        # the flush runs until it must wait on the claim's settings row
        assert _wait_for_a_lock_waiter(engine), "the flush never waited on the claim"
    finally:
        go.set()
    claimer.join(60)
    flusher.join(60)
    shadow_report.forget_flushed()

    assert results.get("flush") == "ok", f"flush: {results.get('flush')!r}"
    status = results.get("claim")
    assert isinstance(status, tuple) and status[0] == 200, f"claim: {status!r}"
    with engine.begin() as db:
        assert db.execute(text("SELECT count(*) FROM identity_security_events "
                               "WHERE event_type = 'authz.shadow_deny'")).scalar() >= 1


def test_the_api_suite_runs_no_background_shadow_flusher():
    """The app is imported at collection time, before PYTEST_CURRENT_TEST exists, so the router's
    'not under pytest' check alone started the flusher: a 60 s thread writing to the suite's
    database behind every test. conftest stops it."""
    flusher = shadow_report._flusher  # noqa: SLF001
    assert flusher is None or not flusher.is_alive() or shadow_report._flusher_stop.is_set()  # noqa: SLF001
