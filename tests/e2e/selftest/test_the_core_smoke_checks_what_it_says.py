"""The core use cases smoke check (scripts/core-smoke.sh) stays wired, without Docker or a browser.

The check itself boots a stack; these are the parts that drift silently in a normal change: a
console area renamed under it, the statement-per-row rule loosened, the gate entry dropped.
"""
from __future__ import annotations

from pathlib import Path

import yaml

from e2e.core import smoke
from e2e.harness.discover import console_areas

ROOT = Path(__file__).resolve().parents[3]
WEB_APP = ROOT / "apps" / "web" / "app"


def test_every_page_it_opens_exists_in_the_console():
    areas = {a.id for a in console_areas()}
    for page in smoke.console_pages():
        if page.area:
            assert page.area in areas, f"{page.name}: no console area {page.area!r} in ConsoleShell.tsx"
        else:
            route = WEB_APP / page.path.lstrip("/") / "page.tsx"
            assert route.exists(), f"{page.name}: no page at {route.relative_to(ROOT)}"


def test_it_covers_the_core_screens():
    names = {p.name for p in smoke.console_pages()}
    for must in ("command_center", "projects", "project", "code_tasks", "build_detail", "workflows",
                 "workflow_editor", "workflow_run", "agent_studio", "approvals", "identity_overview",
                 "identity_people", "identity_agents", "identity_roles", "identity_groups", "setup",
                 "settings", "activity", "observability", "knowledge_graph"):
        assert must in names, f"the core smoke no longer opens {must}"


def test_a_statement_per_row_fails_and_a_constant_count_passes():
    names = list(smoke.LIST_ENDPOINTS)
    small = {n: {"status": 200, "queries": 9, "rows": 5} for n in names}
    flat = {n: {"status": 200, "queries": 9 + smoke.STATEMENT_SLACK, "rows": 50} for n in names}
    assert smoke.compare_statements(small, flat) == []
    per_row = dict(flat, identity_agents={"status": 200, "queries": 9 + 45 * 6, "rows": 50})
    problems = smoke.compare_statements(small, per_row)
    assert len(problems) == 1 and problems[0].startswith("identity_agents:")
    missing = dict(flat, projects={"status": 200, "queries": None, "rows": 3})
    assert any("no statement count" in p for p in smoke.compare_statements(small, missing))


def test_a_known_failure_is_reported_and_never_passes_silently(capsys):
    s = smoke.Smoke(known={"x.known"})
    s.run("x.known", lambda: (_ for _ in ()).throw(smoke.CheckFailed("still broken")))
    assert s.summary() == 0 and s.results[0].status == "KNOWN-FAIL"
    s.run("x.other", lambda: (_ for _ in ()).throw(smoke.CheckFailed("broken")))
    assert s.summary() == 1
    s2 = smoke.Smoke(known={"x.known"})
    s2.run("x.known", lambda: "fine")
    assert "take it off the known list" in s2.results[0].detail


def test_it_is_a_release_step_and_a_gate_group():
    tiers = yaml.safe_load((ROOT / "tests" / "tiers.yaml").read_text())
    assert "scripts/e2e-gate.sh core" in (tiers["P0"].get("release") or [])
    assert "core) exec" in (ROOT / "scripts" / "e2e-gate.sh").read_text()
    assert (ROOT / "scripts" / "core-smoke.sh").stat().st_mode & 0o111
    installed = ROOT / ".github" / "workflows" / "core-smoke.yml"
    ci = (installed if installed.exists() else ROOT / "scripts" / "ci" / "core-smoke.yml").read_text()
    assert "test_schema_applies_clean.py" in ci and "core-smoke.sh --api-only" in ci
