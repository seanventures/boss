"""THE PERF BUDGET TIER BITES, AND EVERY GATE RUNS IT (ci/perf-budget-tier, 2027-01-01).

A change that made a console page take 60 s passed every merge gate: they checked that features
work, never how fast. tests/e2e/perf_budget measures the key pages and the read APIs they call,
idle and under load, against budgets.yaml. This proves, without booting a stack, that:

  * a page or route over its budget FAILS, a page that never loaded FAILS, and a KNOWN item is
    reported (KNOWN-OVER) rather than hidden, with a loud note the day it comes in under budget;
  * the budgets file holds the operator's numbers (2.5 s a page, 400 ms a read route);
  * the tier covers the pages the operator named;
  * scripts/e2e-gate.sh, the cloud gate, the release tier list and CI all run it.
"""
from __future__ import annotations

import math
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "tests"), str(ROOT), str(ROOT / "engine")]

from e2e.perf_budget import budget as bud  # noqa: E402


def _budgets(**kw) -> bud.Budgets:
    return bud.Budgets(**{"page_ms": 2500.0, "api_p95_ms": 400.0, **kw})


def test_the_checked_in_budgets_are_the_operators_numbers():
    b = bud.load_budgets()
    assert b.page_ms == 2500 and b.api_p95_ms == 400
    raw = yaml.safe_load(bud.BUDGETS_FILE.read_text())
    assert set(raw) == {"defaults", "pages", "routes", "known"}


def test_a_slow_page_fails_and_a_fast_one_passes():
    b = _budgets()
    slow = bud.judge_page("project", "idle", [60_000, 59_000, 61_000], b)
    fast = bud.judge_page("home", "idle", [800, 900, 4000], b)      # one hiccup: the median holds
    code, _ = bud.verdict([slow, fast], b)
    assert code == 1 and slow.status == "FAIL" and fast.status == "PASS"
    assert fast.value_ms == 900


def test_a_page_that_never_loaded_fails():
    b = _budgets()
    never = bud.judge_page("setup", "load", [], b)
    code, _ = bud.verdict([never], b)
    assert code == 1 and never.status == "NO-DATA" and math.isnan(never.value_ms)


def test_a_slow_read_route_fails_on_its_p95_and_overrides_apply():
    b = _budgets(routes={"/v1/slow-but-reasoned": 900.0})
    samples = [50.0] * 18 + [700.0, 800.0]          # p95 of 20 = the 19th = 700
    route = bud.judge_route("/v1/projects/{id}/overview", "load", samples, b)
    allowed = bud.judge_route("/v1/slow-but-reasoned", "load", samples, b)
    code, _ = bud.verdict([route, allowed], b)
    assert route.value_ms == 700 and route.status == "FAIL"
    assert allowed.status == "PASS" and code == 1


def test_a_known_item_is_reported_not_hidden_and_said_when_it_recovers():
    b = _budgets(known={"page:project": "perf-fix", "api:GET /v1/fast": "perf-fix"})
    slow = bud.judge_page("project", "idle", [9000, 9000, 9000], b)
    fast = bud.judge_route("/v1/fast", "idle", [10.0] * 10, b)
    code, notes = bud.verdict([slow, fast], b)
    assert code == 0 and slow.status == "KNOWN-OVER" and fast.status == "PASS"
    assert any("take it off the list" in n and "api:GET /v1/fast" in n for n in notes)
    assert "KNOWN-OVER" in bud.table([slow, fast])


def test_routes_fold_ids_and_keep_words():
    ids = ["boss-dogfood", "org_boss"]
    assert bud.route_of("http://c/v1/projects/boss-dogfood/overview?x=1", ids) == "/v1/projects/{id}/overview"
    assert bud.route_of("http://c/v1/code-tasks/ctr_7f3a9b2c/conversation", ids) == "/v1/code-tasks/{id}/conversation"
    assert bud.route_of("http://c/v1/decisions/inbox", ids) == "/v1/decisions/inbox"
    assert bud.route_of("http://c/v1/runs/3f2a1b4c-1111-2222-3333-444455556666", ids) == "/v1/runs/{id}"
    assert bud.is_read_api("http://c/v1/projects", "http://c")
    assert bud.is_read_api("http://c/api/system-resources", "http://c")
    assert not bud.is_read_api("http://c/_next/static/chunk.js", "http://c")
    assert not bud.is_read_api("http://elsewhere/v1/projects", "http://c")
    assert not bud.is_read_api("http://c/v1/events/stream", "http://c")


def test_the_tier_covers_the_pages_the_operator_named():
    from e2e.perf_budget.run import PAGES

    names = {p.name for p in PAGES}
    assert {"home", "projects", "project", "build", "setup", "meetings", "decisions",
            "code_browser"} <= names


def test_every_gate_runs_the_tier():
    gate = (ROOT / "scripts/e2e-gate.sh").read_text()
    assert 'perf_budget) exec "$ROOT/scripts/perf-budget.sh" "$@" ;;' in gate
    cloud = (ROOT / "scripts/ci/cloud_gate.sh").read_text()
    assert 'ONLY="tiers,plumbing,engines,onboarding_chain,complex_app,perf_budget"' in cloud
    assert "for TIER in plumbing engines onboarding_chain complex_app perf_budget; do" in cloud
    tiers = yaml.safe_load((ROOT / "tests/tiers.yaml").read_text())
    assert "scripts/e2e-gate.sh perf_budget" in tiers["P0"]["release"]
    ci = yaml.safe_load((ROOT / ".github/workflows/core-smoke.yml").read_text())
    job = ci["jobs"]["perf-budget"]
    assert any("scripts/perf-budget.sh" in str(step.get("run", "")) for step in job["steps"])
