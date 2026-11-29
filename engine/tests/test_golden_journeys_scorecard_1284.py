"""Deterministic tests for BOSSAPP-1284:
  - 9 Golden Journeys (J1–J9) registry & contracts
  - Strict Acceptance Agent verdict gating (green ONLY when Acceptance Agent accepts every item)
  - Daily Plane reporting summary hook (policy-guarded PlaneClient + deterministic dedupe_key)
  - Executive Factory Scorecard (first-pass PR merge rate, median time-to-PR, acceptance pass
    rate, J1–J9 streak/pass rate, real cost per merged PR by model tier & engine)
  - API route contract & @permit declaration on GET /v1/golden-journeys/scorecard.
"""
from __future__ import annotations

from datetime import date, timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from apps.api.app.routes_golden_journeys import build_golden_journeys_router
from boss_engine.identity import P
from boss_engine.services.golden_journeys import (
    definitions as d,
    plane_reporter,
    results,
    runner,
    scorecard,
)


# ── 1. Full 9 Golden Journeys (J1–J9) registry & contracts ──────────────────────────────────

def test_core_nine_golden_journeys_registered_and_valid():
    core = d.core_journeys()
    assert [j.id for j in core] == [f"J{n}" for n in range(1, 10)]
    for j in core:
        assert j.steps, f"{j.id} must define at least one step"
        assert j.acceptance, f"{j.id} must define at least one acceptance item"
        assert j.id in d.CORE_JOURNEY_CONTRACTS


def test_journey_registry_covers_all_nine_core_journeys_with_metadata():
    reg = d.journey_registry()
    by_id = {entry["id"]: entry for entry in reg}
    for jid in d.CORE_JOURNEY_IDS:
        assert jid in by_id
        entry = by_id[jid]
        assert entry["core"] is True
        assert entry["stack"]
        assert entry["flow"]
        assert entry["steps_count"] >= 1
        assert entry["acceptance_count"] >= 1
        assert entry["capabilities"]
    # Spot-check key stacks/flows from BOSSAPP-1284
    assert by_id["J1"]["stack"] == "node-react"
    assert by_id["J2"]["stack"] == "go"
    assert by_id["J3"]["stack"] == "java-spring-maven"
    assert by_id["J4"]["stack"] == "multi-repo"
    assert "repair_round" in by_id["J5"]["capabilities"]
    assert "approval_gate" in by_id["J6"]["capabilities"]
    assert by_id["J7"]["stack"] == "identity-okta"
    assert "api_onboarding" in by_id["J8"]["capabilities"]
    assert "runbook_remediation" in by_id["J9"]["capabilities"]


def test_core_journeys_raises_if_any_j1_j9_missing(tmp_path):
    # Copy only J1 into tmp_path; core_journeys must fail naming missing J2..J9.
    (tmp_path / "J1.json").write_text((d.DEFS_DIR / "J1.json").read_text(encoding="utf-8"), encoding="utf-8")
    with pytest.raises(d.DefinitionError, match="missing core golden journeys"):
        d.core_journeys(tmp_path)


# ── 2. Strict Acceptance Agent verdict gating ───────────────────────────────────────────────

@pytest.mark.parametrize(
    "record, expected_items, want_ok",
    [
        ({"verdict": "met", "items": [{"n": 1, "status": "met"}, {"n": 2, "status": "met"}]}, 2, True),
        ({"verdict": "not_met", "items": [{"n": 1, "status": "met"}]}, 1, False),
        ({"verdict": "failed", "items": [{"n": 1, "status": "met"}]}, 1, False),
        ({"verdict": "rejected", "items": [{"n": 1, "status": "met"}]}, 1, False),
        ({"verdict": None, "items": [{"n": 1, "status": "met"}]}, 1, False),
        ({}, 1, False),
        (None, 1, False),
        ({"verdict": "met", "items": []}, 1, False),
        ({"verdict": "met", "items": [{"n": 1, "status": "met"}]}, 2, False),
        ({"verdict": "met", "items": [{"n": 1, "status": "met"}, {"n": 2, "status": "unjudged"}]}, 2, False),
        ({"verdict": "met", "items": [{"n": 1, "status": "met"}, {"n": 2, "status": "missing"}]}, 2, False),
    ],
)
def test_acceptance_verdict_is_green_strict_gating(record, expected_items, want_ok):
    ok, why = runner.acceptance_verdict_is_green(record, expected_items=expected_items)
    assert ok is want_ok
    if want_ok:
        assert why == ""
    else:
        assert why


