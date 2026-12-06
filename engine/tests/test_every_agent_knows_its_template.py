"""Every agent knows its template (BOSSAPP-1564): the links, the mapper, and an operator's unlink.

The 283 Agency templates each name a role_key, but nothing recorded which template an agent is.
These tests pin the mapper over the FULL shipped catalogue and every shipped role:

* every shipped role a template was written for is linked or suggested, with a reason, and
  every link names a template of that very role; the 21 with none get nothing;
* one link per agent, and a second run changes nothing (same rows, same receipts);
* without a model only the unambiguous are linked, the rest stay `suggested`; a model decides
  each suggested agent ONCE, and the first "no model" stops the pass;
* nothing is granted: no skill, MCP server, role or Studio profile changes;
* an operator's unlink survives every later run (seed_exclusions 'template_link') until a person
  chooses a template again.
"""
from __future__ import annotations

import os
import types
import uuid
from pathlib import Path

import pytest
import yaml
from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError

from boss_engine.services import agent_templates as at
from boss_engine.services import seed_exclusions

ROOT = Path(__file__).resolve().parents[2]
SPECPACK = ROOT / "packages" / "specpack"
SETTINGS = types.SimpleNamespace(specpack_root=SPECPACK, agent_template_links_enabled=True)


def _shipped_roles() -> dict[str, dict]:
    out = {}
    for path in sorted((SPECPACK / "roles").glob("*.yaml")):
        spec = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        out[path.stem] = spec
    return out


SHIPPED = _shipped_roles()
WITH_TEMPLATES = {k for k in SHIPPED if at.for_role(SETTINGS, k)}


def _role(key: str, spec: dict) -> dict:
    return {"role_key": key, "display_name": spec.get("display_name") or key, "spec": spec,
            "reports_to": None, "born_from": {}}


# ── Pure: the rule over the whole catalogue ──────────────────────────────────────────────────

def test_the_catalogue_is_whole_and_every_template_names_a_shipped_role():
    templates = at.catalogue(SETTINGS)
    assert len(templates) == 283
    assert len({t["id"] for t in templates}) == len(templates), "duplicate template ids"
    assert {t["role_key"] for t in templates} <= set(SHIPPED), "a template names no shipped role"
    assert len(WITH_TEMPLATES) == 36 and len(set(SHIPPED) - WITH_TEMPLATES) == 21


@pytest.mark.parametrize("key", sorted(SHIPPED))
def test_the_rule_plans_every_shipped_role_from_its_own_templates(key):
    plan = at.plan_role(SETTINGS, _role(key, SHIPPED[key]))
    assert plan == at.plan_role(SETTINGS, _role(key, SHIPPED[key])), "the rule is deterministic"
    assert plan["why"]
    if key not in WITH_TEMPLATES:
        assert plan["status"] == "none"
        return
    assert plan["status"] in ("linked", "suggested")
    own = {t["id"] for t in at.for_role(SETTINGS, key)}
    assert plan["template_id"] in own
    assert {c["template"]["id"] for c in plan["candidates"]} <= own
    assert 0.0 <= plan["confidence"] <= 1.0
    if plan["status"] == "suggested":
        assert len(plan["candidates"]) >= 2, "only a real choice is left for the model"
    if len(own) == 1:
        assert plan["status"] == "linked" and plan["confidence"] == at.SOLE_CONFIDENCE


def test_a_person_made_agent_is_only_ever_suggested_across_roles():
    plan = at.plan_role(SETTINGS, {
        "role_key": "release_auditor", "display_name": "Release auditor", "reports_to": None,
        "born_from": {}, "spec": {"source": "operator",
                                  "mission": "Check every release has a changelog and rollback plan"}})
    assert plan["status"] == "suggested" and plan["scope"] == "similar"
    assert 1 <= len(plan["candidates"]) <= at.CROSS_ROLE_SUGGESTIONS


def test_an_agent_born_from_a_shipped_role_gets_that_roles_templates():
    plan = at.plan_role(SETTINGS, {
        "role_key": "my_qa", "display_name": "My QA", "reports_to": None,
        "born_from": {"kind": "template", "template_key": "qa"},
        "spec": {"source": "operator", "mission": "Block unsafe work"}})
    assert plan["scope"] == "born_from"
    assert plan["template_id"] in {t["id"] for t in at.for_role(SETTINGS, "qa")}


