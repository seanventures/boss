"""A NEW agent from an Agency template, on its own role, with the skills and MCP servers chosen.

WHY THIS EXISTS (BOSSAPP-1565)
------------------------------
"From template" used to install the template's Studio profile and playbook onto the role key the
template names (agent_studio.seed_template). 283 templates share 36 role keys, so installing
"Code Reviewer" changed `adversarial_reviewer`, which reviews every build, and two templates on one
key could not both be agents. A template's `requested_skills` and `requested_integrations` were
stored on the profile and never granted.

WHAT A BIRTH DOES, in one transaction (the caller's):

1. A new role under its own key (from the name, or given). A key already taken is never edited:
   the same template asked again under the same key returns the agent it made (a retry), any
   other existing key is refused (409). A key BOSS ships a role for is refused too, so a template
   can never land on a shared role through this path.
2. It inherits from the template's base role (`version.role_key`, the shipped role YAML): its
   boundaries and voice (never the base agent's face or callsign). Its mission is the operator's
   purpose, else the template's description; the template's rules join its `must` boundaries.
3. Grants, through the one grant path (`agents.create_agent` → `assign_skill_to_role` and
   `grant_mcp`, each receipted and subject to skill_policy): the template's playbook as a `guide`
   skill, the skills chosen (default: the template's requested skills this project can grant)
   and the MCP servers chosen (default: the project's servers matching the template's requested
   integrations). Nobody's `allowed_callers` is widened; the agent holds the skill.
4. A Studio profile on the NEW role only: the template's prompts, rules, model policy, limits
   and output contract, published (provenance `agency_template`, so the model policy binds this
   agent and no other: model_router.store.agent_model_policy_source).
5. Its template link (agent_templates, `how = operator`), and one `agent.born_from_template`
   receipt naming the template, its upstream commit, and what was granted.

No other role's `role_skills`, `role_mcp_servers`, spec or profile changes; the tests pin that
across a whole division of templates.

Behind `BOSS_AGENT_FROM_TEMPLATE` (Settings.agent_from_template_enabled, on by default).
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Iterable, Optional

from sqlalchemy import text
from sqlalchemy.engine import Connection

from . import agent_templates, agents
from .agents import AgentError
from .core import emit_event

_log = logging.getLogger(__name__)

#: The receipt every birth from a template writes, with what it granted.
RECEIPT = "agent.born_from_template"
#: The provenance `source` of the Studio profile written on the new role.
PROFILE_SOURCE = "agency_template"
#: The divisions the console's picker shows first (software delivery); the rest are one click.
SDLC_DIVISIONS = ("engineering", "testing", "security", "design", "product",
                  "project-management")
#: The persona fields of the base role a new agent does NOT inherit: they are who the shipped
#: agent is (its face, its callsign, its line), and a second agent wearing them is two in one.
_NOT_INHERITED = ("avatar", "callsign", "tagline")
#: The most template rules added to the new agent's `must` boundaries.
_MAX_RULES = 12


def enabled(settings: Any) -> bool:
    return bool(getattr(settings, "agent_from_template_enabled", True))


# ── The template ─────────────────────────────────────────────────────────────────────────────

def _payload(settings: Any, template_id: str) -> tuple[dict[str, Any], Path]:
    """The Agency template's YAML and path. 404 for anything that is not an Agency template."""
    from .agent_studio import AgentStudioService

    wanted = str(template_id or "").strip()
    card = agent_templates.get_template(settings, wanted)
    if card is None:
        raise AgentError(f"no Agency template {wanted!r}.", status=404)
    studio = AgentStudioService(settings)
    path = studio._find_template_path(wanted)
    if path is None or studio._agency_root().resolve() not in path.resolve().parents:
        raise AgentError(f"no Agency template {wanted!r}.", status=404)
    payload = studio._load_yaml(path)
    if payload.get("id") != wanted:
        raise AgentError(f"the Agency template file for {wanted!r} names another id.")
    return payload, path


