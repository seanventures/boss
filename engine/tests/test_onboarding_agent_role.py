"""THE ONBOARDING ROLE, "Compass" (onboarding-agent stream, Phase 1).

A role agent like every other: the same fundamentals (agent_baseline), the same agent-turn path
(agent_steps.agent_brief with the shared PRIMER), installed on boot by the core packs. It differs
only in its grants and its mission: walk a new customer through Solution Pack setup writing ONLY
the configuration overlay (previewed, then applied on the customer's confirmation), run the
pack's acceptance tests and explain them, and route every post-go-live customization — an
overlay diff, or a governed build at the tier the repo's risk rules give it. It never writes
code, never merges, never deploys: the governed pipeline does.
"""
from __future__ import annotations

import glob
import os
import pathlib
import uuid

import pytest
import yaml
from sqlalchemy import create_engine, text

from boss_engine.services import agent_baseline as ab

ROOT = pathlib.Path(__file__).resolve().parents[2]
SPECPACK = ROOT / "packages" / "specpack"
ROLE = yaml.safe_load((SPECPACK / "roles" / "onboarding_guide.yaml").read_text())
SKILLS = {s["id"]: s for s in
          yaml.safe_load((SPECPACK / "skills" / "onboarding.yaml").read_text())["skills"]}
DATABASE_URL = os.environ.get("DATABASE_URL")
needs_db = pytest.mark.skipif(not DATABASE_URL, reason="no database configured")
OWN = ("onboarding.guided_setup", "onboarding.overlay.preview", "onboarding.overlay.apply",
       "onboarding.acceptance.run", "onboarding.customization.route")


def test_the_role_is_compass_on_operations_and_customizes_only_through_the_overlay():
    assert ROLE["role_id"] == "onboarding_guide" and ROLE["team"] == "operations"
    assert ROLE["persona"]["callsign"] == "Compass"
    assert ROLE["display_name"] == "Onboarding Guide"
    assert "configuration overlay" in ROLE["mission"]
    assert "Never fork" in ROLE["mission"] and "never write code" in ROLE["mission"]
    assert "risk tier" in ROLE["mission"]


def test_its_grants_are_the_overlay_hands_and_never_the_builders():
    perms = ROLE["permissions"]
    assert set(OWN) <= set(perms["allowed_skills"])
    assert "repo.read" in perms["allowed_skills"] and "repo.read" in ab.BASELINE_SKILLS
    forbidden = set(perms["forbidden_skills"])
    for never in ("code.write_and_run", "github.create_pr_real", "github.merge_pr_real",
                  "deployment.run.plan", "cloudflare.pages.deploy", "ssh_host.workload.deploy"):
        assert never in forbidden, never
    assert not forbidden & set(perms["allowed_skills"])
    assert perms["mcp_servers"] == []
    musts = " ".join(ROLE["boundaries"]["must_not"])
    assert "write code" in musts and "without a matching preview" in musts
    assert "credential" in musts
    said = " ".join(ROLE["boundaries"]["must"])
    assert "preview every overlay change" in said
    assert "tier 3" in said and "authentication" in said and "payments" in said


def test_every_forbidden_skill_names_a_shipped_skill():
    """A forbidden name that is no skill forbids nothing (the acceptance role's PR #139, F5)."""
    shipped = {s["id"] for path in glob.glob(str(SPECPACK / "skills" / "*.yaml"))
               for s in (yaml.safe_load(pathlib.Path(path).read_text()) or {}).get("skills") or []}
    aliases = yaml.safe_load((SPECPACK / "kits" / "aliases.yaml").read_text())["aliases"]
    assert [f for f in ROLE["permissions"]["forbidden_skills"]
            if f not in shipped and f not in aliases] == []


def test_the_skill_tiers_match_what_each_one_does():
    """Reads and playbooks are tier 0; the two that write (an apply the customer confirmed, a
    governed-task filing) are tier 1 — below the loop's autonomous ceiling, because the human
    gate for an apply is the CUSTOMER's confirmation, enforced structurally by the executor,
    and a governed task's own person-gates live on the build it files, at ITS tier."""
    assert {s: int(SKILLS[s]["risk_tier"]) for s in OWN} == {
        "onboarding.guided_setup": 0, "onboarding.overlay.preview": 0,
        "onboarding.overlay.apply": 1, "onboarding.acceptance.run": 0,
        "onboarding.customization.route": 1}
    apply_policy = SKILLS["onboarding.overlay.apply"]["policy"]
    assert apply_policy["needs_customer_confirmation"] is True
    assert apply_policy["needs_preview"] is True
    assert SKILLS["onboarding.overlay.preview"]["policy"]["writes"] == "nothing"
    assert SKILLS["onboarding.acceptance.run"]["policy"]["writes"] == "nothing"
    # Nobody holds these by default; the grant is role_skills, like every grant.
    for skill_id in OWN:
        assert SKILLS[skill_id]["permissions"]["allowed_callers"] == [], skill_id