# ── Against Postgres ─────────────────────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def pg_engine():
    url = os.environ.get("BOSS_TEST_DATABASE_URL") or os.environ.get("DATABASE_URL") or ""
    if not url:
        pytest.skip("DATABASE_URL must be set to a reachable postgres for these tests")
    if url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url.split("://", 1)[1]
    engine = create_engine(url, future=True)
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
    except SQLAlchemyError as exc:
        pytest.skip(f"postgres is not reachable: {exc.__class__.__name__}")
    from boss_engine.db import ensure_schema

    ensure_schema(engine)
    return engine


@pytest.fixture()
def project(pg_engine):
    """A project holding every shipped role, rolled back afterwards."""
    with pg_engine.connect() as conn:
        transaction = conn.begin()
        suffix = uuid.uuid4().hex[:8]
        org, ws, pid = f"org_tpl_{suffix}", f"ws_tpl_{suffix}", f"p_tpl_{suffix}"
        try:
            conn.execute(text("INSERT INTO orgs (id, name) VALUES (:i, 'T')"), {"i": org})
            conn.execute(text("INSERT INTO workspaces (id, org_id, name) VALUES (:i, :o, 'T')"),
                         {"i": ws, "o": org})
            conn.execute(text("INSERT INTO projects (id, workspace_id, name, slug) "
                              "VALUES (:i, :w, 'T', :i)"), {"i": pid, "w": ws})
            import json

            for key, spec in SHIPPED.items():
                conn.execute(text(
                    "INSERT INTO roles (id, project_id, role_key, display_name, spec) "
                    "VALUES (:id, :p, :k, :n, CAST(:s AS JSONB))"),
                    {"id": f"role_{uuid.uuid4().hex[:16]}", "p": pid, "k": key,
                     "n": spec.get("display_name") or key, "s": json.dumps(spec, default=str)})
            yield conn, pid
        finally:
            transaction.rollback()


def _links(c, pid) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for row in c.execute(text("SELECT * FROM agent_template_links WHERE project_id = :p "
                              "ORDER BY role_key, template_id"), {"p": pid}).mappings():
        out.setdefault(row["role_key"], []).append(dict(row))
    return out


def _holdings(c, pid) -> tuple:
    def count(sql):
        return c.execute(text(sql), {"p": pid}).scalar()

    return (count("SELECT count(*) FROM role_skills WHERE project_id = :p"),
            count("SELECT count(*) FROM role_mcp_servers WHERE project_id = :p"),
            count("SELECT count(*) FROM roles WHERE project_id = :p"),
            count("SELECT count(*) FROM agent_definitions WHERE project_id = :p"),
            count("SELECT count(*) FROM agent_versions WHERE project_id = :p"))


def test_the_mapper_links_the_full_catalogue_once_and_grants_nothing(project):
    c, pid = project
    before = _holdings(c, pid)
    first = at.map_agents(c, SETTINGS, pid)
    links = _links(c, pid)

    assert set(links) == WITH_TEMPLATES, "every role with a template, and only those, is mapped"
    assert set(first["none"]) == set(SHIPPED) - WITH_TEMPLATES
    for key, rows in links.items():
        assert len(rows) == 1, f"{key} has duplicate links"
        row = rows[0]
        assert row["how"] == "auto" and row["decided_by"] == "rule" and row["why"]
        assert row["receipt_id"], "every link is receipted"
        assert at.get_template(SETTINGS, row["template_id"])["role_key"] == key
    assert _holdings(c, pid) == before, "the mapper grants nothing and writes no profile"

    again = at.map_agents(c, SETTINGS, pid)
    assert _links(c, pid) == links, "a second run changes nothing"
    assert set(again["kept"]) == WITH_TEMPLATES and not again["linked"] and not again["suggested"]


