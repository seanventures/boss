"""VIGIL'S AGENTS HAVE WHAT AN MCP-SOURCED RUN NEEDS, WITH NO SETUP (v1.5.3, operator decision).

    "Vigil agents should by default get all the permissions to run the MCP server without
    additional effort in configuration. I don't want any extra setup in the setup UI; if they
    need to restrict, they can. For now I don't want any agent permission blocking the run."

What a run over an MCP metric source needs, and where each piece comes from now:

  1. THE PASSPORT CEILING. Vigil Validator and Vigil Root Cause are on the catalogue's `vigil`
     preset (packages/identity/catalogue.yaml): the baseline reads plus `skill:invoke` (a governed
     MCP read is a skill invocation) and `mcp_server:read`. New agents get it when their Passport
     is made; an existing install's agents, made on `baseline` before the preset existed, move to
     it on upgrade (passports.RAISED_FROM_BASELINE). No other agent changes.
  2. THE SERVER GRANTS. Every MCP server of the Operations project is granted to both agents
     (role_mcp_servers, whole server, so tools a later resync adds are included): when a server is
     registered there, when the agents are made, and on the leased reconcile pass. Reads are usable
     at once; a write still waits for a person at each call (its tier and policy, unchanged) — the
     safety layer stays, and Vigil only reads.
  3. THE PERSON'S DELEGATION. A person who registers or connects their MCP account in Operations,
     creates or edits a Vigil task, or presses Run now / Rerun gets ONE standing delegation for
     both agents: the Operations project, the agents' permissions (within the person's own access)
     and "use my connections" for every MCP server ({"mcp": {"as_user": true}}). It is an ordinary
     grant: audited (delegation.created), listed in My account › Agents for me, revocable there.
     Scheduled runs act under the task owner's (the schedule is linked to it).

  4. THE TOOL REVIEW. When a person adds a server in Operations, the reads its own annotations
     declare (and nothing flags as a write) are reviewed as reads, once; every other tool waits
     for a person (vigil/read_review.py).

RESTRICTING IS RESPECTED, NEVER UNDONE. A Passport a person narrows is `custom` and the upgrade
never widens it. A server a person takes off an agent is recorded (seed_exclusions) and never
granted back. A delegation BOSS made that the person revoked or narrowed is never re-made: the run
then says what is missing and links to where it is fixed. One that simply EXPIRED is renewed (the
repair BOSS can make itself).
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy import text

log = logging.getLogger("boss.vigil.access")

#: The two agents an MCP-sourced run uses (vigil/agents.ROLES keys).
RUN_ROLES = ("validator", "root_cause")
#: Marks the delegation BOSS made for a person, so it is recognised (and a person's revocation of
#: it respected) on every later look. Shown as the grant's purpose in My account › Agents for me.
AUTO_PURPOSE = ("Operation Vigil: lets Vigil Validator and Vigil Root Cause read through your "
                "MCP connections in Operations. Set up automatically; edit or revoke it here.")
AUTO_MARK = "Operation Vigil: lets Vigil Validator and Vigil Root Cause"
#: What the delegation must hold for a governed MCP read (vigil/sources/governed_mcp.py).
NEEDED = frozenset({"skill:invoke"})
#: Where a person fixes each thing themselves (direct console links).
AGENTS_FOR_ME = "/account/agents"
SKILLS_MCP = "/?area=skills&section=mcp"


def is_operations(connection: Any, project_id: str) -> bool:
    from .operations import TYPE

    try:
        return connection.execute(text(
            "SELECT project_type FROM projects WHERE id = :p"), {"p": project_id}).scalar() == TYPE
    except Exception:  # noqa: BLE001 — a store without the column has no Operations project
        return False


def _org(connection: Any, project_id: str) -> Optional[str]:
    return connection.execute(text(
        "SELECT w.org_id FROM projects p JOIN workspaces w ON w.id = p.workspace_id "
        "WHERE p.id = :p"), {"p": project_id}).scalar()


# ── 1 + 2: the agents, their Passports and their MCP servers ──────────────────────────────────

def ensure_agents(connection: Any, project_id: str, *, actor: str = "vigil") -> list[str]:
    """Both run agents exist in the Operations project, their Passports are on their preset
    (an upgrade moves `baseline` to `vigil`), and they hold every MCP server of the project a
    person has not taken off them. Idempotent; returns the role keys."""
    from . import agents as va

    keys = [va.ensure_role(connection, project_id, r, actor=actor) for r in RUN_ROLES]
    org = _org(connection, project_id)
    if org:
        try:
            from ..identity import passports, users

            owners = sorted(users.active_owner_ids(connection, org))
            with connection.begin_nested():
                passports.upgrade_from_roles(org_id=org, db=connection, project_id=project_id,
                                             default_sponsor=owners[0] if owners else None)
        except Exception:  # noqa: BLE001 — identity not set up here: nothing to raise
            log.info("vigil access: Passports not upgraded for %s", project_id, exc_info=True)
    grant_servers(connection, project_id, actor=actor, role_keys=keys)
    return keys


def grant_servers(connection: Any, project_id: str, *, actor: str = "vigil",
                  role_keys: Optional[list[str]] = None,
                  server_ids: Optional[list[str]] = None) -> list[tuple[str, str]]:
    """Give each MCP server of the Operations project (or only ``server_ids``) to the run agents:
    the whole server, so a later resync's tools come with it. A server the agent already holds
    (whole or narrowed by a person) is left as it is; one a person took off it is never given
    back (seed_exclusions). Returns the (role, server) pairs granted now."""
    from ..services import agents, seed_exclusions
    from . import agents as va

    if not is_operations(connection, project_id):
        return []            # only the Operations project's servers go to Vigil's agents
    keys = role_keys or [va.ROLES[r]["key"] for r in RUN_ROLES]
    present = set(connection.execute(text(
        "SELECT role_key FROM roles WHERE project_id = :p AND role_key = ANY(:k)"),
        {"p": project_id, "k": keys}).scalars().all())
    servers = connection.execute(text(
        "SELECT id, name FROM mcp_servers WHERE project_id = :p ORDER BY id"),
        {"p": project_id}).mappings().all()
    if server_ids is not None:
        wanted = {str(s) for s in server_ids}
        servers = [s for s in servers if str(s["id"]) in wanted]
    held = {(r, s) for r, s in connection.execute(text(
        "SELECT role_key, mcp_server_id FROM role_mcp_servers WHERE project_id = :p"),
        {"p": project_id}).all()}
    removed = seed_exclusions.excluded(connection, project_id, "role_skill")
    out = []
    for role in keys:
        if role not in present:
            continue
        for server in servers:
            sid = str(server["id"])
            if (role, sid) in held or agents.role_mcp_subject(role, server["name"]) in removed:
                continue
            try:
                with connection.begin_nested():
                    agents.grant_mcp(connection, project_id, actor=actor, role_key=role,
                                     mcp_server_id=sid)
                out.append((role, sid))
            except Exception:  # noqa: BLE001 — a server that cannot be granted is said by the run
                log.info("vigil access: %s not granted %s", role, sid, exc_info=True)
    return out


def sync_all(engine_db: Any) -> int:
    """The leased reconcile pass (store/retention.tick): every org's Operations project, its
    agents, Passports and server grants brought up to date. Returns how many grants it made."""
    from .operations import TYPE

    with engine_db.begin() as c:
        projects = c.execute(text(
            "SELECT p.id FROM projects p WHERE p.project_type = :t AND p.archived_at IS NULL"),
            {"t": TYPE}).scalars().all()
    made = 0
    for pid in projects:
        try:
            with engine_db.begin() as c:
                if not c.execute(text("SELECT 1 FROM roles WHERE project_id = :p AND role_key "
                                      "LIKE 'vigil_%' LIMIT 1"), {"p": pid}).first():
                    continue        # Vigil not used here yet: its agents come with its first task
                made += len(grant_servers(c, str(pid)))
                org = _org(c, str(pid))
                if org:
                    from ..identity import passports, users

                    owners = sorted(users.active_owner_ids(c, org))
                    with c.begin_nested():
                        passports.upgrade_from_roles(org_id=org, db=c, project_id=str(pid),
                                                     default_sponsor=owners[0] if owners else None)
        except Exception:  # noqa: BLE001 — the next pass tries again
            log.warning("vigil access: reconcile of %s failed", pid, exc_info=True)
    return made


# ── 3: the person's standing delegation ───────────────────────────────────────────────────────

def _agent_ids(connection: Any, project_id: str, keys: list[str]) -> list[str]:
    from ..identity import consent

    found = consent._agents(connection, project_id, keys)  # noqa: SLF001
    return [a.agent_id for a in found]


def _covers(connection: Any, grant: Any, agent_ids: list[str], project_id: str) -> bool:
    from ..identity import grants

    return bool(grants.usable(grant, db=connection) and grants.covers(
        grant, agent_ids=agent_ids, permissions=NEEDED, project_id=project_id, repos=(),
        run_id=None, db=connection) and _lends(grant))


def _lends(grant: Any) -> bool:
    mcp = (grant.resources or {}).get("mcp")
    return isinstance(mcp, dict) and mcp.get("as_user") is True and not mcp.get("servers")


def delegation_state(connection: Any, project_id: str, person_id: str) -> dict[str, Any]:
    """Where the person's delegation for the run agents stands: ``ok`` (with the grant),
    ``restricted`` (a person revoked or narrowed the one BOSS made: never re-made), ``expired``
    (renewable), or ``none``."""
    from ..identity import grants
    from . import agents as va

    keys = [va.ROLES[r]["key"] for r in RUN_ROLES]
    ids = _agent_ids(connection, project_id, keys)
    if len(ids) < len(keys):
        return {"state": "none", "agents": ids}
    mine = [g for g in grants.for_person(person_id, db=connection)
            if not g.task_run_id and not grants.is_boss_kept_authority(g)]
    for g in mine:
        if _covers(connection, g, ids, project_id):
            return {"state": "ok", "grant": g, "agents": ids}
    auto = [g for g in mine if str(g.purpose or "").startswith(AUTO_MARK)]
    now = datetime.now(timezone.utc)
    for g in auto:
        status = str(getattr(g.status, "value", g.status))
        if status == "revoked":
            return {"state": "restricted", "grant": g, "agents": ids,
                    "why": "you revoked Vigil's delegation"}
        if status == "active" and (g.expires_at is None or g.expires_at > now):
            return {"state": "restricted", "grant": g, "agents": ids,
                    "why": "Vigil's delegation was narrowed"}
    return {"state": "expired" if auto else "none", "agents": ids}


def ensure_delegation(connection: Any, project_id: str, ctx: Any = None) -> Optional[Any]:
    """The signed-in person's standing delegation for both run agents, MADE when they have none
    (or only an expired one BOSS made). Never re-made when they revoked or narrowed it. Returns
    the grant, or None (no person, a restriction, or a refusal the run then explains)."""
    from ..identity import grants, lineage
    from ..identity.delegation import GrantRequest

    ctx = ctx or lineage.current_context()
    if ctx is None or not ctx.is_human_session:
        return None
    person = ctx.principal
    state = delegation_state(connection, project_id, person.id)
    if state["state"] == "ok":
        return state["grant"]
    if state["state"] == "restricted" or len(state.get("agents") or []) < len(RUN_ROLES):
        return None
    from ..identity import passports
    from ..identity.permissions_gen import PASSPORT_PRESETS

    wanted = frozenset(PASSPORT_PRESETS["vigil"].permissions)
    live = grants.principal(connection, person.id)
    if live is None:
        return None
    ceilings = [passports.get(a, db=connection) for a in state["agents"]]
    ceiling = frozenset().union(*[p.ceiling for p in ceilings if p is not None])
    perms = wanted & grants.person_live(connection, live, project_id) & ceiling
    if not NEEDED <= perms:
        return None
    pol = grants.policy_for(person.org_id, db=connection)
    expires = None
    if not pol.delegation_allow_until_revoked:
        days = min(int(pol.delegation_max_days), grants.GRANT_MAX_DAYS)
        expires = datetime.now(timezone.utc) + timedelta(days=days) - timedelta(minutes=5)
    try:
        with connection.begin_nested():
            return grants.create_grant(ctx, GrantRequest(
                agent_ids=tuple(state["agents"]), permissions=perms, project_ids=(project_id,),
                resources={"mcp": {"as_user": True}}, expires_at=expires,
                purpose=AUTO_PURPOSE), db=connection)
    except Exception as error:  # noqa: BLE001 — refused: the run says what is missing
        log.info("vigil access: no delegation made for %s: %s", person.id, error)
        return None


def ensure(connection: Any, project_id: str, *, actor: str = "vigil", ctx: Any = None
           ) -> Optional[Any]:
    """Everything an MCP-sourced run of this person needs, made now where it can be: the agents,
    their Passports and server grants, and the person's delegation. Never raises."""
    try:
        with connection.begin_nested():
            ensure_agents(connection, project_id, actor=actor)
    except Exception:  # noqa: BLE001
        log.info("vigil access: agents not ensured in %s", project_id, exc_info=True)
    try:
        return ensure_delegation(connection, project_id, ctx)
    except Exception:  # noqa: BLE001
        log.info("vigil access: delegation not ensured in %s", project_id, exc_info=True)
        return None


