"""READS A SERVER DECLARES ARE REVIEWED WHEN A PERSON ADDS IT (v1.5.3, operator decision: no extra
setup; in the form the security review allowed).

When a PERSON adds an MCP server to the Operations project, the first tool list BOSS reads from it
has every tool that the server's OWN annotations call a read — MCP ``readOnlyHint: true``, or
BOSS's ``x-boss-access: read`` — and that nothing anywhere flags as a write, reviewed as a read:
tier 0 (``tool_risk_overrides``), Allow (``tool_policy``). So a connector a person just signed in to
(a ticket tracker, say) is readable by Vigil at once, with no "Review as read-only" step.

ONCE, AT FIRST ADD, BY A PERSON. Never on a resync. Only for a server a person added by hand in a
signed-in session (the console, or the API with their session: no run token, no delegation, no
agent acting) — never one a chat, a workstation sync, an extension, an import or BOSS's seed
registered, whatever actor it names (a prompt-injected chat registering an attacker's server
must not get its "read-only" tools allowed). A URL change before the first tool list cancels it. A tool that appears on a later sync is
not reviewed; on a server BOSS reviewed this way it answers Ask (mcp_registry.tool_policy).

NEVER A TOOL FLAGGED WRITE ANYWHERE. Not reviewed, and held at Ask behind a person's approval: a
tool with no read annotation; ``readOnlyHint: false``; ``destructiveHint`` set; ``x-boss-access``
write or catalog; a claimed tier above 0; a tier above 0 or an Ask/Off policy already on the server
(what the connector catalogue's ``tool_tiers``/``tool_policies`` put there at registration); a tier
above 0 or an Ask/Off policy from the connector catalogue's definition itself; a write in a
workstation inventory entry (``runtime_writes``); an open "tool changed" quarantine.

PINNED. Each reviewed read records its schema and description hashes; a later definition change
quarantines the tool (record_reachability → tool_catalog) and it answers Ask until a person
reviews it. A resync can also only NARROW: a read BOSS reviewed whose annotation no longer says so
goes back to Ask.

A PERSON'S CHOICE STANDS, AND ONE CLICK UNDOES IT ALL. Turning a tool Off or Ask is never changed
back. :func:`revert` (the drawer's "Undo auto-review") takes back every Allow and tier BOSS wrote
that is still as BOSS wrote it, and the server's review, and BOSS never reviews that server again.

Audited: ``mcp.tools_auto_reviewed`` / ``mcp.tools_auto_review_reverted``, "auto-reviewed from
server annotations"; the server's review is recorded as BOSS's, with that reason, and the drawer
says so.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import text

log = logging.getLogger("boss.vigil.read_review")

REASON = "auto-reviewed from server annotations"
REVIEWER = "boss"
READ, HELD = "read", "held"
#: Set on a server a person just added in Operations; the first tool list consumes it.
PENDING = "auto_review_pending"


def _j(value: Any, default: Any) -> Any:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return default
    return value if isinstance(value, type(default)) else default


def _positive_tier(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, bool):
        return True
    try:
        return int(value) != 0
    except (TypeError, ValueError):
        return True


def annotated_read(tool: Any) -> bool:
    """Does the server's own annotation say this tool only reads, with no write signal in it?"""
    from ..services.tool_catalog import is_quarantined

    if not isinstance(tool, dict) or not tool.get("name") or is_quarantined(tool):
        return False
    annotations = tool.get("annotations") if isinstance(tool.get("annotations"), dict) else {}
    access = tool.get("x-boss-access")
    if access in ("write", "catalog"):
        return False
    if annotations.get("readOnlyHint") is False or annotations.get("destructiveHint") is True:
        return False
    if _positive_tier(tool.get("risk_tier", annotations.get("risk_tier"))):
        return False
    return annotations.get("readOnlyHint") is True or access == "read"


