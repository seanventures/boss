"""Reconcile curated client inventory into project-owned, governed MCP registrations."""
import json
from pathlib import Path
import re
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import text

from . import agents, connection_credentials, mcp_registry, mcp_stdio_templates, seed_exclusions

Source = Literal["codex", "claude", "other"]
SOURCES = ("codex", "claude", "other")
NAME = r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$"
SNAPSHOTS = Path("/var/lib/boss/mcp-inventory")


class Entry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(pattern=NAME)
    kind: Literal["https", "stdio", "unsupported", "disabled"]
    url: str | None = Field(default=None, max_length=512)
    auth: Literal["oauth", "bearer"] | None = None
    bind: str | None = Field(default=None, pattern=NAME)

    launcher: Literal["uvx", "uv", "npx", "node", "node_repl", "python", "python3", "docker", "bash", "sh"] | None = None
    runtime_tools: list[Annotated[str, Field(pattern=NAME)]] = Field(default_factory=list, max_length=256)

    runtime_writes: list[Annotated[str, Field(pattern=NAME)]] = Field(default_factory=list, max_length=256)

    @model_validator(mode="after")
    def portable(self):
        if set(self.runtime_writes).intersection(self.runtime_tools):
            raise ValueError("Read and write grants must be distinct.")
        if (self.runtime_tools or self.runtime_writes) and not (self.kind == "stdio" and self.url):
            raise ValueError("Tool profiles require a workstation endpoint.")
        if self.kind == "https" or (self.kind == "stdio" and self.url):
            if self.kind == "stdio" and self.auth != "oauth":
                raise ValueError("Workstation endpoints require personal OAuth.")
            url = self.url or ""
            u = urlsplit(url)
            if (not self.auth or u.scheme != "https" or not u.hostname or u.port == 0
                    or not re.fullmatch(r"[A-Za-z0-9.-]+(?::[0-9]+)?", u.netloc)
                    or re.search(r"[\s\\$%?#]", url)
                    or u.path.rstrip("/") not in {"", "/mcp", "/api/mcp", "/v1/mcp", "/mcp/v1"}):
                raise ValueError("Expected a credential-free HTTPS MCP endpoint.")
        elif self.url is not None or self.auth is not None:
            raise ValueError("Only HTTPS entries carry an endpoint and authentication method.")
        return self


