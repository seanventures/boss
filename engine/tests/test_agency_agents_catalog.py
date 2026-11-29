"""Core Product Catalog tests for rebuilt Agency Agents (BOSSAPP-1543).

Verifies that all 283 MIT-licensed Agency Agents across 18 divisions and all 16 Agency strategy
playbooks are rebuilt as canonical, governed BOSS core product resources:
- Agent templates under packages/specpack/agents/agency/<division>/<id>.yaml
- Progressive-disclosure playbooks under packages/specpack/skills/agency/<slug>/SKILL.md
- 100% compatible with boss.agent/v1 (studio_to_doc -> load_spec -> compile_spec)
- Backwards-compatible default AgentStudioService.list_templates() (34 core starter templates)
- Full library listing & division filtering via list_templates(include_library=True)
- Zero collisions with the 34 core templates, zero hardcoded model names, zero foreign harness paths
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from boss_engine.agents import migration as M
from boss_engine.agents import spec as S
from boss_engine.services import agent_instructions
from boss_engine.services.agent_studio import AgentStudioService

ROOT = Path(__file__).resolve().parents[2]
SPECPACK = ROOT / "packages" / "specpack"
AGENCY_AGENTS = SPECPACK / "agents" / "agency"
AGENCY_SKILLS = SPECPACK / "skills" / "agency"

FORBIDDEN_HARNESS_RE = re.compile(
    r"(\.claude/|\.codex/|ai/memory-bank/|~/.claude|~/.codex|~/.cursor)",
    re.IGNORECASE,
)
HARDCODED_MODEL_RE = re.compile(
    r"\b(claude-[0-9a-z.\-]+|gpt-4[0-9a-z.\-]*|gpt-3\.5[0-9a-z.\-]*|gemini-[0-9a-z.\-]+|o[134]-mini)\b",
    re.IGNORECASE,
)


class _Settings:
    def __init__(self, root: Path) -> None:
        self.specpack_root = root


def test_default_list_templates_preserves_34_starter_agents_and_library_includes_all_283_agency_agents():
    svc = AgentStudioService(_Settings(SPECPACK))

    core = svc.list_templates()
    assert len(core) == 34

    full = svc.list_templates(include_library=True)
    agency = svc.list_templates(source="agency")
    assert len(agency) == 283
    assert len(full) == 34 + 283

    core_ids = {t["id"] for t in core}
    agency_ids = {t["id"] for t in agency}
    assert core_ids.isdisjoint(agency_ids)
    assert len(agency_ids) == 283

    divisions = svc.list_agency_divisions()
    assert len(divisions) == 18
    assert sum(d["count"] for d in divisions) == 283

    eng = svc.list_templates(division="engineering")
    assert len(eng) == 66
    assert all(t["division"] == "engineering" and t["source"] == "agency-agents" for t in eng)


def test_every_agency_agent_converts_and_compiles_as_boss_agent_v1():
    converted = M.convert_shipped_agency()
    assert converted["failed"] == []
    assert len(converted["profiles"]) == 283

    valid_roles = {p.stem for p in (SPECPACK / "roles").glob("*.yaml")}
    for key, doc in converted["profiles"].items():
        assert doc["metadata"]["extends"] in valid_roles, f"{key} extends unknown role"
        assert "deterministic_brief" not in str(doc), key
        compiled = S.compile_spec(S.load_spec(doc))
        assert compiled.content_hash
        assert set(compiled.governance) == {"authz", "approval", "budget", "taint", "ledger"}


def test_every_agency_skill_and_strategy_playbook_is_valid_boss_skill_md():
    svc = AgentStudioService(_Settings(SPECPACK))
    all_skills = svc.list_agency_skills()
    agent_skills = svc.list_agency_skills(kind="agent")
    strategy_skills = svc.list_agency_skills(kind="strategy")

    assert len(agent_skills) == 283
    assert len(strategy_skills) == 16
    assert len(all_skills) == 299

    agency_templates = svc.list_templates(source="agency")
    skill_slugs = {s["slug"] for s in all_skills}
    for tmpl in agency_templates:
        slug = tmpl["playbook_skill"]
        assert slug in skill_slugs, f"{tmpl['id']} references missing playbook_skill {slug!r}"

    for entry in all_skills:
        skill_file = SPECPACK / entry["path"]
        raw = skill_file.read_text(encoding="utf-8")
        assert agent_instructions.looks_like_skill(raw), f"{entry['path']} invalid SKILL.md frontmatter"
        parsed = agent_instructions.parse_skill_md("SKILL.md", raw)
        assert parsed["skill_key"] and parsed["knowledge"]
        assert len(raw.strip()) >= 250, f"{entry['path']} too short"
        assert not FORBIDDEN_HARNESS_RE.search(raw), f"{entry['path']} leaks foreign harness path"
        assert not HARDCODED_MODEL_RE.search(raw), f"{entry['path']} hardcodes model name"


def test_agency_notice_and_divisions_metadata_are_present():
    notice = (AGENCY_AGENTS / "NOTICE.md").read_text(encoding="utf-8")
    assert "msitarzewski/agency-agents" in notice
    assert "MIT" in notice

    div_meta = json.loads((AGENCY_AGENTS / "divisions.json").read_text(encoding="utf-8"))
    assert div_meta["license"] == "MIT"
    assert len(div_meta["divisions"]) == 18