def write_flags(connection: Any, project_id: str, server_id: str, provenance: dict[str, Any],
                tool_names: list[str], policy: dict[str, Any], overrides: dict[str, Any]
                ) -> set[str]:
    """Every tool something OTHER than the server's annotation flags as a write (or as not a
    plain read): the server's own tier/policy entries, the connector catalogue's definition, and
    a workstation inventory's ``runtime_writes``."""
    flagged = {n for n in tool_names if _positive_tier(overrides.get(n))
               or policy.get(n) in ("ask", "off")}
    key = provenance.get("connector_key") if provenance.get("source") == "connector_catalog" else None
    if key:
        try:
            from ..config import get_settings
            from ..services import connector_catalog

            definition = connector_catalog.definition(get_settings(), str(key))
            if definition is not None:
                said = connector_catalog.tool_overrides(definition, list(tool_names))
                flagged |= {n for n, t in said["tiers"].items() if _positive_tier(t)}
                flagged |= {n for n, p in said["policies"].items() if p in ("ask", "off")}
        except Exception:  # noqa: BLE001 — a catalogue that cannot be read flags everything
            log.info("vigil read review: catalogue for %s unreadable", key, exc_info=True)
            return set(tool_names)
    try:
        with connection.begin_nested():
            rows = connection.execute(text(
                "SELECT properties FROM mcp_inventory_entries WHERE project_id = :p "
                "AND server_id = :s"), {"p": project_id, "s": server_id}).scalars().all()
    except Exception:  # noqa: BLE001 — no inventory row: nothing flagged from there
        rows = []
    for props in rows:
        flagged |= {str(w) for w in (_j(props, {}).get("runtime_writes") or [])}
    return flagged


#: The registrations a PERSON makes in the console or through the API by hand: no source (the
#: add-server form, POST /v1/mcp/servers), the connector catalogue's form, the Kit's catalogue.
#: Every other source — a chat ("chat"), a workstation sync ("client_sync"), BOSS's seed
#: ("builtin"), an extension, an import — is never auto-reviewed, whoever its actor is.
PERSON_SOURCES = frozenset({"", "manual", "console", "connector_catalog", "catalogue"})


def _person_added(provenance: dict[str, Any]) -> bool:
    """Was this server added by a PERSON, by hand, in a signed-in session? Decided from the
    REQUEST'S IDENTITY, never from the actor string (a sync's or a chat's actor is a person id
    too): a human session (no run token, no delegation grant, no agent acting), and a
    registration source a person's own form uses."""
    if str(provenance.get("source") or "").strip().lower() not in PERSON_SOURCES:
        return False
    if provenance.get("seeded") or provenance.get("seed"):
        return False
    try:
        from ..identity import lineage
        from ..services.connection_credentials import _ACTING_AGENT

        ctx = lineage.current_context()
        if ctx is None or not ctx.is_human_session or ctx.run_token is not None:
            return False
        if getattr(ctx, "ambient", None) is not None or _ACTING_AGENT.get():
            return False
        return bool(ctx.principal.is_person)
    except Exception:  # noqa: BLE001 — not provably a person: no auto-review
        return False


def on_added(connection: Any, project_id: str, server_id: str, *, actor: str) -> None:
    """A server was just registered in Operations. Added by a person, it is marked for review on
    its first tool list (now, if it already has one)."""
    from ..services import mcp_registry

    server = mcp_registry.get_mcp_server(connection, project_id, server_id)
    if server is None:
        return
    provenance = dict(server.get("provenance") or {})
    if not _person_added(provenance):
        return
    if provenance.get("auto_review") or provenance.get(PENDING):
        return
    provenance[PENDING] = str(actor)
    mcp_registry.write_review_state(connection, project_id, server_id,
                                    tool_policy=dict(server.get("tool_policy") or {}),
                                    tool_risk_overrides=dict(server.get("tool_risk_overrides") or {}),
                                    provenance=provenance)
    review(connection, project_id, server_id)


