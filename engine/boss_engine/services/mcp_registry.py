"""The MCP server model: registration, editing, reachability, references and removal.

An MCP server is where a connector's tools live — a third-party account, a data source — and
BOSS reaches it over JSON-RPC. This module is the one owner of `mcp_servers`; every screen that
lists servers (Skills and MCP, Capabilities, System Configuration), the custom-step builder, the
agent loop and the chat tools read and write through it, so they cannot disagree about what a
server is, whether it is reachable, or whether it may be removed.

WHAT CHANGED, AND THE INCIDENTS BEHIND IT
-----------------------------------------
* A server could be registered and switched on or off, and nothing else. Its URL, name, tier,
  per-tool tiers and review state could not be changed without deleting it — which silently
  broke every custom step bound to it (ON DELETE SET NULL). :func:`update_mcp_server` edits in
  place and keeps the id everything points at.
* Names were not unique. A double-pressed Register made two servers with one name, and the
  agent loop namespaces tools by the server's NAME, so the second silently overwrote the first.
  Names are now unique per project, case-insensitively, in code and in the schema.
* Delete checked nothing. Authored skills kept a dangling server id and custom steps lost
  theirs. :func:`delete_mcp_server` now refuses while anything points at the server and names
  what does.
* The three servers BOSS seeds (127.0.0.1:8765/8770/8771) are not launched by the community
  compose, so on boss-1 every one refused connections — and every screen showed them as
  enabled and healthy. Reachability is now RECORDED (`reachable`, `last_checked_at`,
  `last_error`, and the last tool list) by every probe — the builder, the Capabilities screen,
  the agent loop and an explicit check — and shown with a sentence saying what to do.
* A re-seed undid the operator: `ensure_mcp_server` overwrote an edited URL and recreated a
  server the operator had deleted. Seeding now respects both (see :func:`ensure_mcp_server`);
  a deletion is remembered in seed_exclusions, the record shared with every other seed path.
* What points at a server is declared once, in :data:`MCP_REFERRERS`; a test fails when the
  schema grows a referrer that list does not name.
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from typing import Any, Callable, ContextManager, Optional
from urllib.parse import urlparse, urlsplit

from sqlalchemy import text
from sqlalchemy.engine import Connection

from .argument_binding import binding_holds
from .core import create_blocking_decision, emit_event, make_id, normalize_data_boundary
from .tool_call_audit import acting_principal, record_tool_call
from .tool_catalog import (
    HASH_VERSION,
    QUARANTINE_KEYS,
    apply_quarantine,
    carry_quarantine,
    changed_tool_decisions,
    compare_catalog,
    description_sha256,
    is_quarantined,
    review_item,
    schema_sha256,
)
from .tool_result_screen import screen_result


_MCP_COLUMNS = (
    "id, name, url, transport, risk_tier, data_boundary, enabled, description, "
    "publisher, provenance, tool_risk_overrides, created_at, updated_at, reachable, "
    "last_checked_at, last_error, tools, auth, tool_policy, auth_status, credential_policy"
)

#: How long a recorded probe is good for before a screen asks the server again. Short, because
#: an operator who has just started a server expects the next page load to see it — and long
#: enough that a builder opened twice in a row does not wait on a dead server twice.
REACHABILITY_FRESH_SECONDS = 60

#: How long one probe may take. The builder used to wait 6 seconds PER SERVER on every load.
PROBE_TIMEOUT_SECONDS = 4.0


class McpServerError(ValueError):
    """Something the operator can fix, phrased for them. The API answers 422."""


class McpServerConflict(McpServerError):
    """The name is taken. The API answers 409."""


class McpServerInUse(McpServerError):
    """Something still points at the server. The API answers 409."""


class McpUrlNotAllowed(McpServerError):
    """The MCP server URL is outside the organisation's URL allowlist (BOSSAPP-1532)."""

    retryable = False


def _org_id_for_project(connection: Optional[Connection], project_id: Optional[str]) -> Optional[str]:
    """Resolve ``org_id`` for a project (gracefully None on minimal stubs without org tables)."""
    if connection is None or not project_id:
        return None
    try:
        with connection.begin_nested():
            row = connection.execute(
                text(
                    "SELECT w.org_id FROM projects p "
                    "JOIN workspaces w ON w.id = p.workspace_id "
                    "WHERE p.id = :p"
                ),
                {"p": project_id},
            ).first()
            return str(row[0]) if row and row[0] else None
    except Exception:  # noqa: BLE001 — minimal test stubs may not define projects/workspaces
        return None


def _read_org_allowlist_row(connection: Optional[Connection], org_id: Optional[str]) -> Optional[dict[str, Any]]:
    if connection is None or not org_id:
        return None
    try:
        with connection.begin_nested():
            row = connection.execute(
                text(
                    "SELECT org_id, enabled, patterns, updated_by, updated_at "
                    "FROM org_mcp_url_allowlist WHERE org_id = :o"
                ),
                {"o": org_id},
            ).mappings().first()
            return dict(row) if row is not None else None
    except Exception:  # noqa: BLE001 — table absent on pre-migration stubs
        return None


def get_mcp_url_allowlist(connection: Connection, org_id: str) -> dict[str, Any]:
    """Return the org-level MCP server URL allowlist configuration (BOSSAPP-1532)."""
    from .mcp_auth import env_url_allowlist

    row = _read_org_allowlist_row(connection, org_id)
    env_patterns = env_url_allowlist()
    if row is None:
        return {
            "org_id": org_id,
            "enabled": bool(env_patterns),
            "patterns": list(env_patterns),
            "env_patterns": list(env_patterns),
            "updated_by": None,
            "updated_at": None,
        }
    patterns = _loads(row.get("patterns"), [])
    if not isinstance(patterns, list):
        patterns = []
    clean = [str(p) for p in patterns if isinstance(p, str)]
    return {
        "org_id": str(row["org_id"]),
        "enabled": bool(row.get("enabled", False)) or bool(clean) or bool(env_patterns),
        "patterns": clean,
        "env_patterns": list(env_patterns),
        "updated_by": row.get("updated_by"),
        "updated_at": _iso(row.get("updated_at")),
    }


def set_mcp_url_allowlist(
    connection: Connection,
    org_id: str,
    patterns: Any,
    *,
    enabled: Optional[bool] = None,
    actor: str = "operator",
) -> dict[str, Any]:
    """Store or update the org-level MCP server URL allowlist (BOSSAPP-1532)."""
    from .mcp_auth import normalize_allowlist_patterns

    if not org_id or not isinstance(org_id, str):
        raise McpServerError("org_id is required for MCP URL allowlist.")
    try:
        cleaned = normalize_allowlist_patterns(patterns)
    except ValueError as exc:
        raise McpServerError(str(exc)) from exc
    is_enabled = bool(cleaned) if enabled is None else bool(enabled)
    connection.execute(
        text(
            "INSERT INTO org_mcp_url_allowlist (org_id, enabled, patterns, updated_by, updated_at) "
            "VALUES (:o, :e, :p, :by, CURRENT_TIMESTAMP) "
            "ON CONFLICT (org_id) DO UPDATE SET "
            "enabled = EXCLUDED.enabled, patterns = EXCLUDED.patterns, "
            "updated_by = EXCLUDED.updated_by, updated_at = CURRENT_TIMESTAMP"
        ),
        {
            "o": org_id,
            "e": is_enabled,
            "p": json.dumps(cleaned),
            "by": actor,
        },
    )
    return get_mcp_url_allowlist(connection, org_id)


def mcp_allow_patterns(connection: Optional[Connection], project_id: Optional[str], *,
                       org_id: Optional[str] = None,
                       server_id: Optional[str] = None) -> list[str]:
    """The org's MCP URL allowlist patterns (BOSSAPP-1532), for the MCP client's SSRF guard
    (MCPClient(allow_patterns=…), outbound_guard): a loopback or private server the org listed
    is reachable; one it did not list is not. ``BOSS_MCP_URL_ALLOWLIST`` is read by the guard."""
    resolved_org = org_id or _org_id_for_project(connection, project_id)
    row = _read_org_allowlist_row(connection, resolved_org) if resolved_org else None
    raw = _loads(row.get("patterns"), []) if row is not None else []
    patterns = [str(p) for p in raw if isinstance(p, str)] if isinstance(raw, list) else []
    # A PRIVATE ADDRESS IS ALLOWED FOR ONE SERVER, NOT FOR ITS PROJECT: only the server being
    # called (by id) brings its own allowance; another server at the same address stays refused.
    own = private_destination_of(connection, project_id, server_id) if (
        connection is not None and project_id and server_id) else None
    return list(dict.fromkeys([*patterns, *([own] if own else [])]))


class McpPrivateAddressRefused(McpServerError):
    """The address is cloud metadata: no person and no upgrade may allow it."""


def allow_private_destination(connection: Connection, project_id: str, server_id: str,
                              url: str, *, actor: str, reason: str) -> Optional[str]:
    """Allow this server's private address (``scheme://host:port``) for the SSRF guard, with an
    audit event. None when the address is public (nothing to allow). Cloud metadata is refused."""
    from . import outbound_guard

    kind = outbound_guard.destination_kind(url)
    if kind == "metadata":
        raise McpPrivateAddressRefused(
            f"{url} is a cloud metadata address; BOSS never calls it, so it cannot be allowed.")
    if kind not in ("private", "unknown"):
        return None
    origin = outbound_guard.origin_of(url)
    connection.execute(text(
        "UPDATE mcp_servers SET allowed_private_destination = :o "
        "WHERE id = :id AND project_id = :p"), {"o": origin, "id": server_id, "p": project_id})
    emit_event(connection, project_id, "mcp.private_destination_allowed", actor, "mcp_server",
               server_id, {"destination": origin, "reason": reason})
    return origin


def _allowance(patterns: Optional[list[str]]) -> dict[str, Any]:
    """``allow_patterns=`` for :func:`probe` only when there are any (a probe stand-in in a test
    sees the call it always saw)."""
    return {"allow_patterns": patterns} if patterns else {}


def _guard_refusal(url: str, patterns: list[str]) -> Optional[str]:
    """Why the SSRF guard refuses ``url`` for a server holding ``patterns``, or None."""
    from . import outbound_guard
    from .mcp_auth import mcp_destination_allowed

    try:
        outbound_guard.check_url(url, allow=lambda u: mcp_destination_allowed(u, patterns),
                                 purpose="MCP server")
    except outbound_guard.OutboundRefused as refused:
        return str(refused)
    return None


def private_destination_of(connection: Connection, project_id: str,
                           server_id: str) -> Optional[str]:
    """The private address allowed for this enabled server, or None."""
    try:
        with connection.begin_nested():
            return connection.execute(text(
                "SELECT allowed_private_destination FROM mcp_servers "
                "WHERE id = :id AND project_id = :p AND enabled"),
                {"id": server_id, "p": project_id}).scalar()
    except Exception:  # noqa: BLE001
        return None


def clear_private_destination(connection: Connection, project_id: str, server_id: str, *,
                              actor: str, new_url: str, reason: str) -> Optional[str]:
    """The server's address changed: its allowance stays with the OLD address (audit C-03).
    Cleared, with ``mcp.private_destination_cleared`` naming the old address. Returns it."""
    from . import outbound_guard

    try:
        with connection.begin_nested():
            old = connection.execute(text(
                "SELECT allowed_private_destination FROM mcp_servers "
                "WHERE id = :id AND project_id = :p"),
                {"id": server_id, "p": project_id}).scalar()
    except Exception:  # noqa: BLE001 — a stub without the column holds no allowance
        return None
    if not old or outbound_guard.origin_of(new_url) == old:
        return None
    connection.execute(text(
        "UPDATE mcp_servers SET allowed_private_destination = NULL "
        "WHERE id = :id AND project_id = :p"), {"id": server_id, "p": project_id})
    emit_event(connection, project_id, "mcp.private_destination_cleared", actor, "mcp_server",
               server_id, {"old_destination": old,
                           "new_destination": outbound_guard.origin_of(new_url),
                           "reason": reason})
    return str(old)


#: system_state key: the one-time upgrade that kept existing private MCP servers working.
UPGRADE_KEY = "mcp.private_destinations.upgrade_v1"


def allow_existing_private_servers(engine: Any) -> dict[str, Any]:
    """ONCE PER INSTALL, at the first boot with the SSRF guard (audit C-03): every enabled HTTP
    MCP server ALREADY registered on a loopback/private address gets that address allowed, with
    an audit event each — so an upgrade does not silently cut off a working server (a LAN
    Grafana at host.docker.internal, a personal bridge on 127.0.0.1). Never a metadata address;
    never BOSS's own built-ins (always allowed). A server added after this ran is NOT allowed
    by it: a person allows it in Skills & MCP. Returns the record kept in system_state."""
    from datetime import datetime, timezone

    from ..db import begin
    from .mcp_auth import internal_mcp_host_problem

    with begin(engine) as connection:
        claimed = connection.execute(text(
            "INSERT INTO system_state (key, value, updated_at) VALUES (:k, CAST(:v AS JSONB), now()) "
            "ON CONFLICT (key) DO NOTHING RETURNING key"),
            {"k": UPGRADE_KEY, "v": json.dumps({"running": True})}).scalar()
        if not claimed:
            done = connection.execute(text("SELECT value FROM system_state WHERE key = :k"),
                                      {"k": UPGRADE_KEY}).scalar()
            return {**(_loads(done, {}) or {}), "ran_now": False}
        rows = connection.execute(text(
            "SELECT id, project_id, name, url, transport FROM mcp_servers "
            "WHERE enabled AND allowed_private_destination IS NULL ORDER BY created_at")).mappings().all()
        allowed: list[dict[str, Any]] = []
        refused: list[dict[str, Any]] = []
        for row in rows:
            url = str(row["url"] or "")
            if str(row["transport"] or "") == "stdio" or url.startswith("stdio://") or \
                    internal_mcp_host_problem(url) is not None:
                continue
            try:
                origin = allow_private_destination(
                    connection, row["project_id"], row["id"], url, actor="boss-upgrade",
                    reason="registered before the SSRF guard (security audit C-03); kept working "
                           "on upgrade")
            except McpPrivateAddressRefused:
                refused.append({"project_id": row["project_id"], "server_id": row["id"],
                                "name": row["name"]})
                emit_event(connection, row["project_id"], "mcp.private_destination_refused",
                           "boss-upgrade", "mcp_server", row["id"],
                           {"reason": "cloud metadata address; never allowed"})
                continue
            if origin:
                allowed.append({"project_id": row["project_id"], "server_id": row["id"],
                                "name": row["name"], "destination": origin})
        record = {"ran_at": datetime.now(timezone.utc).isoformat(), "allowed": allowed,
                  "refused_metadata": refused}
        connection.execute(text(
            "UPDATE system_state SET value = CAST(:v AS JSONB), updated_at = now() WHERE key = :k"),
            {"k": UPGRADE_KEY, "v": json.dumps(record)})
    return {**record, "ran_now": True}


def upgrade_notice(connection: Connection, project_id: str) -> Optional[dict[str, Any]]:
    """For Skills & MCP: how many of THIS project's servers the upgrade allowed, or None."""
    try:
        with connection.begin_nested():
            value = connection.execute(text("SELECT value FROM system_state WHERE key = :k"),
                                       {"k": UPGRADE_KEY}).scalar()
    except Exception:  # noqa: BLE001
        return None
    record = _loads(value, {}) or {}
    mine = [a for a in record.get("allowed") or [] if a.get("project_id") == project_id]
    if not mine:
        return None
    return {"count": len(mine), "at": record.get("ran_at"),
            "servers": [{"server_id": a["server_id"], "name": a["name"],
                         "destination": a["destination"]} for a in mine]}


def enforce_mcp_url_allowlist(
    connection: Optional[Connection],
    project_id: Optional[str],
    url: str,
    *,
    org_id: Optional[str] = None,
    transport: str = "http",
    settings: Any = None,
) -> None:
    """Refuse any HTTP(S) MCP server URL outside the org's URL allowlist (BOSSAPP-1532).

    Enforced at BOTH registration/update AND call/dispatch time. When no allowlist is
    configured (disabled + empty patterns + no ``BOSS_MCP_URL_ALLOWLIST`` env), existing
    installations stay backwards compatible; once enabled or populated, every URL must
    match at least one allowlist entry (empty patterns with ``enabled=True`` denies all).
    """
    from .mcp_auth import env_url_allowlist, url_matches_allowlist

    if str(transport or "").strip().lower() == "stdio" or str(url or "").startswith("stdio://"):
        return
    resolved_org = org_id or _org_id_for_project(connection, project_id)
    row = _read_org_allowlist_row(connection, resolved_org) if resolved_org else None
    env_patterns = env_url_allowlist()

    db_enabled = bool(row.get("enabled", False)) if row is not None else False
    db_patterns_raw = _loads(row.get("patterns"), []) if row is not None else []
    db_patterns = (
        [str(p) for p in db_patterns_raw if isinstance(p, str)]
        if isinstance(db_patterns_raw, list)
        else []
    )
    active = db_enabled or bool(db_patterns) or bool(env_patterns)
    if not active:
        return

    # Combine org patterns + env patterns (when DB explicitly enabled with empty patterns and no env,
    # combined is [] -> fail closed!).
    combined = list(dict.fromkeys([*db_patterns, *env_patterns]))
    if not url_matches_allowlist(url, combined):
        scope_label = f"organisation '{resolved_org}'" if resolved_org else "this installation"
        raise McpUrlNotAllowed(
            f"MCP server URL '{url}' is not permitted by {scope_label}'s MCP URL allowlist."
        )