def test_without_a_model_only_the_unambiguous_are_linked_and_each_agent_is_asked_once(project):
    c, pid = project
    at.map_agents(c, SETTINGS, pid)
    suggested = set(at.suggested_roles(c, pid))
    assert suggested, "the catalogue has roles with several plausible templates"
    linked = {k for k, rows in _links(c, pid).items() if rows[0]["status"] == "linked"}
    assert linked and not (linked & suggested)

    calls: list[str] = []

    def no_model(connection, settings, project_id, role, candidates):
        calls.append(role["role_key"])
        return {"status": "no_model", "reason": "no model connected"}

    out = at.decide_suggested(c, SETTINGS, pid, decide=no_model)
    assert out["no_model"] and len(calls) == 1, "the first 'no model' ends the pass"
    assert set(at.suggested_roles(c, pid)) == suggested, "nothing written without a model"

    def model(connection, settings, project_id, role, candidates):
        calls.append(role["role_key"])
        assert 2 <= len(candidates) <= at.MODEL_CHOICES
        return {"status": "decided", "template_id": candidates[-1]["template"]["id"],
                "confidence": 0.7, "reason": "its mission is the closest"}

    calls.clear()
    out = at.decide_suggested(c, SETTINGS, pid, decide=model)
    assert sorted(calls) == sorted(suggested), "one bounded decision per suggested agent"
    assert set(out["decided"]) == suggested
    for key in suggested:
        row, = _links(c, pid)[key]
        assert (row["status"], row["decided_by"]) == ("linked", "model")
        assert row["confidence"] == pytest.approx(0.7)
        assert row["model_asked_at"] is not None
    calls.clear()
    at.decide_suggested(c, SETTINGS, pid, decide=model)
    at.map_agents(c, SETTINGS, pid)
    assert calls == [], "an agent already decided is never asked again"


def test_an_unlinked_agent_stays_unlinked_until_a_person_picks_a_template(project):
    c, pid = project
    at.map_agents(c, SETTINGS, pid)
    view = at.unlink(c, SETTINGS, pid, "qa", actor="ceo")
    assert view["state"] == "unlinked" and view["template"] is None
    assert seed_exclusions.is_excluded(c, pid, "template_link", "qa")

    # Every later run — the boot, the seed, an upgrade, a re-map — leaves it alone.
    again = at.map_agents(c, SETTINGS, pid)
    assert "qa" in again["unlinked"] and "qa" not in _links(c, pid)
    assert at.get_links(c, SETTINGS, pid, "qa")["state"] == "unlinked"

    choice = at.for_role(SETTINGS, "qa")[0]["id"]
    view = at.set_link(c, SETTINGS, pid, "qa", choice, actor="ceo")
    assert view["state"] == "linked"
    assert (view["template"]["template_id"], view["template"]["how"]) == (choice, "operator")
    assert not seed_exclusions.is_excluded(c, pid, "template_link", "qa")
    at.map_agents(c, SETTINGS, pid)
    assert [r["template_id"] for r in _links(c, pid)["qa"]] == [choice], "a person's choice holds"


def test_a_person_can_change_a_link_to_any_template_and_an_install_is_a_link(project):
    c, pid = project
    at.map_agents(c, SETTINGS, pid)
    other = at.for_role(SETTINGS, "sre")[0]["id"]
    view = at.set_link(c, SETTINGS, pid, "qa", other, actor="ceo")
    assert view["template"]["template_id"] == other and len(view["links"]) == 1

    with pytest.raises(at.TemplateLinkError) as missing:
        at.set_link(c, SETTINGS, pid, "qa", "agency_no_such_template", actor="ceo")
    assert missing.value.status == 404
    with pytest.raises(at.TemplateLinkError) as nobody:
        at.get_links(c, SETTINGS, pid, "nobody_here")
    assert nobody.value.status == 404

    installed = at.for_role(SETTINGS, "pm")[0]["id"]
    assert at.record_install(c, SETTINGS, pid, "pm", installed, actor="ceo")
    view = at.get_links(c, SETTINGS, pid, "pm")
    assert (view["template"]["template_id"], view["template"]["how"]) == (installed, "seed")
    assert all(link["how"] != "auto" for link in view["links"]), "the install replaces the guess"


def test_a_switched_off_install_writes_no_link(project):
    c, pid = project
    off = types.SimpleNamespace(specpack_root=SPECPACK, agent_template_links_enabled=False)
    assert at.map_agents(c, off, pid)["enabled"] is False
    assert _links(c, pid) == {}
