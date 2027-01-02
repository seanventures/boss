"""THE HOT PATHS' STATEMENTS CAN EACH USE AN INDEX (perf/hot-query-plans, 2027-01-01).

Measured on the 8 GB laptop install before this change:
  * the expired-hold sweep every budget read, reserve and job claim runs hashed a parallel scan
    of every events partition (the legacy "reconciliation required" check looked up by
    entity_id alone): ~600 MB read and 0.65 s a call; scoped to the hold's project, 9 ms;
  * a hold's outcome was found by seq-scanning receipts (451 MB) and cost_receipts;
  * the Projects list's Easy Mode / waiting-for-consent reads walked every receipt a project
    has to find its factory.launch ones: 0.78 s a project cold.

A test database is too small for time to show any of it, so this asserts the plan's shape
(plan_guard: sequential scans priced out, a hot table still scanned sequentially has no usable
index; a receipts read narrows by effect_kind in its index condition).
"""
from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text

from apps.api.tests.plan_guard import scans_of, seq_scans, statements_of
from boss_engine.config import Settings
from boss_engine.services import factory_launch
from boss_engine.services.budget import BudgetGovernor
from boss_engine.services.project_experience import needs


@pytest.fixture()
def project(engine):
    pid = f"p_{uuid.uuid4().hex[:10]}"
    with engine.begin() as c:
        wid = c.execute(text("SELECT workspace_id FROM projects LIMIT 1")).scalar()
        if wid is None:
            org, wid = f"org_{pid}", f"ws_{pid}"
            c.execute(text("INSERT INTO orgs (id, name) VALUES (:i, 'plan guard')"), {"i": org})
            c.execute(text("INSERT INTO workspaces (id, org_id, name) VALUES (:i, :o, 'plan guard')"),
                      {"i": wid, "o": org})
        c.execute(text("INSERT INTO projects (id, workspace_id, name, slug) "
                       "VALUES (:i, :w, 'plan guard', :s)"), {"i": pid, "w": wid, "s": pid})
        # An expired positive hold, so the sweep reads its outcome (receipts, cost_receipts).
        c.execute(text("INSERT INTO budget_reservations (id, project_id, category, "
                       "amount_usd_micros, reason, status, expires_at, created_at) VALUES "
                       "(:i, :p, 'model', 1000, 'plan guard', 'active', "
                       "now() - interval '1 hour', now() - interval '2 hours')"),
                  {"i": f"res_{uuid.uuid4().hex[:10]}", "p": pid})
    yield pid
    with engine.begin() as c:
        for table in ("cost_receipts", "budget_reservations", "decisions", "events", "receipts"):
            with c.begin_nested():
                c.execute(text(f"DELETE FROM {table} WHERE project_id=:p"), {"p": pid})
        c.execute(text("DELETE FROM projects WHERE id=:p"), {"p": pid})


def _plans(engine, fn):
    with engine.begin() as c:
        statements = statements_of(c, fn)
        scans = scans_of(c, statements)
        c.rollback()
    return statements, scans


@pytest.mark.parametrize("scoped", [True, False], ids=["one project", "every project"])
def test_the_expired_hold_sweep_never_scans_events_or_receipts(engine, project, scoped):
    governor = BudgetGovernor(Settings())
    statements, scans = _plans(engine, lambda c: governor.reconcile_expired_reservations(
        c, project if scoped else None))
    assert any("budget_reservations" in s for s, _ in statements)
    bad = [s for s in scans if s["node"] == "Seq Scan"]
    assert not bad, bad


def test_easy_mode_and_kept_launch_reads_narrow_receipts_by_effect_kind(engine, project):
    def reads(c):
        needs._is_easy_mode_project(c, project)
        needs.prod_waits_by_project(c, [project])
        factory_launch.kept_for_projects(c, [project])

    _, scans = _plans(engine, reads)
    receipts = [s for s in scans if s["table"] == "receipts"]
    assert receipts, scans
    for s in receipts:
        assert s["node"] != "Seq Scan", s
        assert "effect_kind" in s["cond"], s


def test_the_guard_sees_a_statement_no_index_serves(engine):
    """The guard itself: a lookup by a JSON field nothing indexes is reported."""
    with engine.begin() as c:
        found = seq_scans(c, [("SELECT 1 FROM receipts WHERE result->>'plan_guard' = %(v)s",
                               {"v": "x"})])
        c.rollback()
    assert found and found[0][0] == "receipts"
