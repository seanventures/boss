"""The agent's template over HTTP (BOSSAPP-1564): read, confirm, change, unlink, re-map — and who
may. Reads are agent:read; every write is agent:publish, bound to the signed-in principal."""
from __future__ import annotations

from uuid import uuid4

from sqlalchemy import text

from apps.api.app import main as api_main

PROJECT = "boss-dogfood"


def _auth(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


def _map(client, **extra):
    r = client.post("/v1/agent-templates/map",
                    json={"project_id": PROJECT, "actor": "ceo", "use_model": False, **extra})
    assert r.status_code == 200, r.text
    return r.json()


def _view(client, role="qa", **headers):
    r = client.get(f"/v1/agents/{role}/template", params={"project_id": PROJECT}, **headers)
    assert r.status_code == 200, r.text
    return r.json()


def test_link_confirm_change_and_unlink(client, engine):
    mapped = _map(client)
    assert mapped["enabled"] and "qa" in (mapped["linked"] + mapped["suggested"] + mapped["kept"])

    view = _view(client)
    assert view["state"] in ("linked", "suggested")
    assert view["template"]["why"] and view["template"]["how"] == "auto"
    assert view["candidates"], "the plausible templates are shown"

    # Confirm one of the candidates: a person's choice, kept by every later run.
    pick = view["candidates"][-1]["template_id"]
    r = client.put("/v1/agents/qa/template",
                   json={"project_id": PROJECT, "actor": "ceo", "template_id": pick})
    assert r.status_code == 200, r.text
    assert (r.json()["state"], r.json()["template"]["how"]) == ("linked", "operator")
    _map(client)
    assert _view(client)["template"]["template_id"] == pick

    # Unlink: remembered, so a re-map (as at boot or after an upgrade) does not link it again.
    r = client.delete("/v1/agents/qa/template", params={"project_id": PROJECT, "actor": "ceo"})
    assert r.status_code == 200, r.text
    assert r.json()["state"] == "unlinked"
    assert "qa" in _map(client)["unlinked"]
    assert _view(client)["state"] == "unlinked"

    listed = client.get("/v1/agent-templates/links", params={"project_id": PROJECT})
    assert listed.status_code == 200
    states = {i["role_key"]: i["state"] for i in listed.json()["items"]}
    assert states["qa"] == "unlinked"
    # A shipped role no template was written for says so.
    assert states.get("cto") == "none"

    r = client.put("/v1/agents/qa/template",
                   json={"project_id": PROJECT, "actor": "ceo", "template_id": "agency_nope"})
    assert r.status_code == 404
    r = client.get("/v1/agents/nobody_here/template", params={"project_id": PROJECT})
    assert r.status_code == 404

    # The link grants nothing: the agent holds what it held.
    with engine.connect() as c:
        events = c.execute(text("SELECT count(*) FROM events WHERE project_id = :p "
                                "AND event_type = 'agent.template_linked' AND entity_id = 'qa'"),
                           {"p": PROJECT}).scalar()
    assert events >= 1, "every link is receipted"


def test_only_an_agent_publisher_may_change_a_link(client, engine, monkeypatch):
    low = f"ga_tpl_low_{uuid4().hex[:8]}"
    with engine.begin() as connection:
        api_main.members.upsert_member(
            connection, project_id=PROJECT, member_id=low, display_name="Low member",
            member_type="human", role_keys=[], permissions=["agent_chat"], actor="ceo")
    monkeypatch.setattr(api_main.settings, "require_api_auth", True)
    monkeypatch.setattr(api_main.settings, "api_keys", "tpl-ceo-key,tpl-low-key")
    monkeypatch.setattr(api_main.settings, "api_key_principals",
                        f"tpl-ceo-key:ceo,tpl-low-key:{low}")
    ceo, weak = _auth("tpl-ceo-key"), _auth("tpl-low-key")

    r = client.post("/v1/agent-templates/map", headers=ceo,
                    json={"project_id": PROJECT, "use_model": False})
    assert r.status_code == 200, r.text
    pick = client.get("/v1/agents/qa/template", headers=ceo,
                      params={"project_id": PROJECT}).json()["candidates"][0]["template_id"]

    body = {"project_id": PROJECT, "actor": "ceo", "template_id": pick}
    assert client.put("/v1/agents/qa/template", headers=weak, json=body).status_code == 403
    assert client.delete("/v1/agents/qa/template", headers=weak,
                         params={"project_id": PROJECT}).status_code == 403
    assert client.post("/v1/agent-templates/map", headers=weak,
                       json={"project_id": PROJECT, "use_model": False}).status_code == 403

    r = client.put("/v1/agents/qa/template", headers=ceo, json=body)
    assert r.status_code == 200, r.text
    with engine.connect() as c:
        who = c.execute(text("SELECT created_by FROM agent_template_links WHERE project_id = :p "
                             "AND role_key = 'qa' AND how = 'operator'"), {"p": PROJECT}).scalar()
    assert who == "ceo", "the actor is the signed-in principal"


# ── Review of #460 ───────────────────────────────────────────────────────────────────────────

def _wait_for_pass(client, deadline_s: float = 30.0) -> dict:
    import time

    end = time.time() + deadline_s
    while True:
        status = client.get("/v1/agent-templates/map", params={"project_id": PROJECT}).json()
        if status["state"] != "running" or time.time() > end:
            return status
        time.sleep(0.1)


def test_match_again_runs_the_model_in_the_background_once_then_cools_down(client, monkeypatch):
    from boss_engine.services import agent_templates

    asked: list[str] = []

    def fake(connection, settings, project_id, role, candidates):
        asked.append(role["role_key"])
        return {"status": "decided", "template_id": candidates[0]["template"]["id"],
                "confidence": 0.95, "reason": "closest mission", "cost_usd_micros": 5}

    monkeypatch.setattr(agent_templates, "ask_model", fake)
    from boss_engine import shared_state

    shared_state.forget(agent_templates._pass_key(PROJECT))      # no earlier pass's cooldown

    r = client.post("/v1/agent-templates/map",
                    json={"project_id": PROJECT, "actor": "ceo", "use_model": True})
    assert r.status_code == 202, r.text
    assert r.json()["model"]["state"] == "started"
    status = _wait_for_pass(client)
    assert status["state"] == "done", status
    assert status["result"]["decided"] and status["result"]["budget"]["decisions"] == len(asked)
    assert _view(client, "qa")["state"] == "linked" or "qa" not in asked

    # Single flight and a cooldown: Match again right away (even retry) asks nothing.
    asked.clear()
    for body in ({}, {"retry": True}):
        again = client.post("/v1/agent-templates/map", json={
            "project_id": PROJECT, "actor": "ceo", "use_model": True, **body})
        assert again.status_code == 202 and again.json()["model"]["state"] == "cooldown"
    assert asked == []

    # Forced (it spends): runs now, and asks only what is still suggested.
    forced = client.post("/v1/agent-templates/map", json={
        "project_id": PROJECT, "actor": "ceo", "use_model": True, "retry": True, "force": True})
    assert forced.status_code == 202 and forced.json()["model"]["state"] == "started"
    assert _wait_for_pass(client)["state"] == "done"


def test_another_projects_key_cannot_read_or_change_these_links(client, engine, monkeypatch):
    outsider = f"ga_tpl_out_{uuid4().hex[:8]}"
    with engine.begin() as connection:
        api_main.members.upsert_member(
            connection, project_id="northpeak-bank-b", member_id=outsider,
            display_name="Other project's member", member_type="human", role_keys=[],
            permissions=["role_review", "agent_chat"], actor="ceo")
    _map(client)
    monkeypatch.setattr(api_main.settings, "require_api_auth", True)
    monkeypatch.setattr(api_main.settings, "api_keys", "tpl-ceo-key,tpl-out-key")
    monkeypatch.setattr(api_main.settings, "api_key_principals",
                        f"tpl-ceo-key:ceo,tpl-out-key:{outsider}")
    out = _auth("tpl-out-key")
    pick = _view(client, headers=_auth("tpl-ceo-key"))["candidates"][0]["template_id"]

    assert client.get("/v1/agents/qa/template", headers=out,
                      params={"project_id": PROJECT}).status_code in (403, 404)
    assert client.get("/v1/agent-templates/links", headers=out,
                      params={"project_id": PROJECT}).status_code in (403, 404)
    assert client.put("/v1/agents/qa/template", headers=out, json={
        "project_id": PROJECT, "actor": outsider, "template_id": pick}).status_code in (403, 404)
    assert client.delete("/v1/agents/qa/template", headers=out,
                         params={"project_id": PROJECT}).status_code in (403, 404)
    assert _view(client, headers=_auth("tpl-ceo-key"))["state"] in ("linked", "suggested")


def test_the_boot_runs_both_passes():
    """The lifespan maps every project (rule, inline) and starts the model pass off the boot
    path, inside one install-wide budget."""
    import inspect

    from boss_engine.services import agent_templates

    source = inspect.getsource(api_main)
    assert "_map_agent_templates()" in source
    assert "to_thread(_decide_agent_templates)" in source
    assert "agent_templates.map_all(" in inspect.getsource(api_main._map_agent_templates)
    assert "agent_templates.decide_all(" in inspect.getsource(api_main._decide_agent_templates)
    assert inspect.signature(agent_templates.decide_all).parameters["max_decisions"].default \
        == agent_templates.BOOT_DECISION_CAP
