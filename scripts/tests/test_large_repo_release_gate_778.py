"""Deterministic contract/unit tests for BOSSAPP-778: Large-Repo Release Gate.

Verifies EVERY assertion path in `scripts/e2e_gate_large_repo.py` and the brief
`tests/e2e/briefs/existing_large_repo.md` without calling external paid APIs.
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("e2e_gate_large_repo", ROOT / "scripts" / "e2e_gate_large_repo.py")
gate = importlib.util.module_from_spec(_spec)
sys.modules["e2e_gate_large_repo"] = gate
_spec.loader.exec_module(gate)  # type: ignore[union-attr]


def _ev(kind: str, **data):
    return {"event_type": kind, "data": data}


# ── Brief & hygiene ──────────────────────────────────────────────────────────────────────────

def test_large_repo_brief_parses_cleanly_with_bounded_budget_and_no_secrets():
    brief = gate.load_large_repo_brief()
    assert brief.ticket == "BOSSAPP-778"
    assert 0 < brief.budget_min <= 20.0
    assert brief.engine == "claude_code"
    assert brief.auth_mode == "subscription_cli"
    assert brief.test_commands
    assert len(brief.acceptance_criteria) >= 3
    raw = gate.BRIEF_PATH.read_text(encoding="utf-8")
    for forbidden in ("ghp_", "github_pat_", "sk-ant-", "paramg"):
        assert forbidden not in raw


def test_large_repo_brief_refuses_budget_over_20_min(tmp_path):
    bad = tmp_path / "bad.md"
    bad.write_text("---\ntitle: Too slow\nbudget_min: 25\n---\nbody\n", encoding="utf-8")
    with pytest.raises(gate.GateError, match="budget_min"):
        gate.load_large_repo_brief(bad)


# ── 1. Non-main binding branch (resolved + PR base) ─────────────────────────────────────────

def test_non_main_branch_binding_passes_and_catches_every_regression():
    good_events = [
        _ev(
            "code_task.base_branch_resolved",
            base_branch="rel/rc10.10-kg",
            source="project_binding",
            pr_base="rel/rc10.10-kg",
            pr_source="project_binding",
        )
    ]
    ok = gate.check_non_main_branch_binding(
        good_events, binding_branch="rel/rc10.10-kg", origin_default="main", pr_base_ref="rel/rc10.10-kg"
    )
    assert ok.status == "PASS", ok.detail

    # Binding equals origin default -> FAIL
    same = gate.check_non_main_branch_binding(
        good_events, binding_branch="main", origin_default="main", pr_base_ref="main"
    )
    assert same.status == "FAIL" and "differ" in same.detail

    # Missing event -> FAIL
    missing = gate.check_non_main_branch_binding(
        [], binding_branch="rel/rc10.10-kg", origin_default="main", pr_base_ref="rel/rc10.10-kg"
    )
    assert missing.status == "FAIL" and "missing" in missing.detail

    # Resolved to main instead of binding -> FAIL
    wrong_resolved = gate.check_non_main_branch_binding(
        [_ev("code_task.base_branch_resolved", base_branch="main", source="fallback_main", pr_base="main")],
        binding_branch="rel/rc10.10-kg",
        origin_default="main",
        pr_base_ref="rel/rc10.10-kg",
    )
    assert wrong_resolved.status == "FAIL" and "base_branch_resolved" in wrong_resolved.detail

    # PR opened against main instead of binding -> FAIL
    wrong_pr = gate.check_non_main_branch_binding(
        good_events, binding_branch="rel/rc10.10-kg", origin_default="main", pr_base_ref="main"
    )
    assert wrong_pr.status == "FAIL" and "PR base" in wrong_pr.detail


# ── 2. Second project + Claude subscription CLI login ───────────────────────────────────────

def test_second_project_and_claude_subscription_login_assertions():
    ok = gate.check_second_project_and_claude_login(
        project_id="boss-platform",
        default_project_id="boss-dogfood",
        claude_login_status={"state": "ok", "logged_in": True, "minutes_left": 90},
        sandbox_logged_in=True,
    )
    assert ok.status == "PASS", ok.detail

    # Running in default project -> FAIL
    same_proj = gate.check_second_project_and_claude_login(
        project_id="boss-dogfood",
        default_project_id="boss-dogfood",
        claude_login_status={"state": "ok", "logged_in": True, "minutes_left": 90},
        sandbox_logged_in=True,
    )
    assert same_proj.status == "FAIL" and "second project" in same_proj.detail

    # Expired Claude CLI login -> FAIL
    expired = gate.check_second_project_and_claude_login(
        project_id="boss-platform",
        default_project_id="boss-dogfood",
        claude_login_status={"state": "expired", "logged_in": False, "minutes_left": 0},
        sandbox_logged_in=True,
    )
    assert expired.status == "FAIL" and "not active" in expired.detail

    # Sandbox agent not logged in -> FAIL
    no_sandbox = gate.check_second_project_and_claude_login(
        project_id="boss-platform",
        default_project_id="boss-dogfood",
        claude_login_status={"state": "ok", "logged_in": True, "minutes_left": 90},
        sandbox_logged_in=False,
    )
    assert no_sandbox.status == "FAIL" and "sandboxed agent" in no_sandbox.detail


# ── 3. Tracked symlink + over-budget context pack (real code_agent._pack) ───────────────────

def test_symlink_and_over_budget_context_pack_on_real_large_repo_fixture(tmp_path):
    fx = gate.create_large_repo_fixture(tmp_path, source_files=28, bytes_per_file=8192)
    repo = fx["repo_dir"]
    assert (repo / "tests" / "stubs" / "ssh").is_symlink()

    # Use a scan budget smaller than total repo bytes to prove over-budget packing degrades cleanly
    res = gate.check_symlink_and_context_budget(
        repo,
        task_text="helper_line module_001",
        max_bytes=60_000,
        min_source_bytes=128 * 1024,
        scan_budget_override=48 * 1024,
    )
    assert res.status == "PASS", res.detail
    assert "symlink(s) safe" in res.detail

    # Removing symlink -> FAIL
    os.unlink(repo / "tests" / "stubs" / "ssh")
    no_link = gate.check_symlink_and_context_budget(
        repo, min_source_bytes=128 * 1024, scan_budget_override=48 * 1024
    )
    assert no_link.status == "FAIL" and "no tracked symlink" in no_link.detail


# ── 4. Design-stage timeout budget ──────────────────────────────────────────────────────────

def test_design_timeout_budget_assertions():
    from boss_engine.config import Settings

    s = Settings()
    ok = gate.check_design_timeout_budget(
        configured_design_timeout_s=int(s.code_agent_design_timeout_seconds),
        configured_review_timeout_s=int(s.code_agent_review_timeout_seconds),
        design_stage_seconds=180.0,
        events=[_ev("code_task.build_profile", stage="design", seconds=180.0)],
    )
    assert ok.status == "PASS", ok.detail

    too_low = gate.check_design_timeout_budget(
        configured_design_timeout_s=420,
        configured_review_timeout_s=900,
        design_stage_seconds=420.0,
    )
    assert too_low.status == "FAIL" and "1200" in too_low.detail

    timed_out = gate.check_design_timeout_budget(
        configured_design_timeout_s=1200,
        configured_review_timeout_s=900,
        design_stage_seconds=500.0,
        events=[_ev("code_task.stage_timeout", stage="design", timed_out=True)],
    )
    assert timed_out.status == "FAIL" and "timeout" in timed_out.detail


# ── 5. Self-fix reservation on subscription engine under smaller daily cap ──────────────────

def test_subscription_self_fix_reservation_under_smaller_daily_cap():
    ok = gate.check_subscription_self_fix_reservation(
        engine_kind="claude_code",
        included_in_subscription=True,
        daily_cap_usd=10.0,
        per_fix_budget_usd=20.0,
        reservation_result={"status": "reserved", "amount_usd_micros": 0},
    )
    assert ok.status == "PASS", ok.detail

    # Refused because reservation charged full per-fix budget against daily cap -> FAIL
    refused = gate.check_subscription_self_fix_reservation(
        engine_kind="claude_code",
        included_in_subscription=True,
        daily_cap_usd=10.0,
        per_fix_budget_usd=20.0,
        reservation_result={"status": "refused", "amount_usd_micros": 20_000_000, "message": "daily cap exceeded"},
    )
    assert refused.status == "FAIL" and "refused" in refused.detail

    # Non-zero hold on subscription engine -> FAIL
    nonzero = gate.check_subscription_self_fix_reservation(
        engine_kind="claude_code",
        included_in_subscription=True,
        daily_cap_usd=10.0,
        per_fix_budget_usd=20.0,
        reservation_result={"status": "reserved", "amount_usd_micros": 5_000_000},
    )
    assert nonzero.status == "FAIL" and "expected 0" in nonzero.detail


# ── 6. Armed monitor fires in second project ────────────────────────────────────────────────

def test_armed_monitor_fires_in_second_project():
    ok = gate.check_second_project_monitor_fires(
        project_id="boss-platform",
        default_project_id="boss-dogfood",
        armed_monitors=[{"id": "m1", "project_id": "boss-platform", "enabled": True}],
        fired_alerts=[{"id": "a1", "project_id": "boss-platform", "status": "firing"}],
    )
    assert ok.status == "PASS", ok.detail

    # Alert only fired in default project, not second project -> FAIL
    wrong_proj = gate.check_second_project_monitor_fires(
        project_id="boss-platform",
        default_project_id="boss-dogfood",
        armed_monitors=[{"id": "m1", "project_id": "boss-platform", "enabled": True}],
        fired_alerts=[{"id": "a1", "project_id": "boss-dogfood", "status": "firing"}],
    )
    assert wrong_proj.status == "FAIL" and "no armed monitor fired" in wrong_proj.detail


# ── 7. Bounded <=20m runtime + clean PR + PASS/FAIL table & CLI self-check ──────────────────

def test_bounded_runtime_and_pr_check():
    ok = gate.check_bounded_runtime_and_pr(
        run={"status": "completed", "pull_request_url": "https://github.com/o/r/pull/42"},
        events=[],
        elapsed_min=14.2,
        budget_min=20.0,
    )
    assert ok.status == "PASS", ok.detail

    over = gate.check_bounded_runtime_and_pr(
        run={"status": "completed", "pull_request_url": "https://github.com/o/r/pull/42"},
        events=[],
        elapsed_min=21.0,
        budget_min=20.0,
    )
    assert over.status == "FAIL" and "21.0 min > budget" in over.detail

    dirty = gate.check_bounded_runtime_and_pr(
        run={"status": "completed", "pull_request_url": "https://github.com/o/r/pull/42"},
        events=[_ev("code_task.pr_opened_with_checks_failing", failing_gates=["tests"])],
        elapsed_min=10.0,
        budget_min=20.0,
    )
    assert dirty.status == "FAIL" and "failing checks" in dirty.detail


def test_cli_self_check_emits_pass_table_and_json_report(tmp_path, capsys):
    out_file = tmp_path / "results.json"
    code = gate.main(["--self-check", "--out", str(out_file)])
    captured = capsys.readouterr().out
    assert code == 0, captured
    assert "PASS: 7 checks, 0 failed, 0 not run" in captured
    assert out_file.is_file()
    data = json.loads(out_file.read_text(encoding="utf-8"))
    assert len(data["results"]) == 7
    assert all(r["status"] == "PASS" and r["bug"] == "778" for r in data["results"])
