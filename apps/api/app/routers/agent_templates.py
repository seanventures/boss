"""Which Agency template each agent is (BOSSAPP-1564): read, confirm, change, unlink, re-map.

THE CONTRACT (engine/boss_engine/services/agent_templates.py has the why):

* ``GET /v1/agents/{role_key}/template?project_id=`` (agent:read) — the agent's link:
  ``{project_id, role_key, enabled, state, template, links, candidates, unlinked, none_reason}``.
  ``state`` is ``linked`` | ``suggested`` (several fit and nobody has decided) | ``none`` (no
  template for this agent) | ``unlinked`` (a person removed it; the mapper leaves it alone).
  ``template`` is the primary link — ``{template_id, name, division_label, emoji, status, how
  (seed|auto|operator), confidence, why, decided_by (rule|model|person|install), receipt_id, …}``
  — or null. ``candidates`` are the plausible templates the mapper weighed, best first.
* ``PUT /v1/agents/{role_key}/template`` ``{project_id, template_id}`` (agent:publish) — a person
  confirms the suggestion or picks another template; lifts an earlier unlink.
* ``DELETE /v1/agents/{role_key}/template?project_id=[&template_id=]`` (agent:publish) — unlink
  (all, or one link); once none is left it is remembered and never re-linked by the mapper.
* ``GET /v1/agent-templates/links?project_id=`` (agent:read) — every agent's state and primary
  template, for the roster and for staffing steps from templates.
* ``POST /v1/agent-templates/map`` ``{project_id, use_model?, retry?, force?}`` (agent:publish) —
  run the mapper now: the rule's pass for agents with no link (in the request), then
  (``use_model``, default true) the model pass IN THE BACKGROUND — 202 with ``model: {state:
  started|running|cooldown}``. One pass per project at a time, a cooldown between passes, one
  bounded decision per suggested agent inside a spend cap. ``retry`` also re-asks agents the
  model already answered for, once RETRY_AFTER_HOURS have passed; ``force`` skips the window
  and the cooldown and needs providerops_manage (it spends).
* ``GET /v1/agent-templates/map?project_id=`` (agent:read) — that background pass's status.

A link is a relation, never a grant: none of these routes changes what an agent may do.

A NEW AGENT FROM A TEMPLATE (BOSSAPP-1565, engine/boss_engine/services/agent_from_template.py):

* ``GET /v1/agent-templates/{template_id}/new-agent?project_id=`` (agent:read) — what "Create
  agent" would make: ``{template, name, role_key, mission, playbook_skill, skills[],
  missing_skills[], mcp_servers[], missing_integrations[], base_role{role_key, name, installed,
  named_on_steps}, already_made[]}``. ``skills``/``mcp_servers`` are the pre-ticked defaults.
* ``POST /v1/agent-templates/{template_id}/agents`` ``{project_id, name?, role_key?, purpose?,
  skills?, mcp_servers?, reports_to?, team?}`` (agent:publish — owners and admins, as installing
  a template and Studio publish; without enforced identity the same role_review member check the
  Install route makes; plus workflow_manage when it grants skills or MCP servers beyond the
  playbook, as POST /v1/agents) — 201 with the new agent,
  ``created: true``, ``granted``, ``studio_profile``, ``receipt_id``. The same template asked
  again under the same key is a retry: 200 with ``created: false`` and nothing written. Any other
  existing key, or a key BOSS ships a role for, is 409; an unknown template 404.
  ``skills``/``mcp_servers`` left out mean the template's defaults; ``[]`` means none.
"""
from __future__ import annotations

from typing import Any, Callable, Optional

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel

from boss_engine.db import begin
from boss_engine.identity import P, Scope, permit


class TemplateLinkBody(BaseModel):
    project_id: str
    actor: Optional[str] = None
    template_id: str


class AgentFromTemplateBody(BaseModel):
    project_id: str
    actor: Optional[str] = None
    name: Optional[str] = None
    role_key: Optional[str] = None
    purpose: Optional[str] = None
    #: Skills to give it besides the playbook. Left out: the template's requested skills this
    #: project can grant. [] : none.
    skills: Optional[list[str]] = None
    #: MCP servers (ids or names, or {server_id, tools}). Left out: the servers matching the
    #: template's requested integrations. [] : none.
    mcp_servers: Optional[list[Any]] = None
    reports_to: Optional[str] = None
    team: Optional[str] = None


class TemplateMapBody(BaseModel):
    project_id: str
    actor: Optional[str] = None
    #: Settle suggestions with the decision model (one bounded decision per agent).
    use_model: bool = True
    #: Ask again about agents the model already answered for (after RETRY_AFTER_HOURS).
    retry: bool = False
    #: Skip the retry window and the cooldown (needs providerops_manage: it spends).
    force: bool = False


