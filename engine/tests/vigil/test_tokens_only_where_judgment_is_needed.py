"""THE RUNS ARE WEEKLY OR DAILY: TOKENS ONLY WHERE JUDGMENT IS NEEDED (operator, hard rule).

A model is called by exactly three things: the validator (only for findings the deterministic
checks left undecided), root cause (automatic and Investigate) and the weekly evidence review
(on by default for weekly runs; ``analyze_previews`` adds it to previews, default off).
Detection, collection, fan-in, impact matching, ticket validation, render (beyond the weekly
review), publish and learn are statistics and spend nothing.

This file holds the static half: the evidence modules never even import the agent machinery.
The run-time half (a counting engine over the small demo fleet, per step, and a dry run that
makes no call at all) is in test_pipeline_db_e2e.py.
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

VIGIL = Path(__file__).resolve().parents[2] / "boss_engine" / "vigil"
#: Modules that read tickets, metrics and incidents: evidence, never judgment.
STATISTICS_ONLY = ("ticket_validation.py", "incident_evidence.py", "incident_metrics.py",
                   "weekly_incidents.py", "weekly_trends.py", "customer_evidence.py",
                   "report_links.py", "channels.py", "impact.py", "render/weekly.py",
                   "render/evidence.py", "render/convert.py", "render/breaches.py")
FORBIDDEN = {"agents", "jobs"}


def _imports(path: Path) -> set[str]:
    """Every vigil module a file imports, at any depth (function-level imports included)."""
    tree = ast.parse(path.read_text())
    depth = len(path.relative_to(VIGIL).parts) - 1        # render/x.py is one package deeper
    out: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if node.level and node.level - 1 == depth:     # from . / from .x / from ..x in render
                base = mod.split(".")[0] if mod else ""
                out |= {base} if base else {a.name.split(".")[0] for a in node.names}
            elif not node.level and mod.startswith("boss_engine.vigil"):
                parts = mod.split(".")
                out |= {parts[2]} if len(parts) > 2 else {a.name for a in node.names}
        elif isinstance(node, ast.Import):
            for a in node.names:
                if a.name.startswith("boss_engine.vigil."):
                    out.add(a.name.split(".")[2])
    return out


@pytest.mark.parametrize("name", STATISTICS_ONLY)
def test_the_evidence_modules_never_import_the_agent_machinery(name):
    path = VIGIL / name
    assert path.exists(), name
    bad = _imports(path) & FORBIDDEN
    assert not bad, f"{name} imports vigil.{', vigil.'.join(sorted(bad))}: it must spend no tokens"


def test_the_import_check_sees_what_it_should():
    # A guard that sees nothing guards nothing: weekly_analysis does use the agent machinery.
    assert {"jobs", "agents"} <= _imports(VIGIL / "weekly_analysis.py")


def test_a_preview_skips_the_weekly_review_unless_opted_in():
    from boss_engine.vigil.settings import RootCauseSettings

    rc = RootCauseSettings()
    assert rc.weekly_analysis is True and rc.analyze_previews is False
