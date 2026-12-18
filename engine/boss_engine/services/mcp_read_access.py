"""Reusable, personal MCP authority for specific project agents and reviewed reads."""
from __future__ import annotations

from typing import Any

from sqlalchemy import text

from ..identity import P, authz, consent, grants, passports as agent_passports
from ..identity.scope import ResolvedScope
from ..identity.delegation import GrantRequest
from . import agents, connection_credentials as credentials, mcp_registry as registry, seed_exclusions


def allowed_reads(server: dict) -> set[str]:
    if not server.get("enabled") or not registry.reviewed(server):
        return set()
    allowed = set()
    for tool in server.get("tools") or []:
        name = tool.get("name")
        if not name or tool.get("x-boss-access") in ("write", "catalog"):
            continue
        tier = registry._declared_tier(server, name)
        if (registry.tool_tier(server, name, tier) == 0
                and not registry.declares_not_read_only(server, name)
                and registry.tool_policy(server, name, tier) == "allow"):
            allowed.add(name)
    return allowed


def default_roles(db, project: str, server: dict) -> list[str]:
    excluded = seed_exclusions.excluded(db, project, "role_skill")
    roles = db.execute(text("SELECT role_key FROM roles WHERE project_id=:p AND role_key <> 'human' ORDER BY role_key"),
                       {"p": project}).scalars()
    return [role for role in roles if agents.role_mcp_subject(role, server["name"]) not in excluded]


def apply_project_defaults(db, project: str, server_id: str, actor: str) -> int:
    db.execute(text("SELECT id FROM mcp_servers WHERE project_id=:p AND id=:s FOR UPDATE"),
               {"p": project, "s": server_id})
    server = registry.get_mcp_server(db, project, server_id)
    reads = sorted(allowed_reads(server)) if server else []
    if not reads:
        return 0
    held = set(db.execute(text("SELECT role_key FROM role_mcp_servers WHERE project_id=:p AND mcp_server_id=:s"),
                          {"p": project, "s": server_id}).scalars())
    added = 0
    for role in default_roles(db, project, server):
        if role not in held:
            agents.grant_mcp(db, project, actor=actor, role_key=role, mcp_server_id=server_id, tools=reads)
            added += 1
    return added


def personal_grants(db, person: str, project: str, server_id: str):
    for grant in grants.for_person(person, db=db):
        scope = grant.resources.get("mcp") or {}
        if (grants.is_live(grant) and not grant.task_run_id and tuple(grant.project_ids) == (project,)
                and scope.get("servers") == [server_id] and isinstance(scope.get("read_tools"), list)):
            yield grant