def test_runner_never_marks_journey_green_when_acceptance_agent_rejects_or_omits():
    j1 = {j.id: j for j in d.load_all()}["J1"]

    class GoodApi:
        mode = "scripted"

        def call(self, method: str, path: str, body: Any = None):
            if method == "POST":
                return 200, {"run_id": "crun_1"}
            if path.endswith("/gates"):
                return 200, {
                    "gates": [
                        {"name": "code_review_passed", "ok": True},
                        {"name": "acceptance_met", "ok": True},
                    ]
                }
            return 200, {"status": "completed", "pull_request_url": "https://example.test/pr/1"}

        def drain(self) -> str:
            return "drained"

    vars_ = {
        "project_id": "p1",
        "owner": "org",
        "repo": "app",
        "ticket_title": "Slug",
        "ticket_body": "Build slug",
        "ticket_criteria": ["works"],
    }
    green_row = runner.run_journey(j1, GoodApi(), variables=vars_, sleep=lambda _: None)
    assert green_row["status"] == runner.GREEN
    assert green_row["verdict"] == "met"

    # Empty / missing verdict reply -> RED
    empty_row = runner.run_journey(j1, GoodApi(), variables=vars_, judge=lambda _r: "", sleep=lambda _: None)
    assert empty_row["status"] == runner.RED

    # Rejected verdict reply -> RED
    rejected_row = runner.run_journey(
        j1, GoodApi(), variables=vars_, judge=lambda _r: "ACCEPTANCE: NOT MET", sleep=lambda _: None
    )
    assert rejected_row["status"] == runner.RED

    # Rejudge refuses forged/missing reply
    assert results.rejudge(green_row, j1) == (True, "")
    assert results.rejudge({**green_row, "reply": "ACCEPTANCE: NOT MET"}, j1)[0] is False


# ── 3. Executive Factory Scorecard calculation ──────────────────────────────────────────────

TODAY = date(2026, 11, 29)


def _j1_j9_day(day: date, *, host: str = "laptop", red: tuple[str, ...] = (), mode: str = "real", source: str = "run"):
    return [
        {
            "host": host,
            "day": day,
            "journey_id": jid,
            "status": "red" if jid in red else "green",
            "mode": mode,
            "source": source,
        }
        for jid in d.CORE_JOURNEY_IDS
    ]