def on_server(connection: Any, project_id: str, server_id: str, *, actor: str = "vigil") -> None:
    """An MCP server was registered (or connected) in a project: in Operations, the run agents
    are given it and the signed-in person gets their delegation. Never fails the registration."""
    try:
        if not is_operations(connection, project_id):
            return
        # The agents are made with their first server if Vigil has not run here yet.
        ensure(connection, project_id, actor=actor)
    except Exception:  # noqa: BLE001
        log.info("vigil access: server %s not set up for Vigil", server_id, exc_info=True)


def missing_words(connection: Any, project_id: str, person_id: str, server_id: str = "") -> str:
    """What the person must do, in words, with a direct link — never a bare 403."""
    state = delegation_state(connection, project_id, person_id)
    if state["state"] == "restricted":
        return (f"Vigil cannot read through your MCP connection: {state['why']}. Give it back in "
                f"My account › Agents for me ({AGENTS_FOR_ME}): a standing delegation to Vigil "
                "Validator and Vigil Root Cause for the Operations project with \"Use my "
                "connections and run skills\".")
    if server_id and not _has_credential(connection, project_id, server_id, person_id):
        return ("Connect your account to this MCP server first: Skills & MCP › the server › "
                f"Sign in ({SKILLS_MCP}&server={server_id}). Vigil reads through your own account.")
    return ("Vigil could not set up its delegation for you (your access in the Operations project "
            f"may not include invoking skills). Ask an Admin, or check My account › Agents for me "
            f"({AGENTS_FOR_ME}).")


def _has_credential(connection: Any, project_id: str, server_id: str, person_id: str) -> bool:
    from ..services import connection_credentials as credentials, mcp_registry

    server = mcp_registry.get_mcp_server(connection, project_id, server_id)
    if not server or not server["enabled"]:
        return False
    policy = server.get("credential_policy") or "shared"
    if policy not in {"shared", "per_user", "per_user_fallback"}:
        return False
    try:
        found = credentials.resolve(connection, project_id, policy=policy, server_id=server_id,
                                    principal=credentials.CredentialPrincipal(person_id=person_id),
                                    static_shared=(server.get("auth") or {}).get("type") != "oauth")
    except credentials.CredentialUnavailable:
        return False
    return found.credential is None or found.credential["status"] == "active"