def _validated_risk(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0 or value > 3:
        raise McpServerError("risk_tier must be an integer between 0 and 3")
    return value


def _validated_overrides(value: Optional[dict[str, int]]) -> dict[str, int]:
    overrides = value or {}
    if not isinstance(overrides, dict) or any(
        not isinstance(name, str)
        or not name.strip()
        or isinstance(risk, bool)
        or not isinstance(risk, int)
        or risk < 0
        or risk > 3
        for name, risk in overrides.items()
    ):
        raise McpServerError("tool risk overrides must map tool names to integers 0-3")
    return {name.strip(): risk for name, risk in overrides.items()}


def _validated_server_identity(name: str, url: str, transport: str) -> None:
    if not isinstance(name, str) or not name.strip():
        raise McpServerError("MCP server name must be a non-empty string")
    if not isinstance(transport, str) or not transport.strip():
        raise McpServerError("MCP transport must be a non-empty string")
    if transport.strip() == "stdio" or (isinstance(url, str) and url.startswith("stdio://")):
        # A STDIO SERVER (BOSSAPP-850): its address names an operator's launch template; the
        # supervisor bridges it to HTTP at call time (mcp_stdio_supervisor). That the template
        # exists in the server's own project is checked by _validated_stdio_target.
        from .mcp_stdio_templates import parse_stdio_url

        if transport.strip() != "stdio":
            raise McpServerError("a stdio:// URL needs transport 'stdio'")
        if parse_stdio_url(url) is None:
            raise McpServerError(
                "a stdio server's URL is stdio://<project_id>/<template name>")
        return
    parsed = urlparse(url) if isinstance(url, str) else None
    if parsed is None or parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise McpServerError(
            "MCP server url must be an absolute HTTP(S) URL, e.g. http://web-intel:8770/mcp")


def _refuse_internal_host(url: str) -> None:
    """A person's server never sits at BOSS's own tool hosts (mcp_auth.internal_mcp_host_problem):
    BOSS presents its mcp-tools service token there."""
    from .mcp_auth import internal_mcp_host_problem

    problem = internal_mcp_host_problem(url)
    if problem:
        raise McpServerError(problem)


def _unclaimed_seed(provenance: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """Only BOSS's seed may write a built-in's provenance (mcp_auth.SEEDED_SOURCES): it is what
    binds BOSS's service token to a row (mcp_auth.seeded_row_headers). Any other caller's claim
    of it — an imported bundle, a request body — is kept for the record, never as the source."""
    from .mcp_auth import SEEDED_SOURCES

    if not provenance or str(provenance.get("source") or "") not in SEEDED_SOURCES:
        return provenance
    kept = {k: v for k, v in provenance.items() if k not in ("source", "seeded_url")}
    return {**kept, "source": "claimed", "claimed_source": provenance.get("source")}


def _validated_stdio_target(connection: Connection, project_id: str, url: str,
                            transport: str) -> None:
    """A stdio server's address must name a template of its OWN project (BOSSAPP-850)."""
    if str(transport or "").strip() != "stdio":
        return
    from .mcp_stdio_templates import StdioTemplateError, require_template_for_url

    try:
        require_template_for_url(connection, project_id, url)
    except StdioTemplateError as error:
        raise McpServerError(str(error)) from error


def _loads(value: Any, fallback: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return fallback
    return value if value is not None else fallback


def _iso(value: Any) -> Any:
    return value.isoformat() if hasattr(value, "isoformat") else value


def _row(r) -> dict[str, Any]:
    """One server as every screen sees it. Columns beyond the identifying ones are optional, so a
    row read by an older or narrower SELECT still renders rather than raising KeyError."""
    keys = set(r.keys()) if hasattr(r, "keys") else set()

    def col(name: str, default: Any = None) -> Any:
        return r[name] if (not keys or name in keys) else default

    tools = _loads(col("tools"), [])
    reachable = col("reachable")
    item = {
        "id": r["id"],
        "name": r["name"],
        "url": r["url"],
        "transport": col("transport", "http"),
        "risk_tier": int(r["risk_tier"]),
        "data_boundary": col("data_boundary", "internal"),
        "enabled": bool(col("enabled", True)),
        "description": col("description"),
        "publisher": _loads(col("publisher"), {}) or {},
        "provenance": _loads(col("provenance"), {}) or {},
        "tool_risk_overrides": _loads(col("tool_risk_overrides"), {}) or {},
        "created_at": _iso(col("created_at")),
        "updated_at": _iso(col("updated_at")),
        # None = never checked. Kept distinct from False: "we have not looked" and "we looked
        # and it was not there" call for different sentences.
        "reachable": None if reachable is None else bool(reachable),
        "last_checked_at": _iso(col("last_checked_at")),
        "last_error": col("last_error"),
        "tools": tools if isinstance(tools, list) else [],
        # HOW BOSS SIGNS IN TO IT, without the secret: the kind, the header and whether one is
        # set (with its last four, which tell two tokens apart and are not one). The secret
        # itself lives in the secret store and is resolved to a header only at call time
        # (:func:`auth_headers`). Never the ref id either: a list response names nothing a
        # reader could resolve.
        "auth": public_auth(_loads(col("auth"), {}) or {}),
        # {tool: allow|ask|off} as the operator set it; :func:`tool_policy` applies defaults.
        "tool_policy": _loads(col("tool_policy"), {}) or {},
        # WHOSE CREDENTIAL a call carries (BOSSAPP-847, connection_credentials) and, for an OAuth
        # server, whether its shared sign-in works (BOSSAPP-846): connected | needs_reauth |
        # not_connected. None for a server that does not sign in with OAuth.
        "credential_policy": col("credential_policy", "shared") or "shared",
        "auth_status": None,
    }
    if item["auth"]["type"] == "oauth":
        item["auth_status"] = col("auth_status") or "not_connected"
    # The same answer the agent loop, the catalogue and resolve_risk get (reviewed), so a badge
    # cannot say "unreviewed" about a server the runtime treats as reviewed.
    item["trusted"] = reviewed(item)
    item["status_note"] = status_note(item)
    return item


def _companion_access(server, name):
    return next((t.get("x-boss-access") for t in server.get("tools") or []
                 if isinstance(t, dict) and t.get("name") == name), None)


def tool_tier(server: dict[str, Any], tool_name: str, declared: Any = None) -> int:
    """The tier a server declares for one of its tools: the per-tool override, else the server's
    blanket tier, else the approval floor.

    THE ONE PLACE THIS RULE LIVES. A step bound straight to the tool (resolve_risk), an authored
    mcp_tool skill (skill_catalogue), the builder's picker and the chat's server list all read
    it here, so the same tool cannot be tier 0 on one screen and tier 2 on another.
    `server["risk_tier"] or FLOOR` would be wrong — tier 0 is falsy, and every read-only server
    would be promoted to the floor.

    `declared` is what the TOOL says about itself (an MCP annotation). It may raise the tier and
    never lower it: the agent loop used to let it replace the operator's blanket tier, so a
    server could mark its own tools tier 0 and walk past an approval the operator had set.
    An operator's per-tool override is the one thing that may go lower than the blanket tier.
    """
    from .workflow_capabilities import MANUAL_APPROVAL_RISK_FLOOR

    def _tier(value: Any) -> Optional[int]:
        if value is None or isinstance(value, bool):
            return None
        try:
            return max(0, min(int(value), 3))
        except (TypeError, ValueError):
            return None

    access = _companion_access(server, tool_name)
    floor = 2 if access in ("write", "catalog") else 0
    overrides = _loads(server.get("tool_risk_overrides"), {}) or {}
    chosen = _tier(overrides.get(tool_name)) if isinstance(overrides, dict) else None
    if chosen is not None:
        return max(floor, chosen)
    blanket = _tier(server.get("risk_tier"))
    base = MANUAL_APPROVAL_RISK_FLOOR if blanket is None else blanket
    claimed = _tier(declared)
    return max(base, floor, claimed or 0)


# --------------------------------------------------------------------------- #
# Auth: how BOSS signs in to a server (skills-mcp spec E2)                       #
# --------------------------------------------------------------------------- #

#: The kinds of sign-in a server may need. `oauth` is the MCP authorization spec (BOSSAPP-846,
#: services/mcp_oauth.py): a person signs in once in a browser, and the tokens live in the vault.
AUTH_TYPES = ("none", "bearer", "header", "oauth")

#: What an OAuth server's `auth.oauth` may say that a screen may see (never a token or a secret).
_PUBLIC_OAUTH_KEYS = ("authorization_server", "client_id", "client_source", "scope", "resource")

#: Header names a server may NOT be given through `auth`: BOSS sets these itself.
_RESERVED_HEADERS = {"accept", "content-type", "mcp-session-id", "mcp-protocol-version",
                     "content-length", "host"}


def public_auth(auth: dict[str, Any]) -> dict[str, Any]:
    """The auth a screen may see: kind, header, and WHETHER a secret is set — never any part of
    it (no last four, prefix, hash or length: v1.5.3, a short token's last four is most of it)."""
    kind = str(auth.get("type") or "none")
    out = {
        "type": kind if kind in AUTH_TYPES else "none",
        "header_name": auth.get("header_name") or None,
        "set": bool(auth.get("secret_ref_id")),
        "headers": {str(k): str(v) for k, v in (auth.get("headers") or {}).items()},
    }
    if kind == "oauth":
        # For OAuth, `set` says a CLIENT SECRET is stored (a confidential client); the sign-in
        # itself is the server's `auth_status` and its credentials (connection_credentials).
        oauth = auth.get("oauth") if isinstance(auth.get("oauth"), dict) else {}
        out["oauth"] = {k: oauth.get(k) for k in _PUBLIC_OAUTH_KEYS if oauth.get(k)}
    return out


def _validated_auth(auth: Optional[dict[str, Any]]) -> dict[str, Any]:
    """{type, header_name?, secret?, headers?} → a checked copy. The secret is kept only long
    enough to be written to the store by :func:`_stored_auth`."""
    if auth is None:
        return {"type": "none"}
    if not isinstance(auth, dict):
        raise McpServerError("auth must be {type: none | bearer | header | oauth, ...}.")
    kind = str(auth.get("type") or "none").strip().lower()
    if kind not in AUTH_TYPES:
        raise McpServerError("auth type must be none, bearer, header or oauth.")
    out: dict[str, Any] = {"type": kind}
    if kind == "oauth":
        # A client typed in the console, for an authorization server that does not register
        # clients itself (no RFC 7591 endpoint). Its secret, if any, is `secret` below and goes
        # to the secret store like a bearer token. Everything else is discovered at sign-in.
        given = auth.get("oauth") if isinstance(auth.get("oauth"), dict) else {}
        oauth: dict[str, Any] = {}
        client_id = str(given.get("client_id") or auth.get("client_id") or "").strip()
        if client_id:
            if len(client_id) > 255 or any(ch.isspace() for ch in client_id):
                raise McpServerError("the OAuth client id must be one word, at most 255 characters.")
            oauth["client_id"] = client_id
            oauth["client_source"] = "manual"
        scope = str(given.get("scope") or auth.get("scope") or "").strip()
        if scope:
            if len(scope) > 1000:
                raise McpServerError("the OAuth scope is too long.")
            oauth["scope"] = scope
        out["oauth"] = oauth
        if auth.get("client_secret") is not None and auth.get("secret") is None:
            auth = {**auth, "secret": auth.get("client_secret")}
    if kind == "header":
        name = str(auth.get("header_name") or "").strip()
        if not name or not re.fullmatch(r"[A-Za-z0-9-]{1,64}", name) \
                or name.lower() in _RESERVED_HEADERS:
            raise McpServerError("a header sign-in needs a header name, e.g. X-API-Key.")
        out["header_name"] = name
    secret = auth.get("secret")
    if secret is not None and not isinstance(secret, str):
        raise McpServerError("the token must be text.")
    if isinstance(secret, str) and secret.strip():
        if kind == "none":
            raise McpServerError("choose Bearer token or Header to give the server a token.")
        out["secret"] = secret.strip()
    static = auth.get("headers") or {}
    if not isinstance(static, dict):
        raise McpServerError("headers must map a header name to a value.")
    clean: dict[str, str] = {}
    for key, value in static.items():
        name = str(key or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9-]{1,64}", name) or name.lower() in _RESERVED_HEADERS \
                or name.lower() == "authorization":
            raise McpServerError(f"header {name!r} cannot be set on an MCP server.")
        clean[name] = str(value or "")[:200]
    if clean:
        out["headers"] = clean
    return out


def _stored_auth(connection: Connection, settings: Any, project_id: str, name: str,
                 auth: dict[str, Any], *, actor: str,
                 keep: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """What goes in the `auth` column: the secret written THROUGH to the store and replaced by
    its reference and last four. `keep` is the current column, so an edit that does not retype
    the token keeps the one already stored (the same courtesy the email form gives)."""
    stored = {k: v for k, v in auth.items() if k != "secret"}
    secret = auth.get("secret")
    if stored.get("type") == "oauth":
        # WHAT SIGN-IN DISCOVERED IS KEPT across an edit (mcp_oauth writes it): the authorization
        # server, its endpoints and the client it registered. A client typed now replaces a
        # registered one; a URL change re-discovers at the next sign-in (mcp_oauth.prepare).
        kept = (keep or {}).get("oauth") if (keep or {}).get("type") == "oauth" else None
        typed = stored.get("oauth") or {}
        merged = dict(kept or {})
        if typed.get("client_id") and typed.get("client_id") != merged.get("client_id"):
            for key in ("client_id", "client_source", "client_redirect_uri",
                        "token_endpoint_auth_method"):
                merged.pop(key, None)
        merged.update(typed)
        stored["oauth"] = merged
    if secret:
        from .secret_backends import default_secret_backend
        from .secrets_service import put_secret

        settings = settings if settings is not None else _settings_now()
        written = put_secret(connection, settings, project_id=project_id,
                             name=f"mcp_{name}_token", value=secret, secret_kind="api_token",
                             backend=default_secret_backend(settings), actor=actor)
        stored["secret_ref_id"] = written["secret_ref_id"]
    elif keep and keep.get("secret_ref_id") and stored["type"] != "none":
        stored["secret_ref_id"] = keep["secret_ref_id"]
    return stored


def _settings_now() -> Any:
    from ..config import get_settings

    return get_settings()


def _raw_auth(connection: Connection, project_id: str, server_id: str) -> dict[str, Any]:
    try:
        found = connection.execute(
            text("SELECT auth FROM mcp_servers WHERE id = :id AND project_id = :p"),
            {"id": server_id, "p": project_id}).scalar()
    except Exception:  # noqa: BLE001 — an install that predates the column has no auth
        return {}
    return _loads(found, {}) or {}


def headers_for_auth(connection: Connection, settings: Any, auth: dict[str, Any]
                     ) -> dict[str, str]:
    """The request headers one stored auth means, the secret resolved from the store NOW."""
    headers = {str(k): str(v) for k, v in (auth.get("headers") or {}).items()}
    kind = str(auth.get("type") or "none")
    ref = str(auth.get("secret_ref_id") or "")
    if kind in ("none", "oauth") or not ref:
        # An OAuth server's stored secret is its CLIENT secret, sent only to its token endpoint;
        # the call's bearer token is a vault credential (connection_credentials.headers_for).
        return headers
    from .secret_backends import resolve_secret_ref

    secret = resolve_secret_ref(connection, ref, settings if settings is not None
                                else _settings_now())
    if kind == "bearer":
        headers["Authorization"] = f"Bearer {secret}"
    elif kind == "header" and auth.get("header_name"):
        headers[str(auth["header_name"])] = secret
    return headers


#: What `auth_status` an OAuth server may have (BOSSAPP-846). None: not an OAuth server.
AUTH_STATUSES = ("connected", "needs_reauth", "not_connected")


def set_auth_status(connection: Connection, server_id: Optional[str],
                    status: Optional[str]) -> None:
    """Whether an OAuth server's SHARED sign-in works (connection_credentials keeps it true)."""
    if not server_id:
        return
    if status is not None and status not in AUTH_STATUSES:
        raise McpServerError(f"auth status must be one of {', '.join(AUTH_STATUSES)}.")
    connection.execute(text("UPDATE mcp_servers SET auth_status = :s, updated_at = now() "
                            "WHERE id = :id"), {"s": status, "id": server_id})


def set_credential_policy(connection: Connection, project_id: str, server_id: str,
                          policy: str) -> bool:
    """Write a server's credential policy (checked by connection_credentials.set_policy)."""
    return bool(connection.execute(text(
        "UPDATE mcp_servers SET credential_policy = :c, updated_at = now() "
        "WHERE id = :id AND project_id = :p RETURNING id"),
        {"c": policy, "id": server_id, "p": project_id}).scalar())


def save_oauth_config(connection: Connection, project_id: str, server_id: str,
                      oauth: dict[str, Any], *,
                      secret_ref: Optional[dict[str, Any]] = None) -> None:
    """Keep what an OAuth sign-in discovered and registered (mcp_oauth.prepare) on the server's
    auth: endpoints, the client id, and — through the secret store — a client secret's ref.
    Never a token: those are vault items."""
    patch: dict[str, Any] = {"oauth": oauth}
    if secret_ref is not None:
        patch.update(secret_ref)
    connection.execute(text(
        "UPDATE mcp_servers SET auth = (COALESCE(auth, '{}'::jsonb) - 'last4') "
        "|| CAST(:patch AS JSONB), "
        "auth_status = COALESCE(auth_status, 'not_connected'), updated_at = now() "
        "WHERE id = :id AND project_id = :p AND auth->>'type' = 'oauth'"),
        {"patch": json.dumps(patch), "id": server_id, "p": project_id})


def auth_headers(connection: Connection, settings: Any, project_id: str,
                 server: dict[str, Any], tool_name: Optional[str] = None, *, principal: Any = None,
                 rejected: Optional[dict[str, str]] = None) -> dict[str, str]:
    """The headers a call to `server` carries. Empty for a server that needs no sign-in.

    WHOSE CREDENTIAL (BOSSAPP-847): the server's `credential_policy` decides between its shared
    sign-in, the acting person's own and the calling agent's own, resolved against the RUN'S
    principal (`principal`, else the identity context this code runs under) by
    connection_credentials.headers_for. A shared, non-OAuth server is exactly what it was.

    A token that cannot be resolved raises: calling a server that needs one without it gets a
    401 that reads like the server's fault."""
    from .connection_credentials import headers_for

    raw = _raw_auth(connection, project_id, str(server.get("id") or ""))
    # `rejected`: the headers a call just carried that the server answered 401 to. An OAuth
    # credential's token in them is refreshed now, once (vault.connection_token).
    stale = None
    if rejected:
        sent = next((v for k, v in rejected.items() if k.lower() == "authorization"), "")
        stale = sent[7:].strip() if sent.lower().startswith("bearer ") else None
    headers = headers_for(connection, settings, project_id, server, raw, principal=principal,
                          rejected=stale, tool_name=tool_name)
    # BOSS's OWN SIGN-IN to its built-in tool servers, for a row BOSS seeded and only that row
    # (R5-2): never because a URL looks like mcp-tools. mcp_auth.seeded_row_headers decides.
    from .mcp_auth import seeded_row_headers

    headers = seeded_row_headers(server, headers)
    # THE HEADER POLICY (BOSSAPP-873): secret static headers, and an allowlist that strips any
    # other extra header. Every road's headers come from here, so every road obeys it. A server
    # with no policy ({}) sends exactly what it sent before.
    from . import mcp_headers_policy as hp

    policy = hp.read(connection, project_id, str(server.get("id") or ""))
    if not policy:
        return headers
    sign_in = {"authorization", "x-boss-mcp-token"}
    if raw.get("header_name"):
        sign_in.add(str(raw["header_name"]).lower())
    return hp.apply(connection, settings if settings is not None else _settings_now(), policy,
                    headers, sign_in=sign_in)


# --------------------------------------------------------------------------- #
# Tool policy: Allow / Ask / Off per tool (skills-mcp spec E7)                    #
# --------------------------------------------------------------------------- #

POLICIES = ("allow", "ask", "off")


class PolicyBelowFloor(McpServerError):
    """A tool that changes the world was set to run without asking. The API answers 409."""


def policy_floor(tier: int) -> Optional[str]:
    """The least a tool of this tier may be set to: tier >= 2 always asks a person."""
    return "ask" if int(tier) >= 2 else None


def default_policy(tier: int) -> str:
    """Reads run (0-1), writes ask (2), the irreversible start off (3)."""
    tier = int(tier)
    return "allow" if tier <= 1 else ("ask" if tier == 2 else "off")


def effective_policy(tier: int, chosen: Optional[str]) -> str:
    """What the runtime does: the operator's choice, never below the floor; else the default."""
    policy = chosen if chosen in POLICIES else default_policy(tier)
    if policy == "allow" and policy_floor(tier) == "ask":
        return "ask"
    return policy


class ToolQuarantined(PolicyBelowFloor):
    """Allow was chosen for a tool whose definition changed and waits for review (BOSSAPP-818).
    A PolicyBelowFloor, so every surface that answers that one 409 answers this one too."""


def checked_policy(tier: int, policy: str, *, quarantined: bool = False) -> str:
    """A policy an operator may set on a tool of this tier, or PolicyBelowFloor.

    A QUARANTINED tool (its schema or description changed since a person last accepted it) may
    not be set to Allow either: the quarantine is lifted only by approving the "Tool changed"
    decision, never by flipping the policy back."""
    if policy not in POLICIES:
        raise McpServerError("policy must be allow, ask or off.")
    if policy == "allow" and policy_floor(tier) == "ask":
        raise PolicyBelowFloor(
            "this tool changes the world, so it always asks a person; choose Ask or Off.")
    if policy == "allow" and quarantined:
        raise ToolQuarantined(
            "this tool's definition changed and waits for review, so it asks a person until the "
            "\"Tool changed\" decision is approved; choose Ask or Off, or answer that decision.")
    return policy


def tool_quarantined(server: dict[str, Any], tool_name: str) -> bool:
    """Whether the server's stored entry for this tool carries an open quarantine."""
    return any(isinstance(t, dict) and t.get("name") == tool_name and is_quarantined(t)
               for t in server.get("tools") or [])


def tool_policy(server: dict[str, Any], tool_name: str, declared: Any = None, *,
                connection: Any = None, project_id: Optional[str] = None,
                arguments: Any = None, role_key: Optional[str] = None) -> str:
    """The effective policy of one MCP tool on one server.

    THE ONE STATEMENT every road reads (call_tool_with_receipt, call_tool_unattended, the agent
    loop's offer, code_task_mcp, the Kit, the MCP gateway's tool_policy_verdict), so a
    QUARANTINED tool answers Ask here whatever its stored policy says (BOSSAPP-818): a tool set
    to Allow whose definition changed under it must not keep running unattended. Off stays Off.

    With a ``connection``, an active always-allow row for this tool (BOSSAPP-817) turns Ask into
    Allow. Off, the tier floor, a quarantine, a stale schema pin, and a row that does not match
    these arguments stay as they were.
    """
    if _companion_access(server, tool_name) == "catalog":
        return "off"
    chosen = (server.get("tool_policy") or {}).get(tool_name)
    if chosen is None:
        # A SERVER BOSS REVIEWED FROM ITS ANNOTATIONS (vigil/read_review.py) vouched only for the
        # reads it declared: any tool it has not decided yet (one that appeared live before the
        # next sync) waits for a person.
        from ..vigil.read_review import auto_reviewed_server

        if auto_reviewed_server(server):
            chosen = "ask"
    tier = tool_tier(server, tool_name, declared)
    policy = effective_policy(tier, chosen)
    if policy == "allow" and tool_quarantined(server, tool_name):
        return "ask"
    if (connection is not None and policy == "ask" and policy_floor(tier) != "ask"
            and not tool_quarantined(server, tool_name)
            and _always_allow_matches(connection, server, tool_name,
                                      project_id=project_id, arguments=arguments,
                                      role_key=role_key)):
        return "allow"
    return policy


def _schema_pin(server: dict[str, Any], tool_name: str) -> Optional[str]:
    for tool in server.get("tools") or []:
        if not isinstance(tool, dict) or tool.get("name") != tool_name:
            continue
        stored = tool.get("schema_sha256")
        if isinstance(stored, str) and stored:
            return stored
        schema = tool.get("inputSchema")
        if schema is None or isinstance(schema, dict):
            from .tool_catalog import schema_sha256

            return schema_sha256(schema if isinstance(schema, dict) else None)
    return None


def _always_allow_matches(connection: Any, server: dict[str, Any], tool_name: str, *,
                          project_id: Optional[str], arguments: Any,
                          role_key: Optional[str]) -> bool:
    """True when an active always-allow rule covers this call. A read that fails stays Ask."""
    from .tool_policy_engine import PolicyContext, load_rules, rule_matches

    project = project_id or (str(server["project_id"]) if server.get("project_id") else None)
    if not project:
        return False
    current = _schema_pin(server, tool_name)
    ctx = PolicyContext(
        server=str(server.get("name") or server.get("id") or ""),
        tool=str(tool_name or ""),
        arguments=dict(arguments) if isinstance(arguments, dict) else {},
        project=project, role=role_key or None,
        server_id=str(server["id"]) if server.get("id") else None,
        schema_sha256=current, base="ask")
    try:
        rules = load_rules(connection, project)
    except Exception:  # noqa: BLE001 — no readable row, so the stored Ask stands
        return False
    for rule in rules:
        if rule.get("source") != "decision" or rule.get("effect") != "allow":
            continue
        pin = rule.get("schema_sha256")
        if pin and pin != current:
            continue
        if rule_matches(rule, ctx):
            return True
    return False


def set_tool_policy(connection: Connection, project_id: str, server_id: str, tool_name: str,
                    policy: str, *, actor: str) -> dict[str, Any]:
    """Allow / Ask / Off for one tool of one server. Refuses Allow below the floor."""
    server = get_mcp_server(connection, project_id, server_id)
    if server is None:
        raise McpServerError("MCP server not found.")
    tool = str(tool_name or "").strip()
    if not tool:
        raise McpServerError("tool is required.")
    declared = next((t.get("annotations", {}).get("risk_tier") for t in server["tools"]
                     if t.get("name") == tool and isinstance(t.get("annotations"), dict)), None)
    checked_policy(tool_tier(server, tool, declared), policy,
                   quarantined=tool_quarantined(server, tool))
    current = dict(server.get("tool_policy") or {})
    current[tool] = policy
    connection.execute(
        text("UPDATE mcp_servers SET tool_policy = CAST(:tp AS JSONB), updated_at = now() "
             "WHERE id = :id AND project_id = :p"),
        {"tp": json.dumps(current), "id": server_id, "p": project_id})
    emit_event(connection, project_id, "mcp.tool_policy_set", actor, "mcp_server", server_id,
               {"tool": tool, "policy": policy})
    return get_mcp_server(connection, project_id, server_id)  # type: ignore[return-value]


def set_tool_policies(connection: Connection, project_id: str, server_id: str,
                      policies: dict[str, str], *, actor: str) -> None:
    """Replace a server's whole policy map (the Kit turning an ability off or back on). The
    floor still holds: the runtime reads it through :func:`effective_policy`."""
    clean = {str(k): v for k, v in (policies or {}).items() if v in POLICIES}
    connection.execute(
        text("UPDATE mcp_servers SET tool_policy = CAST(:tp AS JSONB), updated_at = now() "
             "WHERE id = :id AND project_id = :p"),
        {"tp": json.dumps(clean), "id": server_id, "p": project_id})
    emit_event(connection, project_id, "mcp.tool_policy_set", actor, "mcp_server", server_id,
               {"policies": clean})


def write_review_state(connection: Connection, project_id: str, server_id: str, *,
                       tool_policy: dict[str, str], tool_risk_overrides: dict[str, int],
                       provenance: dict[str, Any]) -> None:
    """Store a server's per-tool policy, tier overrides and review record together — the
    annotation review's one write (vigil/read_review.py), which audits it itself."""
    connection.execute(
        text("UPDATE mcp_servers SET tool_policy = CAST(:tp AS JSONB), "
             "tool_risk_overrides = CAST(:o AS JSONB), provenance = CAST(:prov AS JSONB), "
             "updated_at = now() WHERE id = :id AND project_id = :p"),
        {"tp": json.dumps({k: v for k, v in tool_policy.items() if v in POLICIES}),
         "o": json.dumps(_validated_overrides(tool_risk_overrides) or {}),
         "prov": json.dumps(provenance), "id": server_id, "p": project_id})


def set_seeded_auth(connection: Connection, project_id: str, server_id: str,
                    auth: dict[str, Any], *, actor: str) -> None:
    """Give a server BOSS seeded a sign-in that a CONNECTION decides (web-intel's search key,
    from Skills & MCP › Web search) — by reference, never a value.

    Not :func:`update_mcp_server`: that is a person editing the server, which takes a built-in
    over (provenance "builtin_edited") and stops the release refreshing it. Configuring a search
    key is not taking the server over."""
    stored = {k: v for k, v in (auth or {}).items()
              if k in ("type", "header_name", "secret_ref_id", "headers")}
    connection.execute(
        text("UPDATE mcp_servers SET auth = CAST(:a AS JSONB), updated_at = now() "
             "WHERE id = :id AND project_id = :p"),
        {"a": json.dumps(stored), "id": server_id, "p": project_id})
    emit_event(connection, project_id, "mcp.server_auth_set", actor, "mcp_server", server_id,
               {"type": stored.get("type"), "set": bool(stored.get("secret_ref_id"))})


def migrate_seeded_server(connection: Connection, project_id: str, server_id: str, *,
                          url: str, risk_tier: int, description: Optional[str],
                          provenance: dict[str, Any]) -> None:
    """Move a server the release seeded (and no person touched) to the release's current
    address and tier (bootstrap.migrate_builtin_mcp_servers). The recorded reachability
    described the old address, so it is forgotten."""
    _validated_server_identity("seeded", url, "http")
    # Moved to another address: an allowance for the old one does not follow (audit C-03).
    clear_private_destination(connection, project_id, server_id, actor="bootstrap", new_url=url,
                              reason="the release moved its seeded server")
    connection.execute(
        text("UPDATE mcp_servers SET url = :url, risk_tier = :risk, description = :d, "
             "provenance = CAST(:prov AS JSONB), reachable = NULL, last_checked_at = NULL, "
             "last_error = NULL, updated_at = now() WHERE id = :id AND project_id = :p"),
        {"url": url, "risk": _validated_risk(risk_tier), "d": description,
         "prov": json.dumps(provenance), "id": server_id, "p": project_id})


class McpToolOff(McpServerError):
    """A tool the operator turned off was called anyway. Not retryable: only a person lifts it."""

    retryable = False


class McpToolDenied(McpToolOff):
    """A tool-policy rule (BOSSAPP-815) denied this call: a deny rule, or a rate limit whose
    window is spent. An McpToolOff, so every road that answers Off answers this the same way."""


class McpToolRateLimited(McpToolDenied):
    """A rate-limit rule's window is spent (BOSSAPP-868). An McpToolDenied, so every road that
    answers a denial answers this the same way; ``refusal`` is the structured part a caller backs
    off by: {code: rate_limited, rule_id, server, tool, max_calls, window_seconds, bucket,
    bucket_key, retry_after_seconds}."""

    def __init__(self, message: str, refusal: Optional[dict[str, Any]] = None):
        super().__init__(message)
        self.refusal = dict(refusal or {})
        self.retry_after_seconds = self.refusal.get("retry_after_seconds")


class McpArgumentsChanged(McpServerError):
    """The arguments are not the call a person approved. Not retryable."""

    retryable = False


def review_mcp_server(connection: Connection, project_id: str, server_id: str, *,
                      actor: str) -> Optional[dict[str, Any]]:
    """A person vouches for a server: trusted, with who, when, and the URL they looked at.

    The console's one road to "reviewed" (spec §6.5). A later URL change voids it
    (:func:`update_mcp_server`)."""
    from datetime import datetime, timezone

    server = get_mcp_server(connection, project_id, server_id)
    if server is None:
        return None
    provenance = dict(server["provenance"])
    provenance.update({"trusted": True, "reviewed_by": actor,
                       "reviewed_at": datetime.now(timezone.utc).isoformat(),
                       "reviewed_url": server["url"]})
    provenance.pop("review_voided_by_url_change", None)
    connection.execute(
        text("UPDATE mcp_servers SET provenance = CAST(:prov AS JSONB), updated_at = now() "
             "WHERE id = :id AND project_id = :p"),
        {"prov": json.dumps(provenance), "id": server_id, "p": project_id})
    emit_event(connection, project_id, "mcp.server_reviewed", actor, "mcp_server", server_id,
               {"name": server["name"], "url": server["url"]})
    return get_mcp_server(connection, project_id, server_id)


def status_note(server: dict[str, Any]) -> Optional[str]:
    """One sentence on what is wrong with a server and what to do, or None when nothing is."""
    if not server.get("enabled", True):
        return "Turned off: no agent or step can call it until it is turned back on."
    if server.get("reachable") is False:
        return (f"Unreachable from the BOSS API ({server.get('last_error') or 'no answer'}). "
                "Start the server, or edit its URL to an address the API container can reach "
                "— 127.0.0.1 inside the container is the container itself.")
    return None


def get_mcp_server(connection: Connection, project_id: str, server_id: str) -> Optional[dict]:
    row = connection.execute(
        text(f"SELECT {_MCP_COLUMNS} FROM mcp_servers WHERE id = :id AND project_id = :p"),
        {"id": server_id, "p": project_id},
    ).mappings().first()
    return _row(row) if row else None


def find_mcp_server(connection: Connection, project_id: str, ref: str) -> Optional[dict]:
    """A server named by id or by name — what an operator or a chat model actually knows."""
    wanted = str(ref or "").strip()
    if not wanted:
        return None
    row = connection.execute(
        text(f"SELECT {_MCP_COLUMNS} FROM mcp_servers WHERE project_id = :p "
             "AND (id = :ref OR lower(name) = lower(:ref)) ORDER BY (id = :ref) DESC LIMIT 1"),
        {"p": project_id, "ref": wanted},
    ).mappings().first()
    return _row(row) if row else None


def list_mcp_servers(connection: Connection, project_id: str, enabled_only: bool = False) -> list[dict]:
    sql = (
        f"SELECT {_MCP_COLUMNS} "
        "FROM mcp_servers WHERE project_id = :p"
    )
    if enabled_only:
        sql += " AND enabled = true"
    sql += " ORDER BY created_at"
    rows = connection.execute(text(sql), {"p": project_id}).mappings().all()
    return [_row(r) for r in rows]


def reviewed(server: dict[str, Any]) -> bool:
    """Has a person vouched for this server? The servers BOSS ships count as reviewed by the
    release; every other server counts only once somebody marks it trusted.

    THE ONE QUESTION every unattended use asks. Round-1 review of this milestone: a chat model
    could register any URL at tier 0 with no human step, and agent_loop then offered that
    server's tools — and its tool descriptions — to every unbounded run, calling any tool at or
    below the approval threshold without asking. `trusted` only gated PLACING tier >= 2 tools in
    a workflow. Now an unreviewed server's tool never runs from an agent turn without a person's
    approval (agent_loop), and a server registered from chat lands switched off.

    THE FLAG DECIDES, whoever wrote it. Round-2 review: a built-in counted as reviewed because
    its provenance said source "builtin" — whatever `trusted` said — so an operator who
    re-pointed a seeded 127.0.0.1 server at another host, or unticked Reviewed, saw
    "unreviewed" on the panel while the agent loop ran its tools unattended. BOSS seeds its own
    servers with trusted=True, so the release's review is the flag like anybody else's, and
    :func:`update_mcp_server` drops it (and the "builtin" source) when a person re-points one.
    A legacy built-in row written before the flag existed — source "builtin" and no `trusted`
    key at all — still counts, because nobody has touched it since the release seeded it.
    """
    provenance = server.get("provenance") or {}
    if isinstance(provenance, str):
        provenance = _loads(provenance, {}) or {}
    if "trusted" in provenance:
        return provenance.get("trusted") is True
    return provenance.get("source") == "builtin"


class McpServerUnreviewed(McpServerError):
    """A tool on an unreviewed server was about to run with nobody's approval. The API answers
    409; a run records the sentence.

    NOT RETRYABLE. Round-3 review: SkillRuntimeService retried this refusal under the MCP
    spec's retry policy, so the run recorded a second attempt at a call that could not succeed
    until a person acted. The runtime reads ``retryable`` and stops at the first attempt."""

    retryable = False


def unreviewed_sentence(server: dict[str, Any]) -> str:
    """What to tell a person when an unreviewed server's tool is held for them — one wording for
    every road (agent turn, skill, custom step), so the operator learns one fix."""
    return (f"MCP server '{server.get('name') or server.get('id')}' has not been reviewed, so "
            "its tools only run with a person's approval. Check it is the server you meant and "
            "mark it Reviewed on the Skills and MCP page.")


def needs_person(server: Optional[dict[str, Any]]) -> bool:
    """THE RULE, for every road to an MCP tool: a tool on an unreviewed server never runs
    unattended, whatever tier it claims.

    Round-2 review: this was asked only at agent_loop's direct-call site, so the same tool
    reached through an authored ``mcp_tool`` skill, or a custom workflow step bound to it, ran
    on an unreviewed server with nobody asked. Every gate now asks this function — the skill
    catalogue (``requires_person`` on the entry and the SkillSpec), ``resolve_risk`` for custom
    steps, the workflow ``kind: skill`` validator and agent_loop's skill branch — and the effect
    itself (:func:`call_tool_with_receipt`) refuses without an approved decision, so a road
    nobody has thought of yet fails closed with :func:`unreviewed_sentence`.
    """
    return server is not None and not reviewed(server)


def approval_stands(connection: Connection, project_id: str,
                    decision_id: Optional[str],
                    about: Optional[dict[str, Any]] = None) -> bool:
    """Is ``decision_id`` a decision in this project that a person (or the policy acting for
    them) APPROVED — about THIS call? Read, never assumed: a decision id that is pending,
    rejected or from another project is not an approval.

    ``about`` names what the approval has to be for, as fields of the decision's
    recommendation: ``{"run_id": …}`` for an agent run's resume decision,
    ``{"workflow_run_id": …, "step_id": …}`` for a workflow step's gate. Every field must
    match. Round-3 review: this asked only "approved, in this project?", so an unrelated
    approved decision — another run's, another step's — would have released an unreviewed
    server's tool if a caller ever passed the wrong id. With nothing named there is nothing
    to match, and the answer is no — as it is when a named field is blank, because a blank
    run id would otherwise match any decision that lacks one.
    """
    wanted = str(decision_id or "").strip()
    scope = {k: str(v or "").strip() for k, v in (about or {}).items()}
    if not wanted or not scope or not all(scope.values()):
        return False
    row = connection.execute(
        text("SELECT status, recommendation FROM decisions WHERE id = :id AND project_id = :p"),
        {"id": wanted, "p": project_id},
    ).mappings().first()
    if row is None or row["status"] != "approved":
        return False
    recommendation = _loads(row["recommendation"], {}) or {}
    if not isinstance(recommendation, dict):
        return False
    return all(str(recommendation.get(k) or "") == v for k, v in scope.items())


def approved_arguments_match(
    connection: Connection,
    project_id: str,
    decision_id: Optional[str],
    tool_name: str,
    arguments: Any,
) -> bool:
    """True when this call is the one the approval digested.

    A missing decision, or an unstamped (v1) decision with no args_sha256, still
    matches: older approvals did not store a digest, and a caller that does not
    pass one is unchanged. A present digest matches only the same canonical
    arguments. A v2 decision (BOSSAPP-816, argument_binding.binding_holds) fails
    closed: it needs the digest AND a valid server-key signature.
    """
    wanted = str(decision_id or "").strip()
    if not wanted:
        return True
    row = connection.execute(
        text("SELECT recommendation FROM decisions WHERE id = :id AND project_id = :p"),
        {"id": wanted, "p": project_id},
    ).mappings().first()
    if row is None:
        return True
    recommendation = _loads(row["recommendation"], {}) or {}
    if not isinstance(recommendation, dict):
        return True
    # The agent loop binds an MCP hold under the name it OFFERED the model (`tool`, e.g.
    # mcp_github_create_issue) and records the server's own name beside it (`tool_name`); this
    # door is called with the server's name. Check under the bound name when the two name the
    # same tool, else under this call's own name (a different tool then never matches).
    bound_name = tool_name
    offered = recommendation.get("tool")
    if offered and isinstance(offered, str) and recommendation.get("tool_name") == tool_name:
        bound_name = offered
    return binding_holds(bound_name, arguments, recommendation)


def _name_taken(
    connection: Connection, project_id: str, name: str, *, except_id: Optional[str] = None,
) -> Optional[str]:
    row = connection.execute(
        text("SELECT id FROM mcp_servers WHERE project_id = :p AND lower(name) = lower(:n) "
             "AND (CAST(:x AS TEXT) IS NULL OR id <> :x) LIMIT 1"),
        {"p": project_id, "n": name.strip(), "x": except_id},
    ).first()
    return str(row[0]) if row else None


def _name_taken_sentence(name: str) -> str:
    return (f"an MCP server called '{name}' is already registered in this project. Edit that "
            "one, or register this under another name — two servers with one name make their "
            "tools indistinguishable to an agent.")


def _write_unique_name(connection: Connection, name: str, statement: Callable[[], Any]) -> Any:
    """Run a write that may collide on uq_mcp_servers_project_name, and say so in words.

    `_name_taken` is a check-then-write, so two registrations of one name racing each other
    (a double-pressed Register, two tabs) both pass it and the second INSERT hits the unique
    index. Round-2 review: that IntegrityError escaped as a bare 500. Run inside a savepoint so
    the caller's transaction is still usable, and turned into the same McpServerConflict (409)
    the check raises.
    """
    from sqlalchemy.exc import IntegrityError

    savepoint = connection.begin_nested()
    try:
        result = statement()
    except IntegrityError as error:
        savepoint.rollback()
        if "uq_mcp_servers_project_name" in str(error):
            raise McpServerConflict(_name_taken_sentence(name)) from error
        raise
    savepoint.commit()
    return result


def _reviewed(provenance: dict[str, Any], actor: str) -> dict[str, Any]:
    """Record WHO vouched for a server when it is marked trusted.

    `trusted` is what lets a server's tools be placed at tier 2 or above, so it is a review —
    and a review with no reviewer on record is indistinguishable from a flag somebody set.

    Except the servers BOSS ships (source "builtin"): their trust is the release's, already
    recorded as such, and stamping the bootstrap seed as a "reviewer" would claim a person
    looked at them when nobody did.
    """
    if provenance.get("source") == "builtin":
        return provenance
    if provenance.get("trusted") and not provenance.get("reviewed_by"):
        from datetime import datetime, timezone

        return {**provenance, "reviewed_by": actor,
                "reviewed_at": datetime.now(timezone.utc).isoformat()}
    return provenance


def register_mcp_server(
    connection: Connection,
    project_id: str,
    name: str,
    url: str,
    *,
    transport: str = "http",
    risk_tier: int = 1,
    data_boundary: str = "internal",
    description: Optional[str] = None,
    publisher: Optional[dict[str, Any]] = None,
    provenance: Optional[dict[str, Any]] = None,
    tool_risk_overrides: Optional[dict[str, int]] = None,
    actor: str = "system",
    enabled: bool = True,
    auth: Optional[dict[str, Any]] = None,
    tool_policy: Optional[dict[str, str]] = None,
    settings: Any = None,
    _seed: bool = False,
    allow_private_address: bool = False,
) -> dict:
    """``_seed`` is BOSS's own seed (ensure_mcp_server: built-ins, the AML/DQ samples) and is the
    ONLY exemption from the internal-host refusal. It is a code path, never a value a caller
    can send: no route passes it, and a request's provenance or actor decides nothing here."""
    _validated_server_identity(name, url, transport)
    _validated_stdio_target(connection, project_id, url, transport)
    if not _seed:
        _refuse_internal_host(url)
        provenance = _unclaimed_seed(provenance)
    enforce_mcp_url_allowlist(connection, project_id, url, transport=transport, settings=settings)
    risk_tier = _validated_risk(risk_tier)
    data_boundary = normalize_data_boundary(data_boundary)
    tool_risk_overrides = _validated_overrides(tool_risk_overrides)
    checked_auth = _validated_auth(auth)
    policies = {str(k): v for k, v in (tool_policy or {}).items() if v in POLICIES}
    name = name.strip()
    if _name_taken(connection, project_id, name):
        raise McpServerConflict(_name_taken_sentence(name))
    stored_auth = _stored_auth(connection, settings, project_id, name, checked_auth,
                               actor=actor)
    server_id = make_id("mcp")
    _write_unique_name(connection, name, lambda: connection.execute(
        text(
            """
            INSERT INTO mcp_servers
              (id, project_id, name, url, transport, risk_tier, data_boundary,
               description, publisher, provenance, tool_risk_overrides, enabled, auth,
               tool_policy)
            VALUES (:id, :p, :name, :url, :transport, :risk, :db, :desc,
                    CAST(:publisher AS JSONB), CAST(:provenance AS JSONB),
                    CAST(:tool_risk_overrides AS JSONB), :enabled, CAST(:auth AS JSONB),
                    CAST(:tool_policy AS JSONB))
            """
        ),
        {
            "id": server_id,
            "p": project_id,
            "name": name,
            "url": url.strip(),
            "transport": transport,
            "risk": int(risk_tier),
            "db": data_boundary,
            "desc": description,
            "publisher": json.dumps(publisher or {}),
            # BOSS's own review marks are BOSS's to write (vigil/read_review.py): a caller's
            # provenance never carries them in, so no registration can ask to be auto-reviewed.
            "provenance": json.dumps(_reviewed(
                {k: v for k, v in dict(provenance or {}).items()
                 if k not in ("auto_review_pending", "auto_review", "reviewed_because")},
                actor)),
            "tool_risk_overrides": json.dumps(tool_risk_overrides or {}),
            "enabled": bool(enabled),
            "auth": json.dumps(stored_auth),
            "tool_policy": json.dumps(policies),
        },
    ))
    # REGISTERED BY HAND, so a deletion recorded earlier no longer stands in its way: the newer
    # decision wins (seed_exclusions.lift).
    if actor != "bootstrap":
        from . import seed_exclusions

        seed_exclusions.lift(connection, project_id, "mcp_server", name)
    emit_event(
        connection,
        project_id,
        "mcp.server_registered",
        actor,
        "mcp_server",
        server_id,
        {"name": name, "url": url, "risk_tier": int(risk_tier)},
    )
    if allow_private_address and transport != "stdio":
        # "ALLOW THIS PRIVATE ADDRESS" (Skills & MCP, audit C-03): the person adding the server
        # allows its loopback/LAN address for the SSRF guard; audited; never cloud metadata.
        allow_private_destination(connection, project_id, server_id, url, actor=actor,
                                  reason="allowed by the person who added the server")
    # OPERATION VIGIL (v1.5.3): a server registered in the Operations project is given to Vigil's
    # agents, and the person registering it gets their standing delegation (vigil/access.py).
    from ..vigil import access as _vigil_access

    _vigil_access.on_server(connection, project_id, server_id, actor=actor)
    # Added by a PERSON in Operations: the reads the server's own annotations declare are
    # reviewed as reads on its first tool list, once (vigil/read_review.py).
    from ..vigil import read_review as _read_review

    try:
        with connection.begin_nested():
            if _vigil_access.is_operations(connection, project_id):
                _read_review.on_added(connection, project_id, server_id, actor=actor)
    except Exception:  # noqa: BLE001 — the server stays unreviewed, behind approval
        import logging

        logging.getLogger(__name__).info("read review of %s not set up", server_id,
                                         exc_info=True)
    return get_mcp_server(connection, project_id, server_id)  # type: ignore[return-value]


#: The fields an edit may change. Everything a server IS, except its id — the id is what custom
#: steps and authored skills point at, which is the whole reason to edit rather than re-register.
UPDATABLE_FIELDS = ("name", "url", "transport", "description", "risk_tier", "data_boundary",
                    "tool_risk_overrides", "enabled", "trusted", "auth")


def _credentials_held_elsewhere(connection: Connection, project_id: str,
                                server_id: str) -> str:
    """What stored credentials, besides a static token (held by update_mcp_server itself), a
    server would carry to its URL: '' for none."""
    from . import mcp_headers_policy as hp

    if (hp.read(connection, project_id, server_id).get("secret_headers") or {}):
        return "secret header values"
    try:
        with connection.begin_nested():
            signed_in = connection.execute(text(
                "SELECT 1 FROM connection_credentials WHERE project_id = :p "
                "AND server_id = :s AND status <> 'revoked' LIMIT 1"),
                {"p": project_id, "s": server_id}).first()
    except Exception:  # noqa: BLE001 — an install that predates the table holds none
        signed_in = None
    return "people's stored sign-ins" if signed_in else ""


def update_mcp_server(
    connection: Connection,
    project_id: str,
    server_id: str,
    *,
    actor: str,
    settings: Any = None,
    **changes: Any,
) -> Optional[dict]:
    """Change a registered server in place. Only the fields given are touched.

    Changing the URL forgets the recorded reachability and tools: they described the old
    address, and showing them against the new one would claim a check that never happened.
    It VOIDS THE REVIEW too, for the same reason: a person vouched for what answered at the old
    address, and a reviewed server re-pointed at another host stayed "reviewed" (round-1
    review). The same edit may review it again by saying ``trusted=True`` explicitly — the
    console's form clears its Reviewed choice when the URL is changed, so that is a deliberate
    second choice — and the new review is stamped with this actor.

    Marking a server trusted records the reviewer. Every edit records `edited_by`, which is
    what tells the next seed that this server is the operator's now (see ensure_mcp_server).
    """
    unknown = sorted(set(changes) - set(UPDATABLE_FIELDS))
    if unknown:
        raise McpServerError(f"cannot change {', '.join(unknown)} on an MCP server.")
    current = get_mcp_server(connection, project_id, server_id)
    if current is None:
        return None
    given = {k: v for k, v in changes.items() if v is not None}
    name = str(given.get("name", current["name"])).strip()
    url = str(given.get("url", current["url"])).strip()
    transport = str(given.get("transport", current["transport"])).strip()
    _validated_server_identity(name, url, transport)
    _validated_stdio_target(connection, project_id, url, transport)
    if url != str(current["url"]).strip():
        _refuse_internal_host(url)
    enforce_mcp_url_allowlist(connection, project_id, url, transport=transport, settings=settings)
    if name.lower() != current["name"].lower() and _name_taken(
            connection, project_id, name, except_id=server_id):
        raise McpServerConflict(_name_taken_sentence(name))
    risk = _validated_risk(given.get("risk_tier", current["risk_tier"]))
    boundary = normalize_data_boundary(given.get("data_boundary", current["data_boundary"]))
    overrides = _validated_overrides(
        given.get("tool_risk_overrides", current["tool_risk_overrides"]))
    enabled = bool(given.get("enabled", current["enabled"]))
    provenance = dict(current["provenance"])
    url_changed = url != current["url"]
    if provenance.get("source") == "builtin" and (url_changed or "trusted" in given):
        # A PERSON HAS TAKEN OVER A SERVER BOSS SHIPPED. The release vouched for the address
        # it seeded, not for wherever the server points now, and an operator's own Reviewed
        # choice is theirs to record. Round-2 review: "builtin" stayed on the row, so a
        # re-pointed built-in kept the release's review — the panel said unreviewed while the
        # agent loop ran its tools unattended. The seeded address is kept for the record.
        provenance["source"] = "builtin_edited"
        provenance.setdefault("seeded_url", current["url"])
    if url_changed and (provenance.get("auto_review_pending") or provenance.get("auto_review")):
        # THE ADDRESS A PERSON ADDED IS THE ONE BOSS WOULD HAVE REVIEWED (vigil/read_review.py):
        # a new address is never auto-reviewed, before or after the first tool list.
        provenance.pop("auto_review_pending", None)
        provenance["review_voided_by_url_change"] = current["url"]
    if url_changed and reviewed({"provenance": provenance}):
        provenance = {k: v for k, v in provenance.items()
                      if k not in ("reviewed_by", "reviewed_at")}
        provenance["trusted"] = False
        provenance["review_voided_by_url_change"] = current["url"]
    if "trusted" in given:
        if bool(given["trusted"]):
            # Recorded when it BECOMES trusted. The edit form sends `trusted` on every save, and
            # re-recording then would hand the review to whoever last fixed a typo.
            if not provenance.get("trusted"):
                provenance = _reviewed({**provenance, "trusted": True, "reviewed_by": None},
                                       actor)
        else:
            if provenance.get("trusted"):
                # A PERSON TOOK THE REVIEW AWAY: BOSS never reviews it again from annotations.
                provenance["review_withdrawn_by"] = actor
            provenance = {k: v for k, v in provenance.items()
                          if k not in ("reviewed_by", "reviewed_at")}
            provenance["trusted"] = False
    from datetime import datetime, timezone

    provenance["edited_by"] = actor
    provenance["edited_at"] = datetime.now(timezone.utc).isoformat()
    # A NEW SIGN-IN IS WRITTEN THROUGH TO THE STORE; a form that does not retype the token
    # keeps the one already stored. Changing the kind to `none` drops it.
    current_auth = _raw_auth(connection, project_id, server_id)
    auth = current_auth
    retyped = False
    if "auth" in given:
        validated = _validated_auth(given["auth"])
        retyped = bool(str(validated.get("secret") or "").strip())
        auth = _stored_auth(connection, settings, project_id, name,
                            validated, actor=actor, keep=current_auth)
    kept_ref = str((current_auth or {}).get("secret_ref_id") or "")
    if url_changed and kept_ref and not retyped \
            and str((auth or {}).get("secret_ref_id") or "") == kept_ref:
        # THE STORED TOKEN STAYS ON ITS STORED DESTINATION: it follows a new URL on the same
        # server only. Re-pointed at another server, the next tool listing would send it there,
        # so the token is pasted again with the new URL (or the auth set to none).
        from .env_refs import same_destination

        if not same_destination(str(current["url"] or ""), url):
            raise McpServerError("Paste the token again: a saved token is only sent to the "
                                 "server it was saved for.")
    if url_changed:
        # AN ALLOWED PRIVATE ADDRESS STAYS WITH THE ADDRESS (audit C-03): re-pointed elsewhere,
        # the server is judged afresh.
        clear_private_destination(connection, project_id, server_id, actor=actor, new_url=url,
                                  reason="the server was re-pointed")
    if url_changed and transport != "stdio":
        from .env_refs import same_destination

        if not same_destination(str(current["url"] or ""), url):
            held = _credentials_held_elsewhere(connection, project_id, server_id)
            if held:
                # The other stored credentials of a server are sent with its next call too:
                # secret headers (BOSSAPP-873), and each person's or the shared sign-in
                # (connection_credentials: OAuth or token). None follows it to another server.
                raise McpServerError(
                    f"This server keeps {held}, which is only sent to the server it was saved "
                    "for. Remove it first, or add the new address as a new MCP server.")
    row = _write_unique_name(connection, name, lambda: connection.execute(
        text(
            "UPDATE mcp_servers SET name = :name, url = :url, transport = :transport, "
            "description = :desc, risk_tier = :risk, data_boundary = :db, "
            "tool_risk_overrides = CAST(:o AS JSONB), enabled = :enabled, "
            "provenance = CAST(:prov AS JSONB), auth = CAST(:auth AS JSONB), updated_at = now()"
            + (", reachable = NULL, last_checked_at = NULL, last_error = NULL, "
               "tools = '[]'::jsonb" if url_changed else "")
            + f" WHERE id = :id AND project_id = :p RETURNING {_MCP_COLUMNS}"
        ),
        {"name": name, "url": url, "transport": transport,
         "desc": given.get("description", current["description"]),
         "risk": risk, "db": boundary, "o": json.dumps(overrides), "enabled": enabled,
         "prov": json.dumps(provenance), "auth": json.dumps(auth), "id": server_id,
         "p": project_id},
    ).mappings().first())
    changed = sorted(k for k in given if k in UPDATABLE_FIELDS)
    emit_event(
        connection, project_id, "mcp.server_updated", actor, "mcp_server", server_id,
        {"name": name, "changed": changed,
         # RECORDED WHEN IT MOVES, like a custom step's tier: a tier change alters the approval
         # behaviour of every step and skill bound to this server without touching them.
         "risk_tier_before": current["risk_tier"], "risk_tier_after": risk,
         "trusted": bool(provenance.get("trusted", False))},
    )
    return _row(row)


def set_mcp_enabled(connection: Connection, project_id: str, server_id: str, enabled: bool, actor: str = "system") -> Optional[dict]:
    row = connection.execute(
        text(
            "UPDATE mcp_servers SET enabled = :e, updated_at = now() "
            "WHERE id = :id AND project_id = :p "
            f"RETURNING {_MCP_COLUMNS}"
        ),
        {"e": bool(enabled), "id": server_id, "p": project_id},
    ).mappings().first()
    if row is None:
        return None
    emit_event(
        connection, project_id, "mcp.server_toggled", actor, "mcp_server", server_id,
        {"enabled": bool(enabled)},
    )
    return _row(row)


#: EVERY PLACE THAT POINTS AT AN MCP SERVER, declared once.
#:
#: Each entry is (table, the column that names the server, the key of its list in
#: :func:`mcp_server_references`). The delete check, the "used by" line every screen shows and
#: the release option all read through it, and ``test_mcp_servers_are_managed`` parses
#: db/schema.sql for every column that REFERENCES mcp_servers(id) and fails when one is missing
#: here. That test is the reason this is a list: round 1 of this milestone checked custom steps
#: and skills only, and the agents stream's ``role_mcp_servers`` (an agent HOLDING a server)
#: arrived beside it unseen — deleting a server an agent held would have cascaded its grants
#: away with nothing said.
#:
#: A referrer table that does not exist yet on an install is read as "nothing points from
#: there", which is true.
MCP_REFERRERS: tuple[tuple[str, str, str], ...] = (
    ("workflow_custom_steps", "mcp_server_id", "custom_steps"),
    ("skill_definitions", "config->>'mcp_server_id'", "skills"),
    ("role_mcp_servers", "mcp_server_id", "agents"),
    # WHO HAS SIGNED IN TO IT (BOSSAPP-847): released with the server — each credential's vault
    # item is revoked first (connection_credentials.forget_server), never left usable.
    ("connection_credentials", "server_id", "credentials"),
    # Tools agents were granted on request (BOSSAPP-848) and sign-ins in flight (BOSSAPP-846):
    # they mean nothing without the server and go with it.
    ("mcp_access_grants", "server_id", "access_grants"),
    ("mcp_oauth_pending", "server_id", "pending_sign_ins"),
)


def _table_ready(connection: Connection, table: str) -> bool:
    try:
        return connection.execute(
            text("SELECT to_regclass(:t)"), {"t": table}).scalar() is not None
    except Exception:  # noqa: BLE001 — a non-Postgres test double
        return False


def mcp_server_references(
    connection: Connection, project_id: str, server_id: str,
) -> dict[str, list[dict[str, Any]]]:
    """Everything that points at one server, one list per entry of :data:`MCP_REFERRERS`:
    custom steps bound to its tools, authored skills whose behaviour calls one of them, and the
    agents that hold it."""
    steps = connection.execute(
        text("SELECT step_key, label, mcp_tool_name FROM workflow_custom_steps "
             "WHERE project_id = :p AND mcp_server_id = :s ORDER BY step_key"),
        {"p": project_id, "s": server_id},
    ).mappings().all()
    skills = connection.execute(
        text("SELECT skill_key, label, config->>'tool_name' AS tool_name FROM skill_definitions "
             "WHERE project_id = :p AND behaviour_kind = 'mcp_tool' "
             "AND config->>'mcp_server_id' = :s ORDER BY skill_key"),
        {"p": project_id, "s": server_id},
    ).mappings().all()
    agents = [] if not _table_ready(connection, "role_mcp_servers") else connection.execute(
        text("SELECT role_key, tools FROM role_mcp_servers "
             "WHERE project_id = :p AND mcp_server_id = :s ORDER BY role_key"),
        {"p": project_id, "s": server_id},
    ).mappings().all()
    credentials = [] if not _table_ready(connection, "connection_credentials") else \
        connection.execute(
            text("SELECT id, subject_kind, subject_id, status FROM connection_credentials "
                 "WHERE project_id = :p AND server_id = :s ORDER BY subject_kind, subject_id"),
            {"p": project_id, "s": server_id}).mappings().all()
    access_grants = [] if not _table_ready(connection, "mcp_access_grants") else \
        connection.execute(
            text("SELECT id, role_key, tool FROM mcp_access_grants WHERE project_id = :p "
                 "AND server_id = :s AND status = 'active' ORDER BY role_key, tool"),
            {"p": project_id, "s": server_id}).mappings().all()
    pending = [] if not _table_ready(connection, "mcp_oauth_pending") else connection.execute(
        text("SELECT subject_kind, created_at FROM mcp_oauth_pending "
             "WHERE project_id = :p AND server_id = :s AND expires_at > now()"),
        {"p": project_id, "s": server_id}).mappings().all()
    return {
        "custom_steps": [{"step_key": r["step_key"], "label": r["label"],
                          "tool": r["mcp_tool_name"]} for r in steps],
        "credentials": [{"id": r["id"], "subject_kind": r["subject_kind"],
                         "subject_id": r["subject_id"], "status": r["status"]}
                        for r in credentials],
        "access_grants": [{"id": r["id"], "role_key": r["role_key"], "tool": r["tool"]}
                          for r in access_grants],
        "pending_sign_ins": [{"subject_kind": r["subject_kind"]} for r in pending],
        "skills": [{"skill_key": r["skill_key"], "label": r["label"], "tool": r["tool_name"]}
                   for r in skills],
        "agents": [{"role_key": str(r["role_key"]), "tools": _loads(r["tools"], []) or []}
                   for r in agents],
    }


def delete_mcp_server(
    connection: Connection, project_id: str, server_id: str, actor: str = "system", *,
    release_grants: bool = False,
) -> bool:
    """Remove a server, refusing while anything in :data:`MCP_REFERRERS` still points at it.

    Refusing rather than cascading: a custom step whose server vanished became unusable with no
    warning (its FK is ON DELETE SET NULL) and every workflow placing it stopped publishing, and
    an authored skill kept an id that pointed at nothing. Turning the server off is the
    non-destructive alternative and the refusal says so.

    AN AGENT HOLDING THE SERVER is the one reference the operator may release in the same
    breath, exactly like a skill (skill_definitions.delete_skill): taking a server off an agent
    breaks nothing published, so ``release_grants`` removes those grants first, on purpose and
    named in the event. Without it the refusal names the agents. Before this the
    role_mcp_servers FK cascaded and the agents lost the server with nothing said.

    A server BOSS seeds stays deleted: its name goes to seed_exclusions, the one record every
    seed path asks (services/seed_exclusions.py), so the next install upgrade does not bring it
    back.
    """
    current = get_mcp_server(connection, project_id, server_id)
    if current is None:
        return False
    refs = mcp_server_references(connection, project_id, server_id)
    users = ([f"step '{s['label'] or s['step_key']}'" for s in refs["custom_steps"]]
             + [f"skill '{s['label'] or s['skill_key']}'" for s in refs["skills"]])
    if users:
        raise McpServerInUse(
            f"MCP server '{current['name']}' is still used by {', '.join(users[:8])}. "
            "Re-point or delete those first — or turn the server off instead of removing it.")
    holders = [a["role_key"] for a in refs["agents"]]
    if holders and not release_grants:
        raise McpServerInUse(
            f"MCP server '{current['name']}' is held by {', '.join(holders[:8])}. Removing it "
            f"takes it off {'that agent' if len(holders) == 1 else 'those agents'}; confirm to "
            "go ahead, or turn the server off instead.")
    if holders:
        connection.execute(
            text("DELETE FROM role_mcp_servers WHERE project_id = :p AND mcp_server_id = :s"),
            {"p": project_id, "s": server_id},
        )
    from .connection_credentials import forget_server

    forget_server(connection, project_id, server_id, actor=actor)   # vault items revoked first
    connection.execute(
        text("DELETE FROM mcp_servers WHERE id = :id AND project_id = :p"),
        {"id": server_id, "p": project_id},
    )
    from . import seed_exclusions

    seed_exclusions.exclude(connection, project_id, "mcp_server", str(current["name"]),
                            actor=actor, reason="deleted")
    emit_event(connection, project_id, "mcp.server_removed", actor, "mcp_server", server_id,
               {"name": current["name"], "url": current["url"], "released_from": holders,
                "builtin": (current["provenance"] or {}).get("source")
                           in ("builtin", "builtin_edited")})
    return True


def ensure_mcp_server(
    connection: Connection,
    project_id: str,
    name: str,
    url: str,
    *,
    transport: str = "http",
    risk_tier: int = 1,
    data_boundary: str = "internal",
    description: Optional[str] = None,
    publisher: Optional[dict[str, Any]] = None,
    provenance: Optional[dict[str, Any]] = None,
    tool_risk_overrides: Optional[dict[str, int]] = None,
    respect_operator: bool = False,
    _seed: bool = False,
) -> Optional[dict]:
    """Idempotently register a server by (project, name).

    ``_seed`` is set only by BOSS's own seed of the servers it ships (bootstrap, shipped_cast,
    step_agents, the AML/DQ samples): those may sit at mcp-tools. A bundle import is a person's
    and is held to the internal-host refusal like any registration.

    Returns None, and writes nothing, for a server an operator deleted: the seed is additive
    only and never resurrects what a person removed. That memory is seed_exclusions (kind
    ``mcp_server``, subject the NAME, because built-ins are ensured by name), the one record
    every seed path asks. Round 1 of this milestone scanned the events table for
    ``mcp.server_removed`` instead, which made two memories of one decision once the agents
    stream added seed_exclusions. An explicit bundle IMPORT is an operator's decision and lifts
    the record before it calls this.

    For a server that EXISTS the two callers want different things. An import is an operator
    saying "make it this", so it overwrites. The bootstrap SEED (``respect_operator=True``)
    leaves a server a person EDITED alone: before this a re-seed put 127.0.0.1 back over the
    reachable address the operator had just given a built-in server on boss-1.
    """
    from . import seed_exclusions

    if seed_exclusions.is_excluded(connection, project_id, "mcp_server", name):
        return None
    _validated_server_identity(name, url, transport)
    if not _seed:
        _refuse_internal_host(url)
        provenance = _unclaimed_seed(provenance)
    enforce_mcp_url_allowlist(connection, project_id, url, transport=transport)
    risk_tier = _validated_risk(risk_tier)
    data_boundary = normalize_data_boundary(data_boundary)
    tool_risk_overrides = _validated_overrides(tool_risk_overrides)
    existing = connection.execute(
        text("SELECT id, provenance FROM mcp_servers WHERE project_id = :p "
             "AND lower(name) = lower(:n)"),
        {"p": project_id, "n": name},
    ).mappings().first()
    if existing:
        current_provenance = _loads(existing["provenance"], {}) or {}
        if respect_operator and current_provenance.get("edited_by"):
            return get_mcp_server(connection, project_id, str(existing["id"]))
        # An import or re-seed that moves the server: the old address's allowance is cleared
        # (audit C-03); the new one is judged afresh.
        clear_private_destination(connection, project_id, str(existing["id"]),
                                  actor="bootstrap" if _seed else "import", new_url=url,
                                  reason="the server's address was overwritten by a seed or import")
        row = connection.execute(
            text(
                "UPDATE mcp_servers SET url = :url, transport = :transport, risk_tier = :risk, data_boundary = :db, description = :desc, "
                "publisher = CAST(:publisher AS JSONB), provenance = CAST(:provenance AS JSONB), "
                "tool_risk_overrides = CAST(:tool_risk_overrides AS JSONB), updated_at = now() "
                "WHERE id = :id "
                f"RETURNING {_MCP_COLUMNS}"
            ),
            {
                "url": url, "transport": transport, "risk": int(risk_tier), "db": data_boundary,
                "desc": description, "id": existing["id"],
                "publisher": json.dumps(publisher or {}),
                "provenance": json.dumps(provenance or {}),
                "tool_risk_overrides": json.dumps(tool_risk_overrides or {}),
            },
        ).mappings().first()
        return _row(row)
    return register_mcp_server(
        connection, project_id, name, url,
        transport=transport, risk_tier=risk_tier, data_boundary=data_boundary, description=description,
        publisher=publisher, provenance=provenance,
        tool_risk_overrides=tool_risk_overrides, actor="bootstrap", _seed=_seed,
    )


# --------------------------------------------------------------------------- #
# Reachability                                                                  #
# --------------------------------------------------------------------------- #

#: How much of a tool's description the registry STORES (for screens and the "Tool changed"
#: diff). Large on purpose: :func:`probe` hands its summary to :func:`record_reachability`, which
#: summarises it again, so a cut a real description reaches would hash differently on the two
#: roads. Past it that can only quarantine MORE (a spurious change), never let a change through.
DESCRIPTION_STORED_CHARS = 20000


def _tool_summary(tools: Any) -> list[dict[str, Any]]:
    """What the registry stores of a server's tool list.

    WHAT IS HASHED IS WHAT THE MODEL IS SHOWN (BOSSAPP-818). agent_loop offers the model the
    LIVE description and inputSchema untruncated, so both hashes cover the whole of each; the
    stored ``description`` is cut at DESCRIPTION_STORED_CHARS for screens and diffs only. The
    hash used to be taken over a 500-character cut, so a poisoned sentence appended past
    character 500 changed what the model read without changing the hash."""
    out = []
    for tool in tools or []:
        if not isinstance(tool, dict) or not tool.get("name"):
            continue
        full = str(tool.get("description") or "")
        schema = (tool.get("inputSchema")
                  if isinstance(tool.get("inputSchema"), dict) else None)
        out.append({"name": str(tool["name"]),
                    "description": full[:DESCRIPTION_STORED_CHARS],
                    "inputSchema": schema,
                    "schema_sha256": schema_sha256(schema),
                    "description_sha256": description_sha256(full),
                    "hash_version": HASH_VERSION,
                    **({"x-boss-access": tool["x-boss-access"]}
                       if tool.get("x-boss-access") in ("catalog", "write", "read") else {}),
                    **({"annotations": hints} if (hints := _annotation_hints(tool)) else {})})
    return out


#: The MCP tool annotations kept with a stored tool (v1.5.3). What the SERVER says about its own
#: tool: they may raise a tier (declares_not_read_only, _declared_tier) and, in Operations, let a
#: declared read be reviewed as one (vigil/read_review.py). Never anything else.
_ANNOTATION_KEYS = ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint")


def _annotation_hints(tool: dict[str, Any]) -> dict[str, Any]:
    annotations = tool.get("annotations")
    if not isinstance(annotations, dict):
        return {}
    out: dict[str, Any] = {k: annotations[k] for k in _ANNOTATION_KEYS
                           if isinstance(annotations.get(k), bool)}
    claimed = annotations.get("risk_tier")
    if isinstance(claimed, int) and not isinstance(claimed, bool):
        out["risk_tier"] = claimed
    return out


def probe(settings: Any, url: str, *, timeout: float = PROBE_TIMEOUT_SECONDS,
          headers: Optional[dict[str, str]] = None,
          allow_patterns: Optional[list[str]] = None) -> dict[str, Any]:
    """Ask a server for its tools. Never raises: the answer is reachable or not, with why.

    `headers` is the server's sign-in (:func:`auth_headers`). The error is the server's own
    words where it gave some — "401 Unauthorized" is what tells an operator the token is wrong.
    """
    import time as _time

    from .mcp_client import MCPClient, allowing

    started = _time.monotonic()
    try:
        tools = allowing(MCPClient(settings, timeout=timeout), allow_patterns
                         ).list_tools(url, headers=headers) or []
        return {"reachable": True, "tools": _tool_summary(tools), "error": None,
                "latency_ms": int((_time.monotonic() - started) * 1000)}
    except Exception as error:  # noqa: BLE001 — the reason IS the result
        return {"reachable": False, "tools": [], "latency_ms":
                int((_time.monotonic() - started) * 1000),
                "error": _said(error, url)[:500]}


def _said(error: BaseException, url: str = "") -> str:
    """An error as an operator reads it: what happened in plain words and the next step
    (mcp_client.describe_failure), the HTTP status first when there is one — never a traceback
    name like "ConnectError: [Errno 61]" or "ReadTimeout"."""
    from .mcp_client import describe_failure

    return describe_failure(error, url)


#: Save & test and the register that follows it are two requests, which may land on two API
#: worker processes: the probe is held in the database (shared_state, BOSSAPP-1641), long enough
#: to be written onto the new row, and is never a tool list the client sent. A miss (a register
#: with no test, or past the window) leaves the row unchecked.
_REMEMBER_FOR = 120.0
_REMEMBER_KEY = "mcp_registry.probe:"


def _probe_key(project_id: str, url: str, auth: dict[str, Any]) -> tuple[str, str, str]:
    kind = str(auth.get("type") or "none")
    secret = str(auth.get("secret") or "")
    header = str(auth.get("header_name") or "")
    static = auth.get("headers") if isinstance(auth.get("headers"), dict) else {}
    extra = "\n".join(f"{k}:{static[k]}" for k in sorted(static))
    oauth = auth.get("oauth") if isinstance(auth.get("oauth"), dict) else {}
    client = str(oauth.get("client_id") or "")
    digest = hashlib.sha256(f"{kind}\n{header}\n{client}\n{secret}\n{extra}".encode()).hexdigest()
    return (str(project_id), str(url or "").strip(), digest)


def remember_probe(project_id: str, url: str, auth: Optional[dict[str, Any]],
                   found: dict[str, Any]) -> None:
    """Hold one probe for the register of this project, URL and sign-in."""
    from .. import shared_state

    checked = _validated_auth(auth)
    shared_state.put(_remember_key(project_id, url, checked), found, ttl=_REMEMBER_FOR)


def take_remembered_probe(project_id: str, url: str,
                          auth: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """The probe held for this register, once. None when there is none or it has expired."""
    try:
        checked = _validated_auth(auth)
    except McpServerError:
        return None
    from .. import shared_state

    found = shared_state.take(_remember_key(project_id, url, checked))
    return found if isinstance(found, dict) else None


def _remember_key(project_id: str, url: str, auth: dict[str, Any]) -> str:
    """The probe's key: project, URL and a digest of the sign-in (never the secret itself)."""
    return _REMEMBER_KEY + hashlib.sha256(
        "\n".join(_probe_key(project_id, url, auth)).encode()).hexdigest()


def test_entered(settings: Any, connection: Optional[Connection], project_id: str, url: str,
                 auth: Optional[dict[str, Any]], *, timeout: float = 15.0,
                 remember: bool = False, allow_private: bool = False,
                 known_allowed: Optional[list[str]] = None) -> dict[str, Any]:
    """Probe the URL and sign-in an operator TYPED, before anything is stored (Save & test).

    The token is used for this one call and dropped; nothing is written. `remember` keeps the
    full probe in this process for the register that follows."""
    transport = "stdio" if str(url or "").startswith("stdio://") else "http"
    _validated_server_identity("test", url, transport)
    # A URL a person typed is never one of BOSS's own tool hosts (R5-2): refused before any
    # request, like register / update / import. (No token would go there anyway: the token is
    # bound to seeded rows, and a typed URL has no row.)
    _refuse_internal_host(url)
    enforce_mcp_url_allowlist(connection, project_id, url, transport=transport, settings=settings)
    if transport == "stdio":
        from .mcp_stdio_templates import parse_stdio_url

        if (parse_stdio_url(url) or ("", ""))[0] != project_id:
            raise McpServerError("a stdio server can only use a template of its own project")
        if connection is not None:
            _validated_stdio_target(connection, project_id, url, transport)
    checked = _validated_auth(auth)
    headers = {str(k): str(v) for k, v in (checked.get("headers") or {}).items()}
    secret = checked.get("secret")
    if secret and checked["type"] == "bearer":
        headers["Authorization"] = f"Bearer {secret}"
    elif secret and checked["type"] == "header":
        headers[str(checked["header_name"])] = secret
    from . import outbound_guard
    from .mcp_auth import mcp_destination_allowed

    allowed = [*mcp_allow_patterns(connection, project_id), *(known_allowed or [])]
    kind = "public" if transport == "stdio" else outbound_guard.destination_kind(url)
    if allow_private and kind == "private":
        allowed = [*allowed, outbound_guard.origin_of(url)]
    found = probe(settings, url, timeout=timeout, headers=headers, allow_patterns=allowed)
    if remember:
        remember_probe(project_id, url, checked, found)
    # SAY WHEN IT IS A PRIVATE ADDRESS NOBODY ALLOWED YET, so the Add-server sheet can offer
    # "Allow this private address" instead of an env file edit.
    needs_allow = (kind == "private" and not found["reachable"]
                   and not mcp_destination_allowed(url, allowed)
                   and not outbound_guard.allowed_by_operator(
                       urlsplit(url).hostname or "", _port_of(url)))
    return {"ok": bool(found["reachable"]),
            "tools": [{"name": t["name"], "description": t["description"]}
                      for t in found["tools"]],
            "latency_ms": found.get("latency_ms") or 0, "error": found["error"],
            "private_address": needs_allow,
            "metadata_address": kind == "metadata"}


def _port_of(url: str) -> Optional[int]:
    try:
        parts = urlsplit(url)
        return parts.port or (443 if (parts.scheme or "").lower() == "https" else 80)
    except ValueError:
        return None


def record_reachability(
    connection: Connection,
    project_id: str,
    server_id: str,
    *,
    reachable: bool,
    tools: Optional[list[dict[str, Any]]] = None,
    error: Optional[str] = None,
) -> None:
    """Write down what a probe found. A failed probe keeps the last-known tool list, because an
    operator fixing a server wants to see which tools it HAD, not an empty box.

    A reachable probe compares the new summary with the stored tools first. A same-named tool
    whose schema or description hash changed is stored as ask, and one decision is opened per
    such tool before the update. An unreachable probe does not compare and does not open a
    decision. A decision that cannot be opened is not swallowed, so the new list is not stored
    without it.

    THE MARK OUTLIVES THE PROBE (BOSSAPP-818): an open quarantine on the stored entry is carried
    forward (tool_catalog.carry_quarantine) until a person answers the decision
    (:func:`accept_tool_change` / :func:`refuse_tool_change`). A tool that changes AGAIN while
    quarantined does not open a second card: its one open card is rewritten to baseline -> now.

    Returns the list it stored (None for an unreachable probe, which stores none).
    """
    summaries = _tool_summary(tools or [])
    stored = summaries
    if reachable:
        # FOR UPDATE: a run's probe and a screen's probe of one server must not both read the
        # old list — the second write would drop the first one's quarantine.
        row = connection.execute(
            text("SELECT name, tools FROM mcp_servers WHERE id = :id AND project_id = :p "
                 "FOR UPDATE"),
            {"id": server_id, "p": project_id},
        ).mappings().first()
        previous = _loads(row["tools"], []) if row is not None else None
        quarantined = compare_catalog(previous, summaries)["quarantined"]
        marked = apply_quarantine(summaries, quarantined)
        from datetime import datetime, timezone

        stored = carry_quarantine(previous, marked, quarantined,
                                  now=datetime.now(timezone.utc).isoformat())
        server_name = str(row["name"]) if row is not None and row["name"] else ""
        fresh = {str(item["name"]) for item in quarantined}
        items = [review_item(entry) for entry in stored
                 if isinstance(entry, dict) and str(entry.get("name")) in fresh]
        for decision in changed_tool_decisions(server_name, items, server_id=server_id):
            _open_tool_change_decision(connection, project_id, server_id, decision)
        # AN "ALWAYS ALLOW" NEVER OUTLIVES THE DEFINITION IT WAS GIVEN FOR (BOSSAPP-817): every
        # decision rule pinned to this tool's old schema is revoked now, audited. decide() also
        # refuses a stale pin at call time, so a failure here can only delay the bookkeeping.
        from .tool_policy_engine import drop_pinned_rules

        for item in quarantined:
            name = str(item.get("name") or "")
            now_hash = next((e.get("schema_sha256") for e in stored
                             if isinstance(e, dict) and e.get("name") == name), None)
            try:
                with connection.begin_nested():
                    drop_pinned_rules(connection, project_id, server_id, name, now_hash)
            except Exception:  # noqa: BLE001 — see above: the call-time check still holds
                import logging

                logging.getLogger(__name__).warning(
                    "always-allow rules for %s not dropped", name, exc_info=True)
    connection.execute(
        text(
            "UPDATE mcp_servers SET reachable = :r, last_checked_at = now(), last_error = :e"
            + (", tools = CAST(:t AS JSONB)" if reachable else "")
            + " WHERE id = :id AND project_id = :p"
        ),
        {"r": bool(reachable), "e": None if reachable else (error or "no answer")[:500],
         "t": json.dumps(stored), "id": server_id, "p": project_id},
    )
    if reachable:
        # The in-memory compare does not keep the hashes. The catalog table does (BOSSAPP-818).
        from .tool_catalog import persist_catalog

        persist_catalog(connection, project_id, server_id, stored)
        # OPERATION VIGIL (v1.5.3): the first tool list of a server a person just added in
        # Operations has its declared reads reviewed; a later one can only narrow them
        # (vigil/read_review.py).
        from ..vigil import read_review

        read_review.review_quietly(connection, project_id, server_id)
    return stored if reachable else None


TOOL_CHANGE_ACTION = "review_tool_change"


def _pending_tool_change(connection: Connection, project_id: str, server_id: str,
                         tool: str) -> Optional[str]:
    row = connection.execute(
        text("SELECT id FROM decisions WHERE project_id = :p AND status = 'pending' "
             "AND recommendation->>'action' = :a AND recommendation->>'server_id' = :sid "
             "AND recommendation->>'tool' = :tool ORDER BY created_at DESC LIMIT 1"),
        {"p": project_id, "a": TOOL_CHANGE_ACTION, "sid": server_id, "tool": tool},
    ).first()
    return str(row[0]) if row is not None else None


def _open_tool_change_decision(connection: Connection, project_id: str, server_id: str,
                               decision: dict[str, Any]) -> str:
    """ONE OPEN CARD PER QUARANTINED TOOL. A tool that changed again while its card waits gets
    that card rewritten (question and hashes are baseline -> now), so the person never approves
    a definition older than the one the server now sends."""
    rec = {**decision["recommendation"], "action": "review_tool_change"}
    existing = _pending_tool_change(connection, project_id, server_id, str(rec["tool"]))
    if existing is None:
        return create_blocking_decision(connection, project_id, None, decision["question"], rec,
                                        {}, "tool_schema_changed", risk_tier=2)
    prior = connection.execute(
        text("SELECT recommendation FROM decisions WHERE id = :id"), {"id": existing},
    ).scalar()
    prior = _loads(prior, {}) or {}
    merged = {**prior, **rec, "occurrences": int(prior.get("occurrences") or 1) + 1}
    connection.execute(
        text("UPDATE decisions SET question = :q, recommendation = CAST(:r AS JSONB), "
             "updated_at = now() WHERE id = :id"),
        {"q": decision["question"], "r": json.dumps(merged), "id": existing})
    return existing


def _tool_entry_update(connection: Connection, project_id: str, server_id: str, tool: str,
                       change: Callable[[dict[str, Any]], Optional[dict[str, Any]]]
                       ) -> Optional[dict[str, Any]]:
    """Rewrite one stored tool entry under a row lock. ``change`` returns the new entry, or
    None to leave the list as it is. Returns the entry as it was before."""
    row = connection.execute(
        text("SELECT tools FROM mcp_servers WHERE id = :id AND project_id = :p FOR UPDATE"),
        {"id": server_id, "p": project_id},
    ).first()
    if row is None:
        raise McpServerError("MCP server not found.")
    tools = _loads(row[0], []) or []
    before = None
    out = []
    for entry in tools:
        if isinstance(entry, dict) and entry.get("name") == tool and before is None:
            before = dict(entry)
            replaced = change(dict(entry))
            out.append(replaced if replaced is not None else entry)
        else:
            out.append(entry)
    if before is not None:
        connection.execute(
            text("UPDATE mcp_servers SET tools = CAST(:t AS JSONB), updated_at = now() "
                 "WHERE id = :id AND project_id = :p"),
            {"t": json.dumps(out), "id": server_id, "p": project_id})
    return before


def tool_change_server_id(connection: Connection, project_id: str,
                          recommendation: dict[str, Any]) -> str:
    """The server a "Tool changed" card is about. Cards raised before BOSSAPP-818 carry only the
    server's name, so that is looked up; '' when the server is gone."""
    sid = str(recommendation.get("server_id") or "")
    if sid:
        return sid
    found = find_mcp_server(connection, project_id, str(recommendation.get("server") or ""))
    return str(found["id"]) if found else ""


class ToolChangedAgain(McpServerError):
    """The tool's definition is no longer the one the decision showed. Not retryable."""

    retryable = False


def accept_tool_change(connection: Connection, project_id: str, server_id: str, tool: str, *,
                       actor: str, schema_sha256: Optional[str] = None,
                       description_sha256: Optional[str] = None,
                       decision_id: Optional[str] = None) -> bool:
    """A person approved a "Tool changed" decision: the quarantine is cleared, the definition
    the card showed becomes the accepted one, and the entry records who reviewed it and when.

    Refused (ToolChangedAgain) when the stored hashes are not the ones the card showed — the
    server changed the tool again after the person looked. False when there is nothing to clear
    (the tool is gone, or the quarantine was already cleared)."""
    from datetime import datetime, timezone

    stamp = datetime.now(timezone.utc).isoformat()
    cleared: dict[str, bool] = {"done": False}

    def _clear(entry: dict[str, Any]) -> Optional[dict[str, Any]]:
        if not is_quarantined(entry):
            return None
        if ((schema_sha256 and entry.get("schema_sha256") != schema_sha256)
                or (description_sha256 and entry.get("description_sha256") != description_sha256)):
            raise ToolChangedAgain(
                f"{tool} changed again after this card was raised; the card now open for it "
                "shows the current definition.")
        for key in QUARANTINE_KEYS:
            entry.pop(key, None)
        entry["reviewed_by"] = actor
        entry["reviewed_at"] = stamp
        cleared["done"] = True
        return entry

    _tool_entry_update(connection, project_id, server_id, tool, _clear)
    if cleared["done"]:
        emit_event(connection, project_id, "mcp.tool_change_accepted", actor, "mcp_server",
                   server_id, {"tool": tool, "decision_id": decision_id,
                               "schema_sha256": schema_sha256,
                               "description_sha256": description_sha256})
    return cleared["done"]


def refuse_tool_change(connection: Connection, project_id: str, server_id: str, tool: str, *,
                       actor: str, decision_id: Optional[str] = None) -> None:
    """A person rejected a "Tool changed" decision: the quarantine STAYS (a later probe cannot
    lift it) and the tool is turned Off, so no agent is offered it or may call it."""
    from datetime import datetime, timezone

    stamp = datetime.now(timezone.utc).isoformat()

    def _refuse(entry: dict[str, Any]) -> dict[str, Any]:
        entry["quarantine"] = entry.get("quarantine") or "ask"
        entry["quarantine_refused_by"] = actor
        entry["quarantine_refused_at"] = stamp
        return entry

    _tool_entry_update(connection, project_id, server_id, tool, _refuse)
    set_tool_policy(connection, project_id, server_id, tool, "off", actor=actor)
    emit_event(connection, project_id, "mcp.tool_change_refused", actor, "mcp_server",
               server_id, {"tool": tool, "decision_id": decision_id})


def record_reachability_quietly(
    connection: Connection,
    project_id: str,
    server: dict[str, Any],
    *,
    reachable: bool,
    tools: Optional[list[dict[str, Any]]] = None,
    error: Optional[str] = None,
) -> None:
    """Record a probe made in passing — by a run, not by a screen — inside a savepoint.

    A run that happened to discover a server is down must not itself fail because writing that
    down failed; the run's own work is what matters there.

    The caller's ``server`` dict is given the list that was stored, so a quarantine this very
    probe opened applies to what the run offers and calls next (BOSSAPP-818) — the run read
    the server before the probe.
    """
    try:
        with connection.begin_nested():
            stored = record_reachability(connection, project_id, str(server.get("id") or ""),
                                         reachable=reachable, tools=tools, error=error)
    except Exception:  # noqa: BLE001
        return
    if stored is not None:
        server["tools"] = stored


def known_unreachable(server: dict[str, Any],
                      max_age_seconds: int = REACHABILITY_FRESH_SECONDS) -> bool:
    """Whether a probe in the last minute found this server down — so a caller can skip it
    rather than pay the timeout again."""
    if str(server.get("last_error") or "").startswith(("CredentialUnavailable:", "CredentialNeedsReauth:")):
        return False  # Earlier versions cached one person's sign-in failure as a server outage.
    return server.get("reachable") is False and not _stale(server, max_age_seconds)


def _stale(server: dict[str, Any], max_age_seconds: int) -> bool:
    checked = server.get("last_checked_at")
    if not checked or max_age_seconds <= 0:
        return True
    from datetime import datetime, timezone

    try:
        when = datetime.fromisoformat(str(checked))
    except ValueError:
        return True
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - when).total_seconds() > max_age_seconds


def servers_with_tools(
    begin: Callable[[], ContextManager[Connection]],
    settings: Any,
    project_id: str,
    *,
    enabled_only: bool = False,
    max_age_seconds: int = REACHABILITY_FRESH_SECONDS,
    server_id: Optional[str] = None,
    test_endpoint: bool = False,
) -> list[dict[str, Any]]:
    """Every server with its tools and whether it answered, probing only what is stale.

    THE ONE READ every screen and the builder use. The Capabilities screen and the custom-step
    builder each probed every server on every load, inline, and kept nothing — so the same dead
    server cost a 6-second wait per screen per load and no screen could say when it was last
    seen. Probes happen OUTSIDE a transaction (``begin`` is called twice, briefly), because a
    network call held inside one keeps a database connection waiting on a remote server.
    """
    with begin() as connection:
        servers = list_mcp_servers(connection, project_id, enabled_only=enabled_only)
        if server_id:
            servers = [s for s in servers if s["id"] == server_id]
        stale = [s for s in servers if s["enabled"] and _stale(s, max_age_seconds)]
        signed: dict[str, Any] = {}
        endpoints = {}
        endpoint_results = {}
        # EACH SERVER'S OWN ALLOWANCE (audit C-03), read while the transaction is open.
        allowed = {s["id"]: mcp_allow_patterns(connection, project_id, server_id=s["id"])
                   for s in stale}
        for server in stale:
            if (test_endpoint and server["transport"] != "stdio"
                    and (server["url"].startswith("https://") or server.get("auth", {}).get("type") == "oauth"
                         or server.get("credential_policy") in ("per_user", "per_agent"))):
                try:
                    enforce_mcp_url_allowlist(connection, project_id, server["url"], settings=settings)
                except McpUrlNotAllowed:
                    endpoint_results[server["id"]] = {"ok": False, "message": "Blocked by the MCP URL allowlist"}
                    continue
                # THE ANONYMOUS ENDPOINT CHECK GOES THROUGH THE SSRF GUARD TOO (audit C-03), with
                # this server's own allowance; metadata never. A private address this server is
                # allowed is probed the signed way below (the anonymous check is public-only).
                refused = _guard_refusal(server["url"], allowed[server["id"]])
                if refused:
                    endpoint_results[server["id"]] = {"ok": False, "message": refused[:500]}
                    continue
                from . import outbound_guard

                if outbound_guard.destination_kind(server["url"]) != "private":
                    endpoints[server["id"]] = server["url"]
                    continue
            try:
                signed[server["id"]] = auth_headers(connection, settings, project_id, server)
            except Exception as error:  # noqa: BLE001 — a token that cannot be read is the result
                signed[server["id"]] = error
    from .connection_credentials import CredentialUnavailable

    personal_errors: dict[str, str] = {}
    found: dict[str, dict[str, Any]] = {}
    from .mcp_oauth import McpOAuthError, endpoint_check

    for sid, url in endpoints.items():
        try:
            endpoint_results[sid] = endpoint_check(url)
        except (McpOAuthError, OSError, ValueError) as error:
            endpoint_results[sid] = {"ok": False, "message": _said(error, url)[:500]}
    for server in stale:
        if server["id"] in endpoint_results:
            continue
        headers = signed.get(server["id"])
        if isinstance(headers, CredentialUnavailable) and server.get("credential_policy") != "shared":
            personal_errors[server["id"]] = _said(headers)
            continue
        if isinstance(headers, Exception):
            found[server["id"]] = {"reachable": False, "tools": [],
                                   "error": f"Token unavailable: {_said(headers)}"[:500]}
            continue
        if server_id and server.get("credential_policy") == "per_user":
            found[server["id"]] = probe(settings, server["url"], headers=headers,
                                        timeout=settings.mcp_personal_read_timeout_seconds,
                                        **_allowance(allowed.get(server["id"])))
        else:
            found[server["id"]] = probe(settings, server["url"], headers=headers,
                                        **_allowance(allowed.get(server["id"])))
    if found:
        with begin() as connection:
            for sid, result in found.items():
                record_reachability(connection, project_id, sid, reachable=result["reachable"],
                                    tools=result["tools"], error=result["error"])
            servers = [s for s in list_mcp_servers(connection, project_id,
                                                   enabled_only=enabled_only)
                       if not server_id or s["id"] == server_id]
    for server in servers:
        if server["id"] in endpoint_results:
            server["endpoint_check"] = endpoint_results[server["id"]]
        if server["id"] in personal_errors:
            server.update(reachable=False, last_error=personal_errors[server["id"]])
            server["status_note"] = personal_errors[server["id"]]
    return servers


# --------------------------------------------------------------------------- #
# Calling a tool                                                                #
# --------------------------------------------------------------------------- #

#: The longest a personal read may wait IN TOTAL, retry included. Its caller's transaction stays
#: open meanwhile, and the database ends a transaction idle for 300 s.
PERSONAL_READ_CEILING_SECONDS = 240


def _personal_read_timeout(settings, server, tool_name):
    if server.get("credential_policy") == "per_user" and tool_tier(
            server, tool_name, _declared_tier(server, tool_name)) == 0:
        return min(settings.mcp_personal_read_timeout_seconds, PERSONAL_READ_CEILING_SECONDS)
    return None


class PersonalReadDeferred(RuntimeError):
    """A personal read is already in progress or its wait window has ended."""

    retryable = False


def _personal_read_slots() -> int:
    """How many personal reads may wait on a person at once in this process.

    A personal read can wait up to BOSS_MCP_PERSONAL_READ_TIMEOUT_SECONDS for the person to
    finish a provider sign-in, and its caller's database connection stays checked out the whole
    time. Unbounded, a handful of slow sign-ins exhausted the pool for everything else; the cap
    is a quarter of the pool (pool + overflow), at least one, and never above the setting."""
    import os

    def _int(name: str, default: int) -> int:
        try:
            return int(os.environ.get(name) or default)
        except ValueError:
            return default

    pool = _int("BOSS_DB_POOL_SIZE", 5) + _int("BOSS_DB_MAX_OVERFLOW", 10)
    return max(1, min(_int("BOSS_MCP_PERSONAL_READS_MAX", 2), pool // 4))


_PERSONAL_READS = threading.BoundedSemaphore(_personal_read_slots())


def call_tool_with_receipt(connection: Connection, settings: Any, project_id: str,
                           server: dict[str, Any], tool_name: str, inputs: dict[str, Any],
                           **kwargs: Any) -> dict[str, Any]:
    """:func:`_call_tool_with_receipt`, with a long personal read admitted only while a slot is
    free (:func:`_personal_read_slots`): a read that cannot get one is deferred at once, before
    any receipt is written, instead of holding another connection."""
    if _personal_read_timeout(settings, server, tool_name) is None:
        return _call_tool_with_receipt(connection, settings, project_id, server, tool_name,
                                       inputs, **kwargs)
    if not _PERSONAL_READS.acquire(blocking=False):
        raise PersonalReadDeferred("Other personal reads are waiting on a sign-in right now. "
                                   "Try again in a minute.")
    try:
        return _call_tool_with_receipt(connection, settings, project_id, server, tool_name,
                                       inputs, **kwargs)
    finally:
        _PERSONAL_READS.release()


def _call_tool_with_receipt(
    connection: Connection,
    settings: Any,
    project_id: str,
    server: dict[str, Any],
    tool_name: str,
    inputs: dict[str, Any],
    *,
    dedupe_key: str,
    tenant_scope: tuple[str, str],
    created_by_job_id: Optional[str] = None,
    approved_by: Optional[str] = None,
    approval_about: Optional[dict[str, Any]] = None,
    agent: Optional[str] = None,
    principal: Optional[str] = None,
    policy_context: Optional[dict[str, Any]] = None,
    # BOSSAPP-847: whose CREDENTIAL the call carries (an identity object for
    # auth_headers) — distinct from `principal`, the audit row's acting-identity string.
    credential_principal: Any = None,
    transient_read: bool = False,
    # BOSSAPP-1520: the workflow step attempt this call serves (step_attempt.StepAttempt), or
    # None. Sent as the call's MCP `_meta` and as X-BOSS-Step-Id / X-BOSS-Attempt /
    # Idempotency-Key headers, so the tool can deduplicate a retried step on its own side.
    step_attempt: Any = None,
    # v1.5.3: write the receipt and the audit rows in their OWN short transactions (a pending
    # receipt before the call, its outcome after), never holding a second database connection
    # across the upstream call. For a transient read whose caller keeps one transaction open
    # across many reads; the skill runtime then settles against a receipt it can see.
    record_apart: bool = False,
) -> dict[str, Any]:
    """The one EFFECT of calling an MCP tool: a receipt, the call, and the receipt settled.

    THE BACKSTOP FOR THE REVIEW RULE (:func:`needs_person`). Every road to an MCP tool ends
    here, so this is where an unreviewed server's tool is refused unless ``approved_by`` names
    an APPROVED decision in this project ABOUT this call (``approval_about``, see
    :func:`approval_stands`) — the agent run's resume decision, or the workflow step's gate.
    The gates upstream (agent_loop, the catalogue, resolve_risk) are what make that decision
    exist; this makes a road that skips them fail closed with a sentence instead
    of running unattended. Round-2 review found two such roads (an authored mcp_tool skill and
    a custom step) after the rule had been written at one call site.

    Shared by the agent loop's MCP tools (`agent_loop._invoke_mcp_skill`) and the authored
    `mcp_tool` skill executor, so a tool reached either way leaves the same evidence and is
    deduplicated the same way. Permission, budget and retry are NOT here — they belong to
    SkillRuntimeService, which both callers go through.

    A transport failure also records the server as unreachable, so the screens learn about a
    dead server from the run that hit it rather than from the next person who opens them.

    Each road also appends one tool_call_audit row. A missing table is not swallowed. A
    delivered result is screened for prompt injection first (BOSSAPP-822,
    :func:`tool_result_screen.screen_result`) and its verdict is on that row (``screen``).
    The row names WHO (BOSSAPP-819): ``agent`` is the caller's actor (the agent's role, the
    skill's caller), ``principal`` the identity it acts as — the caller's, else the one in
    effect (identity.lineage.current: the run's person or agent principal).

    THE ORDERED TOOL POLICY (BOSSAPP-815, :func:`tool_policy_engine.decide`) is asked here, in
    place of the bare Allow / Ask / Off read: a rule may deny, ask or rate-limit, an "Always
    allow" may let a tier 0-1 Ask tool run, and no rule lifts Off, the tier floor or a
    quarantine. ``policy_context`` names who is calling ({role_key, workflow_id, run_id}) so an
    agent- or workflow-scoped rule applies. The audit row carries the REAL matched ids; when a
    rule or a ceiling decided, the explanation rides on the row's ``screen`` as ``policy``.
    """
    from .mcp_client import MCPClient
    from .receipts import ReceiptService
    from .tool_policy_engine import context_for, decide

    if transient_read and tool_tier(server, tool_name, _declared_tier(server, tool_name)) != 0:
        raise ValueError("Only tier-zero reads may omit the result from the receipt.")
    about = approval_about if isinstance(approval_about, dict) else {}
    who = policy_context if isinstance(policy_context, dict) else {}
    decided: dict[str, Any] = {}

    from contextlib import contextmanager
    from sqlalchemy.engine import Engine as _Engine

    apart = bool(record_apart) and isinstance(getattr(connection, "engine", None), _Engine)

    @contextmanager
    def _recording():
        """Where a receipt or audit row is written: its own short transaction (committed at
        once, the connection back in the pool before any network I/O) when ``apart``."""
        if apart:
            with connection.engine.begin() as own:
                yield own
        else:
            yield connection

    audit_agent = (str(agent or "").strip()
                   or str((policy_context or {}).get("role_key") or "").strip()
                   or "mcp_registry")
    audit_principal = str(principal or "").strip() or acting_principal()

    def _audit_tool_call(outcome: str, decision: str, *, latency_ms: int = 0,
                         screen: Optional[dict[str, Any]] = None) -> None:
        ids = list(decided.get("matched_policy_ids") or [])
        if not ids and decision in ("allow", "ask", "off"):
            ids = [decision]
        if decided and (decided.get("rule_id") or any(i.startswith("guard:") for i in ids)):
            screen = {**(screen or {}), "policy": {
                "decision": decided.get("decision"), "rule_id": decided.get("rule_id"),
                "explanation": decided.get("explanation")}}
            if decided.get("refusal"):
                # A spent rate limit (BOSSAPP-868): the audit row keeps the structured refusal.
                screen["policy"]["reason"] = decided.get("reason")
                screen["policy"]["refusal"] = decided.get("refusal")
        from .self_telemetry import metrics_count_tool_call

        metrics_count_tool_call(outcome)  # BOSSAPP-867: a no-op unless /metrics is on
        with _recording() as on:
            record_tool_call(
                on,
                project_id=project_id,
                run_id=str(about.get("run_id") or who.get("run_id") or "") or None,
                agent=audit_agent,
                principal=audit_principal,
                server_id=server.get("id") if isinstance(server.get("id"), str) else None,
                tool=tool_name,
                arguments=inputs if isinstance(inputs, dict) else {},
                decision=decision,
                matched_policy_ids=ids,
                decision_id=approved_by,
                outcome=outcome,
                latency_ms=latency_ms,
                screen=screen,
            )

    def _screened(delivered: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        # THE INJECTION SCREEN (BOSSAPP-822, tool_result_screen): every result this door hands
        # back is screened before anyone reads it. A hit is still delivered, marked untrusted
        # (a loud first key the model reads), and the verdict lands on the audit row.
        return screen_result(connection, settings, project_id, delivered,
                             ref=str(delivered.get("receipt_id") or tool_name))

    org_id_scope = tenant_scope[0] if tenant_scope and len(tenant_scope) >= 1 else None
    try:
        enforce_mcp_url_allowlist(
            connection,
            project_id,
            str(server.get("url") or ""),
            org_id=org_id_scope,
            transport=str(server.get("transport") or "http"),
            settings=settings,
        )
    except McpUrlNotAllowed:
        _audit_tool_call("refused", "url_not_allowed")
        raise

    if needs_person(server) and not approval_stands(connection, project_id, approved_by,
                                                    approval_about):
        _audit_tool_call("refused", "unreviewed")
        raise McpServerUnreviewed(_refusal(tool_name, server, approved_by))
    # THE OPERATOR'S POLICY (spec E7 + BOSSAPP-815), the backstop for every road like the review:
    # an Off tool never runs, a denied call never runs, an Ask call runs only with a person's
    # approval about this call. A QUARANTINED tool is Ask whatever it was set to (BOSSAPP-818);
    # its mark is read from the row as it stands now, not from a server dict a caller loaded
    # before a probe changed it — so the decision reads the STORED tool list.
    decided.update(decide(
        context_for(_with_stored_tools(connection, project_id, server), tool_name, inputs,
                    project_id=project_id,
                    run_id=str(who.get("run_id") or about.get("run_id") or "") or None,
                    role_key=str(who.get("role_key") or about.get("role_key") or "") or None,
                    workflow_id=str(who.get("workflow_id") or about.get("workflow_id") or "")
                    or None),
        connection=connection, record=True))
    policy = {"allow": "allow", "ask": "ask"}.get(decided["decision"], "off")
    if decided["decision"] == "deny" and decided.get("reason") == "off":
        _audit_tool_call("refused", "off")
        raise McpToolOff(f"Did not call {tool_name}: it is turned off for "
                         f"'{server.get('name')}' in Skills & MCP.")
    if decided["decision"] == "deny":
        _audit_tool_call("refused", "deny")
        if decided.get("reason") == "rate_limited":
            refusal = decided.get("refusal") or {}
            raise McpToolRateLimited(
                f"Did not call {tool_name} on '{server.get('name')}': {decided['explanation']} "
                f"Try again in {refusal.get('retry_after_seconds') or 'a while'}s.", refusal)
        raise McpToolDenied(f"Did not call {tool_name} on '{server.get('name')}': "
                            f"{decided['explanation']}")
    if policy == "ask" and not approval_stands(connection, project_id, approved_by,
                                               approval_about):
        _audit_tool_call("refused", "ask")
        raise McpServerUnreviewed(
            f"Did not call {tool_name}: it is set to ask a person each time, and this call "
            "carried no approval about it.")
    if str(approved_by or "").strip() and not approved_arguments_match(
        connection, project_id, approved_by, tool_name, inputs,
    ):
        _audit_tool_call("refused", "arguments")
        raise McpArgumentsChanged(
            f"Did not call {tool_name}: arguments do not match the approved call."
        )
    # Whose credential: the caller's principal when it names one, else the run's (BOSSAPP-847).
    headers = auth_headers(connection, settings, project_id, server, tool_name,
                           **({"principal": credential_principal} if credential_principal is not None else {}))
    org_id, workspace_id = tenant_scope
    receipts = ReceiptService()
    with _recording() as on:
        receipt, created = receipts.create_or_reuse(
            on,
            org_id,
            workspace_id,
            project_id,
            dedupe_key,
            "mcp.tool.call",
            {
                "server_id": server["id"],
                "server": server["name"],
                "tool": tool_name,
                "data_boundary": server.get("data_boundary") or "internal",
            },
            inputs,
            created_by_job_id=created_by_job_id,
            data_boundary=server.get("data_boundary") or "internal",
        )
    if not created:
        if receipt.get("status") == "succeeded":
            delivered, verdict = _screened({
                "output": receipt.get("result") or {},
                "receipt_id": receipt["id"],
                "actual_cost_usd_micros": 0,
                "deduplicated": True,
            })
            _audit_tool_call("deduplicated", policy, screen=verdict)
            return delivered
        raise RuntimeError(
            f"MCP effect receipt already exists with status {receipt.get('status')}"
        )
    personal_read_timeout = _personal_read_timeout(settings, server, tool_name)
    started = time.monotonic()
    try:
        # OPT-IN CALL METADATA (BOSSAPP-873): X-BOSS-Run-Id / X-BOSS-Agent / traceparent, only
        # when the server's headers policy forwards them; empty (nothing sent) otherwise.
        from . import mcp_headers_policy as hp
        from .self_telemetry import tool_span

        run_ref = str(who.get("run_id") or about.get("run_id") or "") or None
        agent_ref = audit_agent if audit_agent != "mcp_registry" else None
        # BOSS'S OWN TRACE (BOSSAPP-867): an execute_tool span around the call (a no-op when
        # tracing is off); a forwarded traceparent names this span.
        with tool_span(str(server.get("name") or ""), tool_name, run_id=run_ref,
                       agent=agent_ref):
            server_policy = hp.read(connection, project_id, str(server.get("id") or ""))
            forwarded = hp.call_headers(server_policy, run_id=run_ref, agent=agent_ref)
            # A STEP'S ATTEMPT, UNDER THE SAME POLICY. The idempotency key is always sent — it
            # is opaque (step_attempt.opaque_key) and the one thing a tool needs to deduplicate
            # a retried step. BOSS's run and step ids, as headers or `_meta`, only where the
            # server opted into run metadata (`forward: [run_id]`), like X-BOSS-Run-Id above.
            step_meta: dict[str, Any] = {}
            if step_attempt is not None:
                ids = "run_id" in (server_policy.get("forward") or [])
                forwarded = {**forwarded, **step_attempt.headers(forward_ids=ids)}
                step_meta = {"meta": step_attempt.meta(forward_ids=ids)}
            allowed = mcp_allow_patterns(connection, project_id, server_id=server.get("id"))
            from .mcp_client import allowing

            client = allowing(MCPClient(settings, timeout=personal_read_timeout,
                                        call_timeout=personal_read_timeout)
                              if personal_read_timeout else MCPClient(settings), allowed)
            try:
                output = client.call_tool(
                    server["url"], tool_name, inputs, headers=headers,
                    **({"call_headers": forwarded} if forwarded else {}), **step_meta)
            except Exception as refused:  # noqa: BLE001 — only a 401 on OAuth is retried
                # AN OAUTH TOKEN THE SERVER REFUSED EARLY (revoked, rotated, clock skew) is
                # refreshed once and the call made again: a 401 means it did not run. The
                # vault only refreshed on its own clock, so the call failed until expiry.
                if not _oauth_refused(refused, connection, project_id, server):
                    raise
                headers = auth_headers(connection, settings, project_id, server,
                                       rejected=headers, tool_name=tool_name, principal=credential_principal)
                if personal_read_timeout is not None:
                    # A LATE 401 GETS WHAT IS LEFT of the one wait, never a fresh one: two full
                    # waits outlived the database's idle-in-transaction limit.
                    left = personal_read_timeout - (time.monotonic() - started)
                    if left < 1:
                        raise PersonalReadDeferred("Timed out waiting for your connector. Finish any "
                                                   "open provider sign-in, then try again.")
                    client = allowing(MCPClient(settings, timeout=left, call_timeout=left),
                                      allowed)
                try:
                    output = client.call_tool(
                        server["url"], tool_name, inputs, headers=headers,
                        **({"call_headers": forwarded} if forwarded else {}), **step_meta)
                except Exception as again:  # noqa: BLE001
                    if not _oauth_refused(again, connection, project_id, server):
                        raise
                    # Refused again with the token just refreshed: never a refresh per call.
                    from .connection_credentials import refused_after_refresh

                    refused_after_refresh(
                        connection, project_id, server,
                        **({} if credential_principal is None
                           else {"principal": credential_principal}))
    except Exception as exc:
        from .mcp_client import failed_call as _failed_call

        _said_failure = _failed_call(exc, str(server.get("url") or ""))
        with _recording() as on:
            receipts.mark_failed(
                on,
                receipt["id"],
                # `code: unknown_outcome` is the structured mark durable_operations reads first: a
                # call that may have run is never classified from words.
                {"type": type(exc).__name__, "message": str(exc),
                 **({"code": "unknown_outcome"}
                    if getattr(_said_failure, "outcome", None) == "unknown_outcome" else {})},
            )
        import httpx

        timed_out = isinstance(exc, httpx.ReadTimeout)
        bridge_busy = (getattr(exc, "code", None) == -32002
                       and "no request was queued" in str(exc).lower())
        deferred = personal_read_timeout is not None and (timed_out or bridge_busy)
        if not deferred and _is_transport_failure(exc):
            record_reachability_quietly(connection, project_id, server, reachable=False,
                                        error=_said(exc, str(server.get("url") or ""))[:500])
        _audit_tool_call(
            "failed", policy, latency_ms=max(0, int((time.monotonic() - started) * 1000))
        )
        if deferred:
            detail = ("Timed out waiting for your connector. Finish any open provider sign-in, then try again."
                      if timed_out else str(exc))
            raise PersonalReadDeferred(detail) from exc
        # IN WORDS, WITH THE NEXT STEP (BOSSAPP-1476): the agent, the run and the gateway all
        # read str(exc). It used to be httpx's own text ("Client error '401 Unauthorized' for
        # url ... For more information check: https://developer.mozilla.org/...").
        from .mcp_client import failed_call

        plain = failed_call(exc, str(server.get("url") or ""))
        if plain is exc:
            raise
        raise plain from exc
    elapsed_ms = max(0, int((time.monotonic() - started) * 1000))
    with _recording() as on:
        receipts.mark_succeeded(
            on,
            receipt["id"],
            f"{server['id']}:{tool_name}",
            _transient_receipt(output) if transient_read else (output if isinstance(output, dict) else {"value": output}),
        )
    delivered, verdict = _screened({
        "output": output,
        "receipt_id": receipt["id"],
        "actual_cost_usd_micros": 0,
    })
    _audit_tool_call("succeeded", policy, latency_ms=elapsed_ms, screen=verdict)
    return delivered


def _transient_receipt(output: Any) -> dict[str, Any]:
    """What a TRANSIENT READ's receipt keeps (ent review #4): never the samples (they belong
    in the caller's own retained store), but proof of exactly what was read — the sha256 and
    byte size of the output's canonical JSON — so an auditor can match a stored copy to it."""
    import hashlib
    import json as _json

    try:
        body = _json.dumps(output, sort_keys=True, separators=(",", ":"), default=str).encode()
    except (TypeError, ValueError):
        body = repr(output).encode()
    return {"transient_read": True, "sha256": hashlib.sha256(body).hexdigest(),
            "bytes": len(body)}


def _refusal(tool_name: str, server: dict[str, Any], approved_by: Optional[str]) -> str:
    """What a run records when the backstop refuses — and what to do, which depends on whether
    an approval was carried at all.

    Round-3 review: the one sentence ended "approve it when BOSS asks", and a product workflow's
    ``kind: skill`` step reaches the tool through a ``skill.execute`` job that carries no
    approval — so an operator who had just approved the step's gate was told to approve it.
    A road with no approval in hand cannot be fixed by approving; the server has to be
    reviewed."""
    if not str(approved_by or "").strip():
        return (f"Did not call {tool_name}: {unreviewed_sentence(server)} This call reached "
                "the server without a person's approval attached, so approving does not "
                "release it here: mark the server Reviewed, then run it again.")
    return (f"Did not call {tool_name}: {unreviewed_sentence(server)} The approval this call "
            f"carried ({approved_by}) is not an approved decision about this run or step. "
            "Approve the request BOSS raised for it, or mark the server Reviewed, then run it "
            "again.")


def call_tool_unattended(
    settings: Any,
    server: dict[str, Any],
    tool_name: str,
    inputs: dict[str, Any],
    *,
    timeout: Optional[float] = None,
    headers: Optional[dict[str, str]] = None,
    connection: Optional[Connection] = None,
    project_id: Optional[str] = None,
    org_id: Optional[str] = None,
) -> Any:
    """Call a REGISTERED server's tool where no person is present to ask and no receipt is
    kept — the meeting's shared research crawl.

    Round-3 review: the meeting research phase called the registered 'web-intel' server with
    ``MCPClient.call_tool`` directly, skipping :func:`needs_person`. Once a server's URL could be
    edited and chat could register servers, an operator could re-point web-intel (or delete it
    and register another 'web-intel'), and every meeting then sent its URL to that server and
    fed the reply into every persona prompt, with nobody asked. There is no one to ask on this
    road, so an unreviewed server is simply refused: the caller records
    :func:`unreviewed_sentence` and carries on without the tool.

    Every call to a registry server's tool goes through this module — this function or
    :func:`call_tool_with_receipt`. The enforcing test
    (test_an_unreviewed_server_never_runs_unattended) fails on a ``.call_tool(`` anywhere else
    in shipping code, apart from a named allowlist of clients whose URL comes from deployment
    configuration rather than the registry.
    """
    from .mcp_client import MCPClient

    enforce_mcp_url_allowlist(
        connection,
        project_id or server.get("project_id"),
        str(server.get("url") or ""),
        org_id=org_id,
        transport=str(server.get("transport") or "http"),
        settings=settings,
    )
    if needs_person(server):
        raise McpServerUnreviewed(unreviewed_sentence(server))
    if tool_policy(server, tool_name, _declared_tier(server, tool_name)) != "allow":
        # Nobody is present on this road to ask, so Ask is refused like Off.
        raise McpToolOff(f"Did not call {tool_name}: it is not set to run without asking.")
    allowed = mcp_allow_patterns(connection, project_id or server.get("project_id"), org_id=org_id,
                                 server_id=server.get("id"))
    from .mcp_client import allowing

    client = allowing(MCPClient(settings) if timeout is None else MCPClient(
        settings, timeout=timeout, call_timeout=timeout), allowed)
    # BOSS's own sign-in for a row it seeded (R5-2: bound to the row, never the URL). The
    # meeting crawl, the AML / DQ samples, service-desk incidents and the web-search key test
    # all call built-ins on this road.
    from .mcp_auth import seeded_row_headers

    return client.call_tool(server["url"], tool_name, inputs,
                            headers=seeded_row_headers(server, headers or {}))


def _with_stored_tools(connection: Connection, project_id: str,
                       server: dict[str, Any]) -> dict[str, Any]:
    """A copy of ``server`` whose tool list (where the quarantine marks live) is the stored one
    right now. A server with no row (a caller's own dict) is returned as it is, and so is one
    whose row cannot be read: the read is inside a savepoint, and its failure falls back to the
    caller's own list (never to less than that list says)."""
    sid = server.get("id")
    if not isinstance(sid, str) or not sid:
        return server
    try:
        with connection.begin_nested():
            row = connection.execute(
                text("SELECT tools FROM mcp_servers WHERE id = :id AND project_id = :p"),
                {"id": sid, "p": project_id},
            ).first()
    except Exception:  # noqa: BLE001 — the caller's own list still applies
        return server
    if row is None:
        return server
    tools = _loads(row[0], [])
    return {**server, "tools": tools if isinstance(tools, list) else []}


def declares_not_read_only(server: dict[str, Any], tool_name: str) -> bool:
    """Does the tool's own MCP annotation say it is NOT read-only (readOnlyHint false, or
    destructiveHint true)? Such a claim may only raise its tier: nothing automatic makes it 0."""
    for tool in server.get("tools") or []:
        if isinstance(tool, dict) and tool.get("name") == tool_name:
            annotations = tool.get("annotations") or {}
            if isinstance(annotations, dict):
                return (annotations.get("readOnlyHint") is False
                        or annotations.get("destructiveHint") is True)
    return False


def _declared_tier(server: dict[str, Any], tool_name: str) -> Any:
    """The tier a server's last tool list said this tool claims, if any (it may only raise).
    A tool that says it is not read-only claims at least tier 1."""
    for tool in server.get("tools") or []:
        if isinstance(tool, dict) and tool.get("name") == tool_name:
            annotations = tool.get("annotations") or {}
            claimed = tool.get("risk_tier", annotations.get("risk_tier")
                               if isinstance(annotations, dict) else None)
            if claimed is None and declares_not_read_only(server, tool_name):
                return 1
            return claimed
    return None


def _oauth_refused(error: BaseException, connection: Connection, project_id: str,
                   server: dict[str, Any]) -> bool:
    """A 401 from a server whose sign-in is OAuth (a token BOSS can refresh)."""
    try:
        import httpx
    except Exception:  # noqa: BLE001
        return False
    if not (isinstance(error, httpx.HTTPStatusError) and error.response.status_code == 401):
        return False
    return str(_raw_auth(connection, project_id, str(server.get("id") or "")).get("type")
               or "") == "oauth"


def _is_transport_failure(error: BaseException) -> bool:
    try:
        import httpx

        return isinstance(error, (httpx.TransportError,))
    except Exception:  # noqa: BLE001
        return False