def test_executive_scorecard_computes_all_five_kpis_accurately():
    builds = [
        # 1. First-pass merged PR, claude_code subscription ($0), fast tier, 300s
        {
            "unit_id": "b1", "harness": "claude_code", "route_tier": "fast", "terminal_state": "completed",
            "pr_opened": True, "pr_merged": True, "pr_reverted": False, "retries": 0, "steers": 0,
            "gates_passed": 4, "gates_failed": 0, "review_approved": True,
            "cost_usd": 0.0, "wall_time_s": 300,
        },
        # 2. First-pass merged PR, codex paid ($2.00), standard tier, 600s
        {
            "unit_id": "b2", "harness": "codex", "route_tier": "standard", "terminal_state": "completed",
            "pr_opened": True, "pr_merged": True, "pr_reverted": False, "retries": 0, "steers": 0,
            "gates_passed": 4, "gates_failed": 0, "review_approved": True,
            "cost_usd": 2.0, "wall_time_s": 600,
        },
        # 3. Merged PR but had 1 retry (NOT first-pass), codex paid ($4.00), standard tier, 900s
        {
            "unit_id": "b3", "harness": "codex", "route_tier": "standard", "terminal_state": "completed",
            "pr_opened": True, "pr_merged": True, "pr_reverted": False, "retries": 1, "steers": 0,
            "gates_passed": 4, "gates_failed": 0, "review_approved": True,
            "cost_usd": 4.0, "wall_time_s": 900,
        },
        # 4. Opened PR, NOT merged, failed acceptance gate, frontier tier ($6.00), 1200s
        {
            "unit_id": "b4", "harness": "native", "route_tier": "frontier", "terminal_state": "completed",
            "pr_opened": True, "pr_merged": False, "pr_reverted": False, "retries": 0, "steers": 1,
            "gates_passed": 2, "gates_failed": 1, "failed_gates": ["acceptance_met"], "review_approved": False,
            "cost_usd": 6.0, "wall_time_s": 1200,
        },
        # 5. Failed build without PR, paid ($3.00), frontier tier (still counts in real spend!)
        {
            "unit_id": "b5", "harness": "native", "route_tier": "frontier", "terminal_state": "failed",
            "pr_opened": False, "pr_merged": False, "pr_reverted": False, "retries": 2, "steers": 0,
            "gates_passed": 0, "gates_failed": 2, "review_approved": False,
            "cost_usd": 3.0, "wall_time_s": 1800,
        },
    ]

    # 3 consecutive green days across all J1–J9 + 1 earlier day with J5 red
    # Plus scripted and posted noise that MUST NOT count.
    jrows = (
        _j1_j9_day(TODAY)
        + _j1_j9_day(TODAY - timedelta(days=1))
        + _j1_j9_day(TODAY - timedelta(days=2))
        + _j1_j9_day(TODAY - timedelta(days=3), red=("J5",))
        + [{"host": "laptop", "day": TODAY, "journey_id": "J10", "status": "red", "mode": "real", "source": "run"}]
        + _j1_j9_day(TODAY - timedelta(days=4), mode="scripted")
        + _j1_j9_day(TODAY - timedelta(days=5), source="posted")
    )

    sc = scorecard.compute_executive_scorecard(builds, jrows, window_days=30, hosts=["laptop"], now=TODAY)

    # First-pass PR merge rate: 2 of 4 opened PRs (b1, b2) = 0.5; raw merge rate: 3 of 4 = 0.75
    assert sc["prs_opened"] == 4
    assert sc["prs_merged"] == 3
    assert sc["first_pass_merged"] == 2
    assert sc["first_pass_pr_merge_rate"] == pytest.approx(0.5)
    assert sc["pr_merge_rate"] == pytest.approx(0.75)

    # Median time-to-PR across completed PR-opening builds [300, 600, 900, 1200] -> 750.0s (12.5 min)
    assert sc["median_time_to_pr_s"] == pytest.approx(750.0)
    assert sc["median_time_to_pr_min"] == pytest.approx(12.5)

    # Acceptance pass rate: 3 passed (b1, b2, b3) out of 5 = 0.6
    assert sc["acceptance_passed"] == 3
    assert sc["acceptance_total"] == 5
    assert sc["acceptance_pass_rate"] == pytest.approx(0.6)

    # Golden journeys J1–J9: 3-day streak, 35 green out of 36 core runs (4 days * 9 - 1 red)
    gj = sc["golden_journeys"]
    assert gj["core_total"] == 9
    assert gj["streak_days"] == 3
    assert gj["needed_days"] == 5
    assert gj["freeze_lifted"] is False
    assert gj["today_green_count"] == 9
    assert gj["runs_total"] == 36
    assert gj["runs_green"] == 35
    assert gj["pass_rate_j1_j9"] == pytest.approx(35 / 36, rel=1e-3)
    assert [row["id"] for row in gj["per_journey"]] == list(d.CORE_JOURNEY_IDS)

    # Real cost per merged PR: total $15.00 across 3 merged PRs = $5.00/merged PR
    rc = sc["real_cost_per_merged_pr"]
    assert rc["real_cost_usd"] == pytest.approx(15.0)
    assert rc["merged_prs"] == 3
    assert rc["cost_per_merged_pr_usd"] == pytest.approx(5.0)

    by_tier = {row["tier"]: row for row in rc["by_tier"]}
    assert by_tier["fast"]["cost_per_merged_pr_usd"] == pytest.approx(0.0)
    assert by_tier["standard"]["real_cost_usd"] == pytest.approx(6.0)
    assert by_tier["standard"]["merged_prs"] == 2
    assert by_tier["standard"]["cost_per_merged_pr_usd"] == pytest.approx(3.0)
    assert by_tier["frontier"]["merged_prs"] == 0
    assert by_tier["frontier"]["cost_per_merged_pr_usd"] is None

    by_engine = {row["engine"]: row for row in rc["by_engine"]}
    assert by_engine["claude_code"]["label"] == "Claude Code"
    assert by_engine["claude_code"]["cost_per_merged_pr_usd"] == pytest.approx(0.0)
    assert by_engine["codex"]["cost_per_merged_pr_usd"] == pytest.approx(3.0)
    assert by_engine["native"]["cost_per_merged_pr_usd"] is None


def test_executive_scorecard_handles_empty_inputs_cleanly():
    sc = scorecard.compute_executive_scorecard([], [], window_days=7, hosts=["laptop"], now=TODAY)
    assert sc["builds_total"] == 0
    assert sc["first_pass_pr_merge_rate"] is None
    assert sc["median_time_to_pr_s"] is None
    assert sc["acceptance_pass_rate"] is None
    assert sc["golden_journeys"]["streak_days"] == 0
    assert sc["golden_journeys"]["pass_rate_j1_j9"] is None
    assert sc["real_cost_per_merged_pr"]["cost_per_merged_pr_usd"] is None


