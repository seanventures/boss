"""A NEW agent from an Agency template, on its own role (BOSSAPP-1565).

Pinned here, over HTTP on a seeded project:

* creation lands on a NEW role key that holds the template's playbook, the chosen skills and MCP
  servers, a published Studio profile and an operator template link;
* every grant goes through the one grant path and is receipted, and one `agent.born_from_template`
  receipt names the template, its upstream commit and what was granted;
* no other role changes: not its skills, MCP servers, spec or Studio profiles — enforced across
  every template of one whole division, including the template's own shared base role;
* only a principal who may create agents AND grant may do it (403 otherwise); under identity it is
  agent:publish, as installing a template: an Admin may, an Operator is refused;
* a retry returns the agent already made (200, nothing written); another existing key or a key
  BOSS ships a role for is refused (409), an unknown template 404, and POST /v1/agents refuses
  the birth kind (it would skip the playbook, profile and link).
"""
from __future__ import annotations

from pathlib import Path
from uuid import uuid4

import yaml
from fastapi.testclient import TestClient
from sqlalchemy import text

from apps.api.app import main as api_main
from apps.api.tests.identity_fixtures import IdentityWorld

PROJECT = "boss-dogfood"
TEMPLATE = "agency_testing_api_tester"
BASE_ROLE = "integration_validator"
DIVISION = Path(__file__).resolve().parents[3] / "packages/specpack/agents/agency/testing"