def build_agent_templates_router(
    *,
    engine,
    settings,
    require_write_actor: Callable[..., str],
    require_reader: Callable[..., None],
) -> APIRouter:
    from boss_engine.services import agent_from_template, agent_templates
    from boss_engine.services.agents import AgentError, PersonaInvalid

    router = APIRouter(tags=["agents"])

    def _fail(error: Exception):
        if isinstance(error, PersonaInvalid):
            raise HTTPException(status_code=422, detail={"field": error.field,
                                                         "message": str(error)}) from error
        if isinstance(error, (agent_templates.TemplateLinkError, AgentError)):
            raise HTTPException(status_code=error.status, detail=str(error)) from error
        raise error

    @router.get("/v1/agent-templates/{template_id}/new-agent")
    @permit(P.AGENT_READ, scope=Scope.project(query="project_id"))
    def new_agent_from_template(template_id: str, project_id: str) -> dict[str, Any]:
        """What "Create agent" from this template would make, before it makes anything."""
        with begin(engine) as connection:
            require_reader(connection, project_id)
            try:
                return agent_from_template.offer(connection, settings, project_id, template_id)
            except Exception as error:  # noqa: BLE001 — typed mapping in _fail
                _fail(error)

    @router.post("/v1/agent-templates/{template_id}/agents", status_code=201)
    @permit(P.AGENT_PUBLISH, scope=Scope.project(body="project_id"))
    def create_agent_from_template(template_id: str, body: AgentFromTemplateBody,
                                   response: Response) -> dict[str, Any]:
        """A NEW agent from the template, on its own role: playbook, profile, chosen grants."""
        with begin(engine) as connection:
            # Owners and admins only (agent:publish, as POST /v1/agent-studio/templates/{id}/install);
            # without enforced identity, the same role_review member check that route makes.
            actor = require_write_actor(connection, body.project_id, body.actor, "role_review")
            if body.skills != [] or body.mcp_servers != []:
                # Granting is the same permission everywhere it happens (POST /v1/agents).
                require_write_actor(connection, body.project_id, actor, "workflow_manage")
            try:
                made = agent_from_template.create_from_template(
                    connection, settings, body.project_id, template_id, actor=actor,
                    name=body.name, role_key=body.role_key, purpose=body.purpose,
                    skills=body.skills, mcp_servers=body.mcp_servers,
                    reports_to=body.reports_to, team=body.team)
            except Exception as error:  # noqa: BLE001
                _fail(error)
        if not made.get("created"):
            response.status_code = 200
        return made

    @router.get("/v1/agents/{role_key}/template")
    @permit(P.AGENT_READ, scope=Scope.project(query="project_id"))
    def get_agent_template(role_key: str, project_id: str) -> dict[str, Any]:
        """The agent's Agency template, how it was linked and why, and the candidates."""
        with begin(engine) as connection:
            require_reader(connection, project_id)
            try:
                return agent_templates.get_links(connection, settings, project_id, role_key)
            except Exception as error:  # noqa: BLE001 — typed mapping in _fail
                _fail(error)

    @router.put("/v1/agents/{role_key}/template")
    @permit(P.AGENT_PUBLISH, scope=Scope.project(body="project_id"))
    def set_agent_template(role_key: str, body: TemplateLinkBody) -> dict[str, Any]:
        """Confirm the suggested template or choose another. Grants nothing."""
        with begin(engine) as connection:
            actor = require_write_actor(connection, body.project_id, body.actor, "role_review")
            try:
                return agent_templates.set_link(connection, settings, body.project_id, role_key,
                                                body.template_id, actor=actor)
            except Exception as error:  # noqa: BLE001
                _fail(error)

    @router.delete("/v1/agents/{role_key}/template")
    @permit(P.AGENT_PUBLISH, scope=Scope.project(query="project_id"))
    def unlink_agent_template(role_key: str, project_id: str, actor: Optional[str] = None,
                              template_id: Optional[str] = None) -> dict[str, Any]:
        """Unlink the agent's template (or one link); remembered, so no mapper run re-links it."""
        with begin(engine) as connection:
            who = require_write_actor(connection, project_id, actor, "role_review")
            try:
                return agent_templates.unlink(connection, settings, project_id, role_key,
                                              actor=who, template_id=template_id)
            except Exception as error:  # noqa: BLE001
                _fail(error)

    @router.get("/v1/agent-templates/links")
    @permit(P.AGENT_READ, scope=Scope.project(query="project_id"))
    def list_agent_template_links(project_id: str) -> dict[str, Any]:
        """Every agent's template state and primary template."""
        with begin(engine) as connection:
            require_reader(connection, project_id)
            return {"project_id": project_id, "enabled": agent_templates.enabled(settings),
                    "items": agent_templates.list_links(connection, settings, project_id)}

    @router.post("/v1/agent-templates/map")
    @permit(P.AGENT_PUBLISH, scope=Scope.project(body="project_id"))
    def map_agent_templates(body: TemplateMapBody):
        """Run the mapper now: the rule's pass here, the model pass in the background (202).
        Writes links only; no grant, no profile."""
        from fastapi.responses import JSONResponse

        with begin(engine) as connection:
            actor = require_write_actor(connection, body.project_id, body.actor, "role_review")
            if body.force:
                require_write_actor(connection, body.project_id, actor, "providerops_manage")
            mapped = agent_templates.map_agents(connection, settings, body.project_id, actor=actor)
        out: dict[str, Any] = {"project_id": body.project_id, **mapped,
                               "model": {"state": "skipped"}}
        if not (body.use_model and mapped.get("enabled")):
            return out
        out["model"] = agent_templates.start_model_pass(
            engine, settings, body.project_id, actor=actor, retry=body.retry, force=body.force)
        return JSONResponse(out, status_code=202)

    @router.get("/v1/agent-templates/map")
    @permit(P.AGENT_READ, scope=Scope.project(query="project_id"))
    def map_agent_templates_status(project_id: str) -> dict[str, Any]:
        """The background model pass for this project: idle, running, done or failed."""
        with begin(engine) as connection:
            require_reader(connection, project_id)
        return {"project_id": project_id, **agent_templates.model_pass_status(project_id)}

    return router