class Inventory(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_id: str = Field(pattern=NAME)
    source: Source
    # The workstation companion's own page (loopback only), for the console's "Open companion".
    companion_url: str | None = Field(default=None, pattern=r"^https://(localhost|127\.0\.0\.1):[0-9]{1,5}/$")
    # THE PERSON WHOSE WORKSTATION THIS IS: the companion's boss_user (their BOSS email or usr_ id),
    # published from the workstation. Their companion endpoints are theirs alone (mcp_oauth).
    owner: str | None = Field(default=None, max_length=320, pattern=r"^[^\s<>\"']+$")
    entries: list[Entry] = Field(max_length=256)

    @model_validator(mode="after")
    def unique(self):
        names = {entry.name.casefold() for entry in self.entries}
        if len(names) != len(self.entries):
            raise ValueError("Server names must be unique within an inventory.")
        return self


def published(project):
    if not re.fullmatch(NAME, project):
        raise ValueError("Invalid project.")
    found = []
    for source in SOURCES:
        path = SNAPSHOTS / f"{project}--{source}.json"
        if not path.exists():
            continue
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 256 * 1024:
            raise ValueError("Invalid workstation inventory.")
        batch = Inventory.model_validate_json(path.read_bytes())
        if (batch.source, batch.project_id) != (source, project):
            raise ValueError("Workstation inventory belongs to another project or source.")
        found.append(batch)
    return found


def history(connection, project):
    return [dict(row) for row in connection.execute(text("""
        SELECT source, name, state, server_id, properties FROM mcp_inventory_entries
        WHERE project_id=:p ORDER BY source, name"""), {"p": project}).mappings()]


def workstation_view(connection, project):
    """Include published endpoints that have not yet been registered. Reading never registers."""
    rows = {(row["source"], row["name"]): row for row in history(connection, project)}
    endpoints = {s["id"]: s["url"] for s in mcp_registry.list_mcp_servers(connection, project)}
    for batch in published(project):
        for entry in batch.entries:
            key = batch.source, entry.name
            existing = rows.get(key)
            props = entry.model_dump(exclude={"name", "bind"}, exclude_none=True)
            if existing and existing["server_id"]:
                if entry.url and entry.url == endpoints.get(existing["server_id"]):
                    rows[key] = {**existing, "properties": props}
                elif entry.url or entry.kind == "disabled":
                    rows[key] = {**existing, "state": "disabled" if entry.kind == "disabled" else "conflict",
                                 "server_id": None, "properties": props}
                continue
            if existing and existing["state"] in {"conflict", "binding_required"}:
                rows[key] = {**existing, "properties": props}
                continue
            state = ("available" if entry.url else "needs_runtime" if entry.kind == "stdio" else entry.kind)
            rows[key] = {"source": batch.source, "name": entry.name, "properties": props,
                         "state": state, "server_id": None}
    return [rows[key] for key in sorted(rows)]


def _resolve(entry, servers, templates, previous):
    if entry.kind == "disabled":
        return "disabled", None, None
    binding = entry.bind or (previous and previous.get("binding") if entry.kind in {"stdio", "unsupported"} else None)
    if binding:
        linked = next((s for s in servers if s["name"] == binding), None)
        if (linked is None or linked.get("credential_policy") != "per_user"
                or (entry.url and entry.url != linked.get("url"))):
            return "binding_required", None, None
        return "linked", linked, None
    addr = entry.url
    auth = entry.auth
    if entry.kind == "stdio" and not addr:
        recipe = templates.get(entry.name)
        if recipe and recipe["reuse_key"] == "credential" and recipe.get("env_from_auth"):
            addr, auth = recipe["url"], "bearer"
    same_name = next((s for s in servers if s["name"].casefold() == entry.name.casefold()), None)
    if same_name and (addr != same_name["url"] or same_name.get("credential_policy") != "per_user"
                      or same_name.get("auth", {}).get("type") != auth):
        return "conflict", None, None
    if addr:
        same_addr = [s for s in servers if s["url"] == addr and s.get("credential_policy") == "per_user"
                     and s.get("auth", {}).get("type") == auth]
        if len(same_addr) > 1 and not same_name:
            return "binding_required", None, None
        if same_addr:
            return "linked", same_name or same_addr[0], None
        return "created", None, (addr, auth)
    return ("needs_runtime" if entry.kind == "stdio" else "unsupported"), None, None


def _register(connection, settings, project, actor, source, entry, servers, templates, prior, owner=None):
    state, server, new = _resolve(entry, servers, templates, prior)
    if new:
        addr, auth = new
        provenance = {"source": "client_sync", "client": source}
        if entry.kind == "stdio" and entry.url and owner:
            # A WORKSTATION ENDPOINT IS ONE PERSON'S. The companion behind it serves its owner's
            # upstream session, so only that person may ever hold a credential for it
            # (mcp_oauth.workstation_owner): the person the workstation published, never
            # whoever pressed Sync.
            provenance["owner_principal"] = owner
        try:
            with connection.begin_nested():
                server = mcp_registry.register_mcp_server(connection, project, entry.name, addr,
                    transport="stdio" if addr.startswith("stdio://") else "http", risk_tier=2,
                    auth={"type": auth}, actor=actor, settings=settings,
                    provenance=provenance)
                connection_credentials.set_policy(connection, project, server["id"], "per_user", actor=actor)
        except mcp_registry.McpServerConflict:
            state, server = "conflict", None
        else:
            servers.append({**server, "credential_policy": "per_user"})
    elif server and entry.kind == "stdio" and entry.url and owner:
        _backfill_owner(connection, project, server, owner)
    return state, server


def _backfill_owner(connection, project, server, owner):
    """A companion endpoint registered before owners were recorded (or linked, or added by hand)
    learns its owner from the workstation that publishes it; an existing owner is never replaced."""
    if (server.get("provenance") or {}).get("owner_principal"):
        return
    connection.execute(text("""UPDATE mcp_servers SET provenance = COALESCE(provenance, '{}'::jsonb)
        || jsonb_build_object('owner_principal', CAST(:o AS TEXT)) WHERE project_id = :p AND id = :id
        AND NOT (COALESCE(provenance, '{}'::jsonb) ? 'owner_principal')"""),
        {"o": owner, "p": project, "id": server["id"]})


def owner_principal(connection, published_owner):
    """The usr_ principal a workstation's published owner names (an id, or a BOSS email), or None."""
    who = str(published_owner or "").strip()
    if not who:
        return None
    if who.startswith("usr_"):
        return who
    try:
        with connection.begin_nested():
            found = connection.execute(text("SELECT principal_id FROM identity_users WHERE lower(email) = lower(:e)"),
                                       {"e": who}).scalars().all()
    except Exception:  # noqa: BLE001 — an install without identity tables
        return None
    return str(found[0]) if len(found) == 1 else None


def _store(connection, project, source, entry, state, server, prior):
    connection.execute(text("""INSERT INTO mcp_inventory_entries
        (project_id, source, name, state, server_id, binding, properties)
        VALUES (:p,:s,:n,:state,:id,:binding,CAST(:props AS JSONB))
        ON CONFLICT (project_id,source,name) DO UPDATE SET state=EXCLUDED.state,
        server_id=EXCLUDED.server_id, binding=EXCLUDED.binding, properties=EXCLUDED.properties"""),
        {"p": project, "s": source, "n": entry.name, "state": state,
         "id": server["id"] if server else None,
         "props": json.dumps(entry.model_dump(exclude={"name","bind"}, exclude_none=True)),
         "binding": entry.bind or (prior and prior["binding"] if entry.kind in {"stdio", "unsupported"} else None)})


def sync(connection, settings, project, actor, inventories, owner=None):
    connection.execute(text("SELECT pg_advisory_xact_lock(hashtext(:p))"), {"p": "mcp-sync:" + project})
    servers = mcp_registry.list_mcp_servers(connection, project)
    templates = {t["name"]: t for t in mcp_stdio_templates.list_templates(connection, project)
                 if t["status"] == "active"}
    for batch in inventories:
        previous = {r["name"]: r for r in connection.execute(text("""
            SELECT name, binding FROM mcp_inventory_entries WHERE project_id=:p AND source=:s
        """), {"p": project, "s": batch.source}).mappings()}
        # Dropped client entries leave inventory. Registrations and grants remain independently owned.
        connection.execute(text("DELETE FROM mcp_inventory_entries WHERE project_id=:p AND source=:s"),
                           {"p": project, "s": batch.source})
        batch_owner = owner_principal(connection, batch.owner) or owner
        for entry in batch.entries:
            prior = previous.get(entry.name)
            state, server = _register(connection, settings, project, actor, batch.source, entry, servers, templates,
                                      prior, batch_owner)
            _store(connection, project, batch.source, entry, state, server, prior)
    return history(connection, project)


def configure(connection, settings, project, actor, source, name, target, url, owner=None):
    """Finish a pending import using a personal registration or OAuth endpoint."""
    connection.execute(text("SELECT pg_advisory_xact_lock(hashtext(:p))"), {"p": "mcp-sync:" + project})
    params = {"p": project, "s": source, "n": name}
    row = connection.execute(text("""SELECT state,server_id,properties FROM mcp_inventory_entries
        WHERE project_id=:p AND source=:s AND name=:n"""), params).mappings().first()
    if not row:
        raise LookupError("This source has left the inventory. Sync the workstation again.")
    if row["server_id"]:
        return row["server_id"]
    if row["state"] == "disabled" or bool(target) == bool(url):
        raise ValueError("Choose one personal connection or one HTTPS MCP endpoint for an enabled source.")
    entry = Entry(name=name, kind="https" if url else "stdio", auth="oauth" if url else None, url=url, bind=target)
    servers = mcp_registry.list_mcp_servers(connection, project)
    state, server = _register(connection, settings, project, actor, source, entry, servers, {}, None, owner)
    if not server:
        raise ValueError("Choose an existing per-person connection with a matching endpoint and name.")
    connection.execute(text("""UPDATE mcp_inventory_entries SET state=:state,server_id=:id,binding=:binding
        WHERE project_id=:p AND source=:s AND name=:n"""),
        {**params, "state": state, "id": server["id"], "binding": server["name"]})
    return server["id"]


def enable_workstation_reads(connection, settings, project, actor, source, name, url, tools, role=None, *,
                             all_agents=False, owner=None, writes=()):
    """Review the published reads and grant a role or the current crew, preserving explicit opt-outs."""
    if all_agents == bool(role):
        # Nobody by default (review of #409): one named agent, or every agent said explicitly.
        raise ValueError("Choose one agent, or every agent explicitly.")
    connection.execute(text("SELECT pg_advisory_xact_lock(hashtext(:p))"), {"p": "mcp-sync:" + project})
    batch = next((b for b in published(project) if b.source == source), None)
    entry = next((e for e in (batch.entries if batch else []) if e.name == name), None)
    owner = owner_principal(connection, batch.owner) if batch else None
    if (not entry or entry.kind != "stdio" or entry.auth != "oauth" or entry.url != url
            or not tools or set(tools) != set(entry.runtime_tools)):
        raise ValueError("The workstation profile changed. Refresh and review its endpoint and tools.")
    if writes and set(writes) != set(entry.runtime_writes):
        raise ValueError("The workstation write profile changed. Review the published actions.")
    granted_tools = sorted(set(tools) | set(writes))
    prior = connection.execute(text("""SELECT binding FROM mcp_inventory_entries
        WHERE project_id=:p AND source=:s AND name=:n"""), {"p":project,"s":source,"n":name}).mappings().first()
    servers = mcp_registry.list_mcp_servers(connection, project)
    state, server = _register(connection, settings, project, actor, source, entry, servers, {}, prior, owner)
    if not server or state not in {"created", "linked"}:
        raise ValueError("Resolve the connection conflict before assigning an agent.")
    sid = server["id"]
    connection.execute(text("SELECT id FROM mcp_servers WHERE project_id=:p AND id=:id FOR UPDATE"),
                       {"p":project,"id":sid})
    server = mcp_registry.get_mcp_server(connection, project, sid)
    if (not server or not server["enabled"] or server["url"] != url
            or server["credential_policy"] != "per_user" or server["auth"]["type"] != "oauth"):
        raise ValueError("Enable this personal OAuth server at the reviewed endpoint first.")
    overrides = dict(server.get("tool_risk_overrides") or {})
    if (not_read_only := sorted(t for t in tools if mcp_registry.declares_not_read_only(server, t))):
        raise ValueError(f"{', '.join(not_read_only)} says it is not read-only. Review it in Tools; "
                         "it is never made a read here.")
    for tool in tools:
        if (server.get("tool_policy", {}).get(tool) in {"ask", "off"}
                or overrides.get(tool, 0) != 0 or mcp_registry.tool_quarantined(server, tool)):
            raise ValueError(f"Review the existing policy for {tool} in Tools before enabling access.")
        overrides[tool] = 0
    for tool in writes:
        overrides[tool] = max(2, overrides.get(tool, server.get("risk_tier") if server.get("risk_tier") is not None else 2))
    if not server["trusted"]:
        mcp_registry.review_mcp_server(connection, project, sid, actor=actor)
    if overrides != server.get("tool_risk_overrides"):
        mcp_registry.update_mcp_server(connection, project, sid, actor=actor, settings=settings,
                                       tool_risk_overrides=overrides)
    for tool in tools:
        if server.get("tool_policy", {}).get(tool) != "allow":
            mcp_registry.set_tool_policy(connection, project, sid, tool, "allow", actor=actor)
    assigned = {r["role_key"]: r["tools"] for r in agents.list_role_mcp(connection, project, role)
                if r["mcp_server_id"] == sid}
    if all_agents:
        roles = connection.execute(text("SELECT role_key FROM roles WHERE project_id=:p AND role_key <> 'human' "
                                        "ORDER BY role_key"), {"p": project}).scalars().all()
        excluded = seed_exclusions.excluded(connection, project, "role_skill")
        for role_key in roles:
            if agents.role_mcp_subject(role_key, server["name"]) in excluded:
                continue
            if role_key in assigned:
                # This explicit review adds only the published set shown to the administrator.
                # Only the reviewed WRITES are added (ent review should-fix 2): a read an admin
                # removed from this role stays removed; `current | granted_tools` re-added it.
                current = assigned[role_key]
                if current and writes and not set(writes).issubset(current):
                    agents.grant_mcp(connection, project, actor=actor, role_key=role_key, mcp_server_id=sid,
                                     tools=sorted(set(current) | set(writes)))
                continue
            agents.grant_mcp(connection, project, actor=actor, role_key=role_key, mcp_server_id=sid, tools=granted_tools)
    elif role not in assigned or (assigned[role] and not set(granted_tools).issubset(assigned[role])):
        allowed = sorted(set(granted_tools).union(assigned.get(role, [])))
        agents.grant_mcp(connection, project, actor=actor, role_key=role, mcp_server_id=sid, tools=allowed)
    _store(connection, project, source, entry, state, server, prior)
    return sid
