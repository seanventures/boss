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
* ``POST /v1/agent-templates/map`` ``{project_id, use_model?, retry?}`` (agent:publish) — run the
  mapper now: the rule's pass for agents with no link, then (``use_model``, default true) one
  bounded decision per suggested agent; ``retry`` asks again about ones already asked.

A link is a relation, never a grant: none of these routes changes what an agent may do.
"""
from __future__ import annotations

from typing import Any, Callable, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from boss_engine.db import begin
from boss_engine.identity import P, Scope, permit


class TemplateLinkBody(BaseModel):
    project_id: str
    actor: Optional[str] = None
    template_id: str


class TemplateMapBody(BaseModel):
    project_id: str
    actor: Optional[str] = None
    #: Settle suggestions with the decision model (one bounded decision per agent).
    use_model: bool = True
    #: Ask again about agents whose suggestion the model was already asked about.
    retry: bool = False


def build_agent_templates_router(
    *,
    engine,
    settings,
    require_write_actor: Callable[..., str],
    require_reader: Callable[..., None],
) -> APIRouter:
    from boss_engine.services import agent_templates

    router = APIRouter(tags=["agents"])

    def _fail(error: Exception):
        if isinstance(error, agent_templates.TemplateLinkError):
            raise HTTPException(status_code=error.status, detail=str(error)) from error
        raise error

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
    def map_agent_templates(body: TemplateMapBody) -> dict[str, Any]:
        """Run the mapper now. Writes links only; no grant, no profile."""
        with begin(engine) as connection:
            actor = require_write_actor(connection, body.project_id, body.actor, "role_review")
            mapped = agent_templates.map_agents(connection, settings, body.project_id, actor=actor)
        decided: dict[str, Any] = {"decided": [], "undecided": [], "no_model": False}
        if body.use_model and mapped.get("enabled"):
            # One transaction per agent: a model call never holds the project's other links.
            with begin(engine) as connection:
                keys = agent_templates.suggested_roles(connection, body.project_id,
                                                       retry=body.retry)
            for key in keys:
                with begin(engine) as connection:
                    got = agent_templates.decide_suggested(
                        connection, settings, body.project_id, actor=actor, role_keys=[key],
                        retry=body.retry)
                decided["decided"] += got["decided"]
                decided["undecided"] += got["undecided"]
                if got["no_model"]:
                    decided["no_model"] = True
                    break
        return {"project_id": body.project_id, **mapped, "model": decided}

    return router