def authorize(db, ctx, project: str, server_id: str, roles: list[str], tools: list[str], *, enable_invocation: bool = False):
    # Serialize two submits and serialize role changes with grant_mcp / revoke_mcp.
    db.execute(text("SELECT id FROM mcp_servers WHERE project_id=:p AND id=:s FOR UPDATE"),
               {"p": project, "s": server_id})
    server = registry.get_mcp_server(db, project, server_id)
    if not ctx.is_human_session or credentials.org_of_project(db, project) != ctx.principal.org_id:
        raise grants.GrantRefused("forbidden", 403)
    if not server or server["credential_policy"] not in ("per_user", "per_user_fallback"):
        raise ValueError("Choose a connector that uses your personal account.")
    person = ctx.principal.id
    credential = credentials.find(db, project, server_id=server_id, subject_kind="user", subject_id=person)
    if not credential or credential["status"] != "active":
        raise ValueError("Connect your account before authorizing background reads.")
    names = sorted(set(tools))
    if not names or not set(names) <= allowed_reads(server):
        raise ValueError("The reviewed read tools changed. Refresh the connector and try again.")
    selected = sorted(set(roles))
    if not selected or "human" in selected:
        raise ValueError("Choose at least one project agent.")
    installed = set(db.execute(text("SELECT role_key FROM roles WHERE project_id=:p"),
                               {"p": project}).scalars())
    if not set(selected) <= installed:
        raise ValueError("Choose agents installed in this project.")
    passports = consent._agents(db, project, selected)
    if not passports or any(not p.active for p in passports):
        raise ValueError("Each selected project agent needs an active Passport.")
    for passport in sorted(passports, key=lambda p: p.agent_id):
        if "skill:invoke" not in passport.ceiling:
            if not enable_invocation:
                raise ValueError("These agents need permission to invoke tools on their Passports. Refresh and review.")
            db.execute(text("SELECT agent_id FROM identity_agent_passports WHERE agent_id=:id FOR UPDATE"),
                       {"id": passport.agent_id})
            current = agent_passports.require(passport.agent_id, db=db)
            agent_passports.set_ceiling(ctx, current.agent_id, current.ceiling | {"skill:invoke"}, db=db)
    agent_ids = sorted(p.agent_id for p in passports)
    for role in selected:
        held = db.execute(text("SELECT tools FROM role_mcp_servers WHERE project_id=:p "
                               "AND mcp_server_id=:s AND role_key=:r"),
                          {"p": project, "s": server_id, "r": role}).first()
        if held and (not held.tools or set(names) <= set(held.tools)):
            continue
        assignment = authz.check(ctx, P.AGENT_ABILITY_ASSIGN, ResolvedScope.in_project(ctx.principal.org_id, project), db=db)
        if not assignment.allowed:
            raise grants.GrantRefused(assignment.error_body().get("error", "forbidden"), assignment.status,
                                      {"permission": P.AGENT_ABILITY_ASSIGN})
        agents.grant_mcp(db, project, actor=person, role_key=role, mcp_server_id=server_id,
                         tools=sorted(set(names) | (set(held.tools) if held else set())))
    earlier = list(personal_grants(db, person, project, server_id))
    for grant in earlier:
        if (sorted(grant.agent_ids) == agent_ids and grant.resources["mcp"]["read_tools"] == names
                and grant.permissions == frozenset({"skill:invoke"})):
            return grant
    made = grants.create_grant(ctx, GrantRequest(
        agent_ids=tuple(agent_ids), project_ids=(project,), permissions=frozenset({"skill:invoke"}),
        resources={"mcp": {"as_user": True, "servers": [server_id], "read_tools": names}},
        purpose=f"Background reads from {server['name']}"), db=db)
    # A NEW AUTHORIZATION REPLACES THE PERSON'S EARLIER ONE for this server: the superseded
    # background grant is revoked (audited, cascaded to the runs under it), never left live
    # beside the new one with its older agents or reads.
    from ..identity.cascade import CascadeTrigger, revoke_cascade

    for old in earlier:
        revoke_cascade(CascadeTrigger.GRANT_REVOKED, old.id, actor=ctx,
                       reason=f"replaced by background grant {made.id}", db=db)
    return made


def check_call(db, grant: Any, who, project: str, server: dict, tool: str | None) -> None:
    """A background grant (``read_tools``) lends the person's account only to its agents, in its
    project, on its server — and, for a CALL, only for one of its reviewed reads the agent holds.
    ``tool`` None is LISTING the server's tools (tools/list): allowed under the same grant, agent,
    project and server, since a listing reads no data and runs nothing."""
    scope = (grant.resources if grant else {}).get("mcp") or {}
    if "read_tools" not in scope:  # Older grants retain their usual policy.
        return
    same = (grants.is_live(grant) and who.person_id == grant.user_principal_id
            and who.agent_id in grant.agent_ids and project in grant.project_ids
            and server.get("id") in scope.get("servers", []))
    if same and tool is None:
        return
    if not (same and isinstance(scope["read_tools"], list) and tool in scope["read_tools"]
            and tool in allowed_reads(server)
            and agents.holds_mcp_tool(db, project, who.agent_role, server["id"], tool)):
        raise credentials.NoDelegation("This background grant covers only the selected reviewed reads.")