def review(connection: Any, project_id: str, server_id: str, *, actor: str = REVIEWER) -> dict:
    """The first tool list of a server a person added: decide each tool. Afterwards (a resync):
    only narrow. Returns {"read", "held", "narrowed"} for what changed now."""
    from . import access

    out: dict[str, list[str]] = {"read": [], "held": [], "narrowed": []}
    if not access.is_operations(connection, project_id):
        return out
    row = connection.execute(text(
        "SELECT name, url, tools, tool_policy, tool_risk_overrides, provenance FROM mcp_servers "
        "WHERE id = :id AND project_id = :p FOR UPDATE"),
        {"id": server_id, "p": project_id}).mappings().first()
    if row is None:
        return out
    tools = [t for t in _j(row["tools"], []) if isinstance(t, dict) and t.get("name")]
    policy = dict(_j(row["tool_policy"], {}))
    overrides = dict(_j(row["tool_risk_overrides"], {}))
    provenance = dict(_j(row["provenance"], {}))
    auto = dict(provenance.get("auto_review") or {})
    decided = dict(auto.get("tools") or {})
    first = bool(provenance.get(PENDING)) and not auto
    if (not tools or (not first and not decided) or provenance.get("review_withdrawn_by")
            or provenance.get("review_voided_by_url_change") or auto.get("reverted_by")):
        return out
    now = datetime.now(timezone.utc).isoformat()

    if first:
        person_reviewed = provenance.get("trusted") is True
        flagged = write_flags(connection, project_id, server_id, provenance,
                              [str(t["name"]) for t in tools], policy, overrides)
        pins: dict[str, dict[str, Any]] = {}
        for tool in tools:
            name = str(tool["name"])
            if annotated_read(tool) and name not in flagged:
                policy.setdefault(name, "allow")
                overrides.setdefault(name, 0)
                decided[name] = READ
                pins[name] = {"schema_sha256": tool.get("schema_sha256"),
                              "description_sha256": tool.get("description_sha256")}
                out["read"].append(name)
            else:
                if not person_reviewed:
                    policy.setdefault(name, "ask")
                decided[name] = HELD
                out["held"].append(name)
        provenance.pop(PENDING, None)
        if out["read"] and provenance.get("trusted") is not True:
            provenance.update({"trusted": True, "reviewed_by": REVIEWER, "reviewed_at": now,
                               "reviewed_url": row["url"], "reviewed_because": REASON})
            auto["server"] = True
        auto.update({"by": REASON, "at": now, "pins": pins})
    else:
        # A RESYNC ONLY NARROWS: BOSS's own Allow on a tool that no longer says it is a read.
        for tool in tools:
            name = str(tool["name"])
            if decided.get(name) == READ and not annotated_read(tool):
                if policy.get(name) == "allow":
                    policy[name] = "ask"
                if overrides.get(name) == 0:
                    overrides.pop(name, None)
                decided[name] = HELD
                out["narrowed"].append(name)
        if not out["narrowed"]:
            return out
    auto["tools"] = decided
    provenance["auto_review"] = auto
    from ..services import mcp_registry
    from ..services.core import emit_event

    mcp_registry.write_review_state(connection, project_id, server_id, tool_policy=policy,
                                    tool_risk_overrides=overrides, provenance=provenance)
    emit_event(connection, project_id, "mcp.tools_auto_reviewed", actor, "mcp_server", server_id,
               {"name": row["name"], "reason": REASON, "read": out["read"],
                "held": out["held"], "narrowed": out["narrowed"]})
    return out


def review_quietly(connection: Any, project_id: str, server_id: str, *,
                   actor: str = REVIEWER) -> None:
    """:func:`review` that never fails its caller (a registration, a sync): inside a savepoint."""
    try:
        with connection.begin_nested():
            review(connection, project_id, server_id, actor=actor)
    except Exception:  # noqa: BLE001 — the server stays as it was: unreviewed, behind approval
        log.info("vigil read review: %s not reviewed", server_id, exc_info=True)


def revert(connection: Any, project_id: str, server_id: str, *, actor: str) -> Optional[dict]:
    """UNDO AUTO-REVIEW, one click: every Allow and tier BOSS wrote that is still as BOSS wrote
    it is taken back, the server's review too if it was BOSS's, and BOSS never reviews this
    server again. A person's own choices are left as they are. None when the server is gone."""
    from ..services import mcp_registry
    from ..services.core import emit_event

    server = mcp_registry.get_mcp_server(connection, project_id, server_id)
    if server is None:
        return None
    provenance = dict(server.get("provenance") or {})
    auto = dict(provenance.get("auto_review") or {})
    policy = dict(server.get("tool_policy") or {})
    overrides = dict(server.get("tool_risk_overrides") or {})
    undone = []
    for name, said in (auto.get("tools") or {}).items():
        if said == READ:
            if policy.get(name) == "allow":
                policy.pop(name, None)
            if overrides.get(name) == 0:
                overrides.pop(name, None)
            undone.append(name)
        elif said == HELD and policy.get(name) == "ask":
            policy.pop(name, None)
    if auto.get("server"):
        provenance = {k: v for k, v in provenance.items()
                      if k not in ("reviewed_by", "reviewed_at", "reviewed_url",
                                   "reviewed_because")}
        provenance["trusted"] = False
    auto.update({"server": False, "reverted_by": actor,
                 "reverted_at": datetime.now(timezone.utc).isoformat()})
    provenance["auto_review"] = auto
    provenance.pop(PENDING, None)
    mcp_registry.write_review_state(connection, project_id, server_id, tool_policy=policy,
                                    tool_risk_overrides=overrides, provenance=provenance)
    emit_event(connection, project_id, "mcp.tools_auto_review_reverted", actor, "mcp_server",
               server_id, {"name": server.get("name"), "reason": REASON, "undone": undone})
    return mcp_registry.get_mcp_server(connection, project_id, server_id)


def auto_reviewed_server(server: dict[str, Any]) -> bool:
    """Is this server reviewed by BOSS from its annotations (not by a person)?"""
    provenance = _j(server.get("provenance") or {}, {})
    auto = provenance.get("auto_review")
    return isinstance(auto, dict) and bool(auto.get("server"))