# ── 4. Daily Plane reporting summary hook ───────────────────────────────────────────────────

def test_plane_reporter_skips_cleanly_when_unconfigured(monkeypatch):
    monkeypatch.delenv("BOSS_JOURNEY_PLANE_PROJECT_ID", raising=False)
    monkeypatch.delenv("BOSS_JOURNEY_PLANE_ISSUE_ID", raising=False)
    summary_data = {"today": "2026-11-29", "green_days": 2, "needed": 5, "freeze_lifted": False,
                    "hosts": ["laptop"], "journeys": [{"id": "J1", "title": "Ticket to PR",
                    "today": {"laptop": {"status": "green", "verdict": "met"}}}]}
    out = plane_reporter.report_daily_summary(None, summary_data=summary_data)
    assert out["ok"] is True
    assert out["posted"] is False
    assert out["skipped_reason"] == "plane_target_not_configured"
    assert out["dedupe_key"].startswith("gj-plane-report:")
    assert "BOSS Daily Golden Journeys Report" in out["markdown"]


def test_plane_reporter_posts_via_plane_client_with_dedupe_key_and_scorecard():
    calls: list[tuple[str, str, str]] = []

    class FakePlaneClient:
        def enabled(self) -> bool:
            return True

        def add_comment(self, project_id: str, issue_id: str, comment_html: str) -> bool:
            calls.append((project_id, issue_id, comment_html))
            return True

    sc = scorecard.compute_executive_scorecard(
        [{"unit_id": "b1", "harness": "codex", "route_tier": "standard", "terminal_state": "completed",
          "pr_opened": True, "pr_merged": True, "pr_reverted": False, "retries": 0, "steers": 0,
          "gates_passed": 3, "gates_failed": 0, "cost_usd": 1.5, "wall_time_s": 420}],
        _j1_j9_day(TODAY),
        hosts=["laptop"],
        now=TODAY,
    )
    summary_data = {
        "today": TODAY.isoformat(),
        "green_days": 5,
        "needed": 5,
        "freeze_lifted": True,
        "hosts": ["laptop"],
        "journeys": [
            {"id": jid, "title": f"Journey {jid}", "today": {"laptop": {"status": "green", "verdict": "met"}}}
            for jid in d.CORE_JOURNEY_IDS
        ],
    }
    out = plane_reporter.report_daily_summary(
        None,
        summary_data=summary_data,
        scorecard=sc,
        plane_project_id="proj-plane-1",
        plane_issue_id="issue-1284",
        host="laptop",
        client=FakePlaneClient(),
    )
    assert out["ok"] is True and out["posted"] is True
    assert out["dedupe_key"] == f"gj-plane-report:laptop:{TODAY.isoformat()}"
    assert len(calls) == 1
    proj, issue, body = calls[0]
    assert proj == "proj-plane-1" and issue == "issue-1284"
    assert f"dedupe_key:gj-plane-report:laptop:{TODAY.isoformat()}" in body
    assert "Executive Factory Scorecard" in body
    assert "First-pass PR merge rate" in body
    assert "$1.50" in body


# ── 5. API route contract & @permit declaration ─────────────────────────────────────────────

def test_golden_journeys_scorecard_route_has_permit_and_returns_executive_payload():
    class _StubConn:
        def begin_nested(self):
            return self

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, *args, **kwargs):
            class _Res:
                def mappings(self):
                    return self

                def all(self):
                    return []

                def first(self):
                    return None

            return _Res()

    class _StubEngine:
        def begin(self):
            return _StubConn()

    from boss_engine.identity.declarations import access_of

    router = build_golden_journeys_router(engine_getter=_StubEngine)
    route = next(r for r in router.routes if getattr(r, "path", "") == "/v1/golden-journeys/scorecard")
    perm = access_of(route.endpoint)
    assert perm is not None, "GET /v1/golden-journeys/scorecard must declare @permit(...)"
    assert perm.permission == P.ASSURANCE_READ

    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    resp = client.get("/v1/golden-journeys/scorecard?window_days=30")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    for key in (
        "first_pass_pr_merge_rate",
        "median_time_to_pr_s",
        "acceptance_pass_rate",
        "golden_journeys",
        "real_cost_per_merged_pr",
        "registry",
    ):
        assert key in body
    assert [r["id"] for r in body["registry"][:9]] == list(d.CORE_JOURNEY_IDS)