def _auth(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


def _snapshot(engine, *, but: set[str] = frozenset()) -> dict:
    """Everything every agent holds or is, except the roles in `but`."""
    with engine.connect() as c:
        def rows(sql):
            return sorted(tuple(str(v) for v in r) for r in c.execute(text(sql), {"p": PROJECT})
                          if r[0] not in but)

        return {
            "skills": rows("SELECT role_key, skill_id, source FROM role_skills WHERE project_id = :p"),
            "mcp": rows("SELECT role_key, mcp_server_id, tools::text FROM role_mcp_servers "
                        "WHERE project_id = :p"),
            "roles": rows("SELECT role_key, display_name, spec::text, autonomy_level, "
                          "reports_to FROM roles WHERE project_id = :p"),
            "profiles": rows("SELECT role_key, id, status, model_policy::text, prompts::text "
                             "FROM agent_versions WHERE project_id = :p"),
            "links": rows("SELECT role_key, template_id, how, status FROM agent_template_links "
                          "WHERE project_id = :p"),
        }


def _server(engine, name: str) -> str:
    from boss_engine.services.mcp_registry import register_mcp_server

    with engine.begin() as c:
        return register_mcp_server(c, PROJECT, name, f"https://{name}.example.test/mcp",
                                   actor="ceo")["id"]


def test_create_agent_from_a_template_on_its_own_role(client, engine):
    github = _server(engine, f"github-{uuid4().hex[:6]}")
    offer = client.get(f"/v1/agent-templates/{TEMPLATE}/new-agent",
                       params={"project_id": PROJECT})
    assert offer.status_code == 200, offer.text
    offered = offer.json()
    assert offered["role_key"] == "api_tester" and offered["name"] == "API Tester"
    assert offered["base_role"]["role_key"] == BASE_ROLE
    assert offered["playbook_skill"] == "agency-testing-api-tester"
    assert github in {s["mcp_server_id"] for s in offered["mcp_servers"]}, \
        "a server matching a requested integration is pre-ticked"
    assert offered["template"]["upstream_commit"]

    before = _snapshot(engine, but={"api_tester"})
    r = client.post(f"/v1/agent-templates/{TEMPLATE}/agents",
                    json={"project_id": PROJECT, "actor": "ceo"})
    assert r.status_code == 201, r.text
    made = r.json()
    assert made["created"] is True and made["role_key"] == "api_tester"
    assert made["template"]["template_id"] == TEMPLATE
    assert made["template"]["base_role"] == BASE_ROLE

    # Its own role holds the playbook, the template's grantable skills and the matching server.
    with engine.connect() as c:
        held = set(c.execute(text("SELECT skill_id FROM role_skills WHERE project_id = :p "
                                  "AND role_key = 'api_tester'"), {"p": PROJECT}).scalars())
        servers = set(c.execute(text("SELECT mcp_server_id FROM role_mcp_servers "
                                     "WHERE project_id = :p AND role_key = 'api_tester'"),
                                {"p": PROJECT}).scalars())
        playbook = made["granted"]["playbook"]
        assert playbook and playbook in held
        assert {s["skill_id"] for s in offered["skills"]} <= held
        assert github in servers
        kind = c.execute(text("SELECT behaviour_kind FROM skill_definitions WHERE project_id = :p "
                              "AND skill_key = :k LIMIT 1"),
                         {"p": PROJECT, "k": playbook}).scalar()
        assert kind == "guide", "the playbook reaches its steps as a guide skill"

        # A published Studio profile on the NEW role, from the template.
        profile = c.execute(text(
            "SELECT v.status, v.prompts, v.provenance FROM agent_versions v "
            "WHERE v.project_id = :p AND v.role_key = 'api_tester'"), {"p": PROJECT}).mappings().one()
        assert profile["status"] == "published"
        assert "API Tester" in profile["prompts"]["system"]
        assert profile["provenance"]["template_id"] == TEMPLATE
        assert profile["provenance"]["source"] == "agency_template"

        # Its template link is a person's choice.
        link = c.execute(text("SELECT template_id, how, status FROM agent_template_links "
                              "WHERE project_id = :p AND role_key = 'api_tester'"),
                         {"p": PROJECT}).mappings().all()
        assert [dict(x) for x in link] == [{"template_id": TEMPLATE, "how": "operator",
                                            "status": "linked"}]

        # Every grant receipted, through the one grant path, plus the birth receipt.
        events = c.execute(text("SELECT event_type, data FROM events WHERE project_id = :p "
                                "AND (entity_id = 'api_tester' OR data->>'role_key' = "
                                "'api_tester')"), {"p": PROJECT}).mappings().all()
        kinds = [e["event_type"] for e in events]
        granted_skills = {e["data"]["skill_id"] for e in events
                          if e["event_type"] == "skill.assigned_to_agent"}
        assert held <= granted_skills, "every skill it holds was granted with a receipt"
        assert "mcp.assigned_to_agent" in kinds
        born, = [e["data"] for e in events if e["event_type"] == "agent.born_from_template"]
        assert born["template_id"] == TEMPLATE and born["upstream_commit"]
        assert set(born["skills_granted"]) == held and github in born["mcp_servers_granted"]
        assert made["receipt_id"]

    # The agent page knows it: born from the template, the profile sits on it.
    page = client.get("/v1/agents/api_tester", params={"project_id": PROJECT}).json()
    assert page["born_from"]["kind"] == "agency_template"
    assert [p["agent_key"] for p in page["studio_profiles"]] == ["api_tester"]

    # NOTHING ELSE CHANGED — the shared base role least of all.
    assert _snapshot(engine, but={"api_tester"}) == before


def test_a_retry_returns_the_agent_and_another_key_is_never_edited(client, engine):
    body = {"project_id": PROJECT, "actor": "ceo", "name": "Contract Checker", "skills": [],
            "mcp_servers": []}
    first = client.post(f"/v1/agent-templates/{TEMPLATE}/agents", json=body)
    assert first.status_code == 201, first.text
    with engine.connect() as c:
        events = c.execute(text("SELECT count(*) FROM events WHERE project_id = :p"),
                           {"p": PROJECT}).scalar()
    snap = _snapshot(engine)

    again = client.post(f"/v1/agent-templates/{TEMPLATE}/agents", json=body)
    assert again.status_code == 200, again.text
    assert again.json()["created"] is False and again.json()["role_key"] == "contract_checker"
    assert _snapshot(engine) == snap, "a retry writes nothing"
    with engine.connect() as c:
        assert c.execute(text("SELECT count(*) FROM events WHERE project_id = :p"),
                         {"p": PROJECT}).scalar() == events

    # Same key, another template: refused, never edited.
    other = client.post("/v1/agent-templates/agency_testing_reality_checker/agents", json=body)
    assert other.status_code == 409, other.text
    # A key BOSS ships a role for, even by name: refused — a template never lands on it.
    shipped = client.post(f"/v1/agent-templates/{TEMPLATE}/agents",
                          json={**body, "name": "QA"})
    assert shipped.status_code == 409, shipped.text
    assert _snapshot(engine) == snap
    # Unknown template, and the birth kind through the plain create route.
    assert client.post("/v1/agent-templates/agency_nope/agents",
                       json=body).status_code == 404
    plain = client.post("/v1/agents", json={
        "project_id": PROJECT, "actor": "ceo", "name": "Sneaky",
        "born_from": {"kind": "agency_template", "template_id": TEMPLATE}})
    assert plain.status_code == 422, plain.text


def test_no_template_in_a_whole_division_changes_another_role(client, engine):
    """The enforcing test: every Testing template, each made into its own agent with its default
    grants, leaves every other role exactly as it was."""
    ids = sorted(yaml.safe_load(p.read_text())["id"] for p in DIVISION.glob("*.yaml"))
    assert len(ids) >= 5
    made: set[str] = set()
    before = _snapshot(engine)
    for template_id in ids:
        r = client.post(f"/v1/agent-templates/{template_id}/agents",
                        json={"project_id": PROJECT, "actor": "ceo",
                              "name": f"T2 {template_id.removeprefix('agency_testing_')}"})
        assert r.status_code == 201, (template_id, r.text)
        out = r.json()
        assert out["role_key"] not in made
        made.add(out["role_key"])
        assert out["granted"]["playbook"], f"{template_id}: its playbook is held"
    assert _snapshot(engine, but=made) == {k: [r for r in v if r[0] not in made]
                                           for k, v in before.items()}


def test_only_a_creator_who_may_grant_may_create_from_a_template(client, engine, monkeypatch):
    low = f"ga_t2_low_{uuid4().hex[:8]}"
    with engine.begin() as connection:
        api_main.members.upsert_member(
            connection, project_id=PROJECT, member_id=low, display_name="Low member",
            member_type="human", role_keys=[], permissions=["agent_chat"], actor="ceo")
    monkeypatch.setattr(api_main.settings, "require_api_auth", True)
    monkeypatch.setattr(api_main.settings, "api_keys", "t2-ceo-key,t2-low-key")
    monkeypatch.setattr(api_main.settings, "api_key_principals",
                        f"t2-ceo-key:ceo,t2-low-key:{low}")
    ceo, weak = _auth("t2-ceo-key"), _auth("t2-low-key")
    body = {"project_id": PROJECT, "name": "Authz Tester"}

    snap = _snapshot(engine)
    assert client.post(f"/v1/agent-templates/{TEMPLATE}/agents", headers=weak,
                       json=body).status_code == 403
    assert client.post(f"/v1/agent-templates/{TEMPLATE}/agents", headers=weak,
                       json={**body, "skills": [], "mcp_servers": []}).status_code == 403
    assert _snapshot(engine) == snap

    r = client.post(f"/v1/agent-templates/{TEMPLATE}/agents", headers=ceo,
                    json={**body, "actor": "someone_else"})
    assert r.status_code == 201, r.text
    with engine.connect() as c:
        who = c.execute(text("SELECT actor FROM events WHERE project_id = :p "
                             "AND event_type = 'agent.born_from_template' "
                             "AND entity_id = 'authz_tester'"), {"p": PROJECT}).scalar()
    assert who == "ceo", "the actor is the signed-in principal"


def test_under_identity_an_admin_creates_from_a_template_and_an_operator_is_refused(engine):
    """agent:publish, as installing a template and Studio publish: owners and admins only."""
    world = IdentityWorld.create(engine)
    world.claimed()
    admin, operator = world.person("t2-admin"), world.person("t2-operator")
    world.bind(admin, "admin", project=world.project_a)
    world.bind(operator, "operator", project=world.project_a)
    client = TestClient(api_main.app, raise_server_exceptions=False)
    headers = {"sec-fetch-site": "same-origin"}
    body = {"project_id": world.project_a, "name": "Gate Tester", "skills": [], "mcp_servers": []}

    with world.acting_as(world.ctx(operator)):
        refused = client.post(f"/v1/agent-templates/{TEMPLATE}/agents", json=body, headers=headers)
    assert refused.status_code == 403, refused.text
    with engine.connect() as c:
        assert not c.execute(text("SELECT 1 FROM roles WHERE project_id = :p AND role_key = 'gate_tester'"),
                             {"p": world.project_a}).first(), "a refusal writes nothing"

    with world.acting_as(world.ctx(admin)):
        made = client.post(f"/v1/agent-templates/{TEMPLATE}/agents", json=body, headers=headers)
    assert made.status_code == 201, made.text
    assert made.json()["created"] is True and made.json()["role_key"] == "gate_tester"