def _base_role(payload: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """The template's base role key and its shipped YAML ({} when BOSS ships none)."""
    key = str((payload.get("version") or {}).get("role_key") or "").strip().lower()
    return key, (agents._shipped_role(key) or {}) if key else {}


def _held_by_name(connection: Connection, project_id: str) -> dict[str, dict[str, Any]]:
    from .skill_definitions import assignable_catalogue

    return {s["skill_id"]: s for s in assignable_catalogue(connection, project_id)}


def _grantable(connection: Connection, project_id: str, skill_id: str,
               catalogue: dict[str, dict[str, Any]]) -> bool:
    """Whether the grant path would accept this skill here (exists, and runs on this install)."""
    item = catalogue.get(skill_id)
    if item is None:
        return False
    if item["source"] == "builtin":
        from .skill_definitions import cannot_run_here

        try:
            return cannot_run_here(connection, project_id, skill_id) is None
        except Exception:  # noqa: BLE001 — unknown is not grantable by default
            return False
    return True


def _requested_skills(connection: Connection, project_id: str, payload: dict[str, Any],
                      forbidden: Iterable[str]) -> tuple[list[dict[str, Any]], list[str]]:
    """(skills the template asks for that this project can grant, the ones it cannot)."""
    from .skill_scope import matching_skill_ids

    catalogue = _held_by_name(connection, project_id)
    blocked = {str(f) for f in forbidden or []}
    offered: dict[str, dict[str, Any]] = {}
    missing: list[str] = []
    for reference in (payload.get("version") or {}).get("requested_skills") or []:
        reference = str(reference).strip()
        if not reference:
            continue
        found = sorted(s for s in matching_skill_ids(reference, set(catalogue))
                       if s not in blocked and _grantable(connection, project_id, s, catalogue))
        if not found or "*" in reference and len(found) > 8:
            # A wide wildcard is a scope, not a pick: it is not pre-ticked skill by skill.
            missing.append(reference)
            continue
        for skill_id in found:
            item = catalogue[skill_id]
            offered.setdefault(skill_id, {"skill_id": skill_id, "label": item["label"],
                                          "summary": item.get("summary") or "",
                                          "requested_as": reference})
    return list(offered.values()), missing


def _requested_servers(connection: Connection, project_id: str,
                       payload: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
    """(the project's MCP servers matching the template's integrations, integrations unmatched).

    A server matches an integration when its name is the integration, or one of its words."""
    import re

    from .mcp_registry import list_mcp_servers

    servers = list_mcp_servers(connection, project_id)
    offered: dict[str, dict[str, Any]] = {}
    missing: list[str] = []
    for integration in (payload.get("version") or {}).get("requested_integrations") or []:
        want = str(integration).strip().lower()
        if not want:
            continue
        hits = [s for s in servers
                if str(s["name"]).strip().lower() == want
                or want in re.split(r"[^a-z0-9]+", str(s["name"]).strip().lower())]
        if not hits:
            missing.append(want)
        for s in hits:
            offered.setdefault(s["id"], {"mcp_server_id": s["id"], "server": s["name"],
                                         "enabled": bool(s.get("enabled", True)),
                                         "requested_as": want})
    return list(offered.values()), missing


def _free_key(connection: Connection, project_id: str, name: str) -> str:
    """The first key from the name that is neither taken here nor a shipped role's."""
    base = agents.key_from_name(name) or "agent"
    for n in range(1, 50):
        key = base if n == 1 else f"{base[:60]}_{n}"
        if agents._role(connection, project_id, key) is None and agents._shipped_role(key) is None:
            return key
    return base


def _born_from_of(connection: Connection, project_id: str, role_key: str) -> dict[str, Any]:
    raw = connection.execute(
        text("SELECT born_from FROM roles WHERE project_id = :p AND role_key = :k"),
        {"p": project_id, "k": role_key}).scalar()
    if isinstance(raw, str):
        import json

        try:
            raw = json.loads(raw)
        except ValueError:
            raw = {}
    return dict(raw or {}) if isinstance(raw, dict) else {}


def _born_from_template(connection: Connection, project_id: str, template_id: str) -> list[str]:
    """The agents already born from this template here (for the picker and for retries)."""
    rows = connection.execute(
        text("SELECT role_key FROM roles WHERE project_id = :p "
             "AND born_from ->> 'kind' = :kind AND born_from ->> 'template_id' = :t "
             "ORDER BY role_key"),
        {"p": project_id, "kind": agents.AGENCY_TEMPLATE_BIRTH, "t": template_id}).scalars().all()
    return [str(r) for r in rows]


# ── What the console offers ──────────────────────────────────────────────────────────────────

def offer(connection: Connection, settings: Any, project_id: str,
          template_id: str) -> dict[str, Any]:
    """GET /v1/agent-templates/{id}/new-agent: what "Create agent" would make, before it does.

    The pre-ticked skills and MCP servers, what the template asked for that this project lacks,
    the key it would get, and the shared role an install would change instead (with how many
    workflow steps name it)."""
    payload, _ = _payload(settings, template_id)
    card = agent_templates.get_template(settings, template_id) or {}
    base_key, base = _base_role(payload)
    forbidden = (base.get("permissions") or {}).get("forbidden_skills") or []
    skills, missing_skills = _requested_skills(connection, project_id, payload, forbidden)
    servers, missing_servers = _requested_servers(connection, project_id, payload)
    meta = dict(payload.get("template") or {})
    shared = agents._role(connection, project_id, base_key) if base_key else None
    steps = len(agents.steps_naming(connection, project_id, base_key)) if shared else 0
    name = str(payload.get("name") or template_id)
    return {
        "project_id": project_id,
        "enabled": enabled(settings),
        "template": {**card, "upstream_commit": str(meta.get("upstream_commit") or ""),
                     "upstream_path": str(meta.get("upstream_path") or "")},
        "name": name,
        "role_key": _free_key(connection, project_id, name),
        "mission": str(payload.get("description") or ""),
        "playbook_skill": str(meta.get("playbook_skill") or "") or None,
        "skills": skills,
        "missing_skills": missing_skills,
        "mcp_servers": servers,
        "missing_integrations": missing_servers,
        "base_role": {"role_key": base_key, "name": (shared or {}).get("display_name")
                      or base.get("display_name") or base_key,
                      "installed": shared is not None, "named_on_steps": steps},
        "already_made": _born_from_template(connection, project_id, template_id),
    }


# ── The birth ────────────────────────────────────────────────────────────────────────────────

def _boundaries(base: dict[str, Any], payload: dict[str, Any]) -> dict[str, list[str]]:
    raw = base.get("boundaries") if isinstance(base.get("boundaries"), dict) else {}
    must = [str(x) for x in raw.get("must") or []]
    rules = [str(r) for r in (payload.get("version") or {}).get("rules") or [] if str(r).strip()]
    must += [r for r in rules[:_MAX_RULES] if r not in must]
    return {"must": must[:40], "must_not": [str(x) for x in raw.get("must_not") or []][:40]}


def _persona(base: dict[str, Any]) -> Optional[dict[str, Any]]:
    voice = dict(base.get("persona") or {}) if isinstance(base.get("persona"), dict) else {}
    for field in _NOT_INHERITED:
        voice.pop(field, None)
    return voice or None


def _write_profile(connection: Connection, settings: Any, project_id: str, role_key: str,
                   display: str, payload: dict[str, Any], path: Path, granted: list[str],
                   actor: str) -> dict[str, Any]:
    """The template's Studio profile on the new role, published. Never on another role."""
    from .agent_studio import AgentStudioService, AgentVersionStateError
    from .skill_scope import matching_skill_ids

    studio = AgentStudioService(settings)
    agent_key = role_key
    n = 2
    # Never a key taken here, nor one the spec pack seeds a profile under (core or Agency): the
    # seed would want that key later, and it skips a profile it did not make (_seed_agent).
    while (studio._find_agent_by_key(connection, project_id, agent_key) is not None
           or studio._find_template_path(agent_key) is not None):
        agent_key = f"{role_key[:56]}_profile{'' if n == 2 else n}"
        n += 1
    definition = studio.create_agent(
        connection, project_id=project_id, agent_key=agent_key, name=display,
        description=str(payload.get("description") or ""),
        owner=str(payload.get("owner") or "vp_agents"), actor=actor, source=PROFILE_SOURCE)
    version_payload = dict(payload.get("version") or {})
    held = set(granted)
    version_payload["role_key"] = role_key
    # What the profile asks for is what the agent was given: never more (publish would refuse).
    version_payload["requested_skills"] = sorted(
        str(r) for r in version_payload.get("requested_skills") or []
        if matching_skill_ids(str(r), held))
    version_payload["provenance"] = {
        **dict(version_payload.get("provenance") or {}),
        "source": PROFILE_SOURCE,
        "template_id": str(payload.get("id")),
        "path": str(path.relative_to(settings.specpack_root)),
        "upstream_commit": str((payload.get("template") or {}).get("upstream_commit") or ""),
        "trusted": True,
    }
    version = studio.create_agent_version(connection, definition["id"], project_id=project_id,
                                          actor=actor, **version_payload)
    try:
        version = studio.publish_agent_version(connection, project_id, version["id"],
                                               actor=actor)
    except AgentVersionStateError as error:
        raise AgentError(f"the template's profile does not validate: {error}") from error
    return {"agent_definition_id": definition["id"], "agent_key": agent_key,
            "agent_version_id": version["id"], "status": version["status"]}


def create_from_template(
    connection: Connection,
    settings: Any,
    project_id: str,
    template_id: str,
    *,
    actor: str,
    name: Optional[str] = None,
    role_key: Optional[str] = None,
    purpose: Optional[str] = None,
    skills: Optional[Iterable[str]] = None,
    mcp_servers: Optional[Iterable[Any]] = None,
    reports_to: Optional[str] = None,
    team: Optional[str] = None,
) -> dict[str, Any]:
    """Make a new agent from an Agency template (see the module docstring). `skills` and
    `mcp_servers` None mean the template's defaults; [] means none beyond the playbook.

    Returns the agent (agents.get_agent) plus `created` (False on a retry that found the agent
    this template already made under this key), `template`, `granted` and `receipt_id`."""
    if not enabled(settings):
        raise AgentError("creating agents from templates is switched off on this install "
                         "(BOSS_AGENT_FROM_TEMPLATE).", status=409)
    payload, path = _payload(settings, template_id)
    template_id = str(payload["id"])
    display = str(name or "").strip() or str(payload.get("name") or template_id)
    given = str(role_key or "").strip().lower()
    key = given or agents.key_from_name(display)

    # A RETRY RETURNS WHAT IT MADE; ANY OTHER EXISTING KEY IS NEVER EDITED.
    if key and agents._role(connection, project_id, key) is not None:
        born = _born_from_of(connection, project_id, key)
        if (born.get("kind") == agents.AGENCY_TEMPLATE_BIRTH
                and born.get("template_id") == template_id):
            return {**agents.get_agent(connection, project_id, key), "created": False,
                    "template": born, "granted": None, "receipt_id": None, "warnings": []}
        raise AgentError(
            f"an agent {key!r} already exists on this project and was not made from "
            f"{payload.get('name') or template_id}. Give the new agent another name.",
            status=409)
    base_key, base = _base_role(payload)
    if key and agents._shipped_role(key) is not None:
        raise AgentError(
            f"{key!r} is the key of an agent BOSS ships, shared by its workflows. A template "
            "agent gets its own key: give it another name.", status=409)

    forbidden = (base.get("permissions") or {}).get("forbidden_skills") or []
    if skills is None:
        chosen = [s["skill_id"] for s in _requested_skills(connection, project_id, payload,
                                                             forbidden)[0]]
    else:
        chosen = [str(s).strip() for s in skills if str(s).strip()]
    if mcp_servers is None:
        servers: list[Any] = [s["mcp_server_id"]
                              for s in _requested_servers(connection, project_id, payload)[0]]
    else:
        servers = list(mcp_servers)

    from .agent_studio import AgentStudioService

    warnings: list[str] = []
    playbook: Optional[str] = None
    try:
        playbook = AgentStudioService(settings).save_template_playbook(
            connection, project_id, payload, actor)
    except Exception as error:  # noqa: BLE001 — the agent is still made; the gap is said
        _log.warning("playbook for %s not saved", template_id, exc_info=True)
        warnings.append(f"Its playbook could not be saved: {error}")
    if (payload.get("template") or {}).get("playbook_skill") and not playbook and not warnings:
        warnings.append("The template names a playbook that is not shipped with this install.")
    to_grant = ([playbook] if playbook else []) + [s for s in chosen if s != playbook]

    meta = dict(payload.get("template") or {})
    origin = {"kind": agents.AGENCY_TEMPLATE_BIRTH, "template_id": template_id,
              "base_role": base_key, "upstream_commit": str(meta.get("upstream_commit") or "")}
    made = agents.create_agent(
        connection, project_id, actor=actor, name=display, role_key=key or None,
        purpose=str(purpose or "").strip() or str(payload.get("description") or ""),
        skills=to_grant, mcp_servers=servers, reports_to=reports_to,
        boundaries=_boundaries(base, payload), persona=_persona(base),
        born_from=origin, team=team or base.get("team"), _template_birth=True)
    key = made["role_key"]
    warnings += list(made.get("warnings") or [])

    granted_skills = sorted(agents._held_skill_ids(connection, project_id, key))
    granted_servers = [dict(r) for r in connection.execute(
        text("SELECT r.mcp_server_id, s.name AS server FROM role_mcp_servers r "
             "JOIN mcp_servers s ON s.id = r.mcp_server_id "
             "WHERE r.project_id = :p AND r.role_key = :k ORDER BY s.name"),
        {"p": project_id, "k": key}).mappings().all()]
    profile = _write_profile(connection, settings, project_id, key, display, payload, path,
                             granted_skills, actor)
    link_receipt = agent_templates.record_born(connection, settings, project_id, key,
                                               template_id, actor=actor)
    granted = {"playbook": playbook, "skills": granted_skills, "mcp_servers": granted_servers}
    receipt = emit_event(connection, project_id, RECEIPT, actor, "role", key, {
        "template_id": template_id, "template_name": str(payload.get("name") or ""),
        "upstream_commit": origin["upstream_commit"], "license": str(meta.get("license") or ""),
        "base_role": base_key, "playbook": playbook, "skills_granted": granted_skills,
        "mcp_servers_granted": [s["mcp_server_id"] for s in granted_servers],
        "studio_profile": profile, "template_link_receipt": link_receipt})
    return {**agents.get_agent(connection, project_id, key), "created": True,
            "template": origin, "granted": granted, "studio_profile": profile,
            "receipt_id": str(receipt or ""), "warnings": warnings}


__all__ = ["PROFILE_SOURCE", "RECEIPT", "SDLC_DIVISIONS", "create_from_template", "enabled",
           "offer"]