def test_the_executors_are_registered_and_the_playbook_says_the_method():
    from boss_engine.services.skill_executors import (SkillExecutorContext,
                                                      registered_executor_ids, resolve_executor)

    assert set(OWN) <= set(registered_executor_ids())
    ctx = SkillExecutorContext(settings=None, connection=None, project_id="p", actor="compass")
    method = resolve_executor("onboarding.guided_setup", context=ctx)({})["text"]
    assert method.startswith("Guide: onboarding.guided_setup. It explains how; it grants "
                             "nothing.")
    for words in ("configuration overlay", "never a fork", "## 1. Guided setup",
                  "## 2. Post-go-live customization", "overlay_diff", "governed_code_task",
                  "tier 3", "Credentials NEVER go in the overlay",
                  "Never invent a confirmation"):
        assert words in method, words


def test_it_installs_on_boot_with_the_core_cast_and_is_a_registered_agent():
    from boss_engine.services.agent_world_types import CANONICAL_ROLE_KEYS
    from boss_engine.services.workflow_capabilities import REGISTERED_ROLES

    for pack in ("core_v1", "core_v2"):
        data = yaml.safe_load((SPECPACK / "packs" / f"{pack}.yaml").read_text())
        assert "onboarding_guide" in data["installs"]["roles"], pack
        assert "onboarding" in data["installs"]["skills"], pack
    community = yaml.safe_load((SPECPACK / "packs" / "community_edition.yaml").read_text())
    assert "onboarding" in community["installs"]["skills"]
    assert "onboarding_guide" in REGISTERED_ROLES
    assert "onboarding_guide" in CANONICAL_ROLE_KEYS


def test_its_passport_invokes_its_skills_and_never_reaches_github_or_a_deploy():
    """Its own preset, `onboarder`: the baseline reads, skill:invoke for its hands,
    work_item:manage for the governed tasks it files — and an EMPTY external ceiling, because
    the one agent that onboards customers has no business on the repository host."""
    from boss_engine.identity import passports
    from boss_engine.identity.permissions_gen import PASSPORT_PRESETS

    assert passports.preset_for_role("Compass") == "onboarder"
    preset = PASSPORT_PRESETS["onboarder"]
    perms = set(preset.permissions)
    assert {"skill:invoke", "work_item:manage", "spend:reserve", "artifact:read",
            "project:read", "workflow:read"} <= perms
    for never in ("code_task:create", "code_task:steer", "github:sync", "deployment:create",
                  "secret:lease", "security_scan:run", "preview:manage"):
        assert never not in perms, never
    writes = [p for p in perms if not p.endswith(":read")
              and p not in ("skill:invoke", "spend:reserve", "work_item:manage")]
    assert writes == [], writes
    assert dict(preset.external_ceiling) == {}


@needs_db
def test_installed_it_holds_its_skills_and_the_baseline_and_works_through_the_one_brief():
    """EXERCISED on the database, rolled back: the role installed from its YAML holds the
    baseline every agent holds plus its own grants, and its work prompt is the one every agent
    gets — the shared PRIMER first, then its mission and its rules."""
    import json

    from boss_engine.db import ensure_schema
    from boss_engine.services import skill_definitions as sd
    from boss_engine.services.agent_steps import agent_brief

    engine = create_engine(DATABASE_URL)
    ensure_schema(engine)
    with engine.connect() as c:
        tx = c.begin()
        try:
            project = "p_compass_" + uuid.uuid4().hex[:8]
            c.execute(text("INSERT INTO orgs (id, name) VALUES ('org_compass_test', 't') "
                           "ON CONFLICT DO NOTHING"))
            c.execute(text("INSERT INTO workspaces (id, org_id, name) VALUES "
                           "('ws_compass_test', 'org_compass_test', 't') ON CONFLICT DO NOTHING"))
            c.execute(text("INSERT INTO projects (id, workspace_id, name, slug) "
                           "VALUES (:p, 'ws_compass_test', 't', :p)"), {"p": project})
            c.execute(text("INSERT INTO roles (id, project_id, role_key, display_name, "
                           "autonomy_level, spec) VALUES (:i, :p, 'onboarding_guide', "
                           "'Onboarding Guide', 1, CAST(:s AS jsonb))"),
                      {"i": "role_" + uuid.uuid4().hex[:12], "p": project,
                       "s": json.dumps(ROLE)})
            sd.sync_role_skills(c, project_id=project, actor="test")
            held = set(c.execute(text(
                "SELECT skill_id FROM role_skills WHERE project_id = :p "
                "AND role_key = 'onboarding_guide'"), {"p": project}).scalars())
            assert set(ab.BASELINE_SKILLS) <= held, sorted(set(ab.BASELINE_SKILLS) - held)
            assert set(OWN) <= held, sorted(set(OWN) - held)
            assert not held & set(ROLE["permissions"]["forbidden_skills"])
            brief = agent_brief(c, project, "onboarding_guide")
            assert brief.startswith(ab.PRIMER)
            assert "YOUR MISSION" in brief and "configuration overlay" in brief
            assert ("You MUST NEVER apply an overlay change without a matching preview and the "
                    "customer's confirmation") in brief
            assert "You MUST preview every overlay change" in brief
        finally:
            tx.rollback()
    engine.dispose()
