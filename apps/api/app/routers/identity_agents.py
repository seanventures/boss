"""Agents, delegation, tokens and connections: the identity API stream S3 owns (IDENTITY.md §10).

    GET  /.well-known/boss-jwks.json                 public keys only (active + retiring)
    POST /v1/identity/token                          RFC 8693 exchange; run renewal
    POST /v1/identity/introspect                     the egress service credential only (A40)
    POST /v1/identity/spawn                          the run supervisor: an actor assertion for a child run
    POST /v1/identity/credentials/github             JIT fallback, policy-gated (A59)
    /v1/identity/agents…                             Passports: read, ceiling, rules, suspend, resume, revoke
    /v1/identity/delegations…, /me/delegations…      grants: list, create (people only), revoke, cascade preview
    /v1/identity/connections…, /me/connections…      vaulted connections: list, disconnect

Identity comes only from the verified credential (session, key or run token) — never from a body
field. Error bodies name a code, never an exception's text or a secret.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from boss_engine.identity import P, PublicReason, Scope, authenticated, permit, public
from boss_engine.identity import cascade, consent, delegation, grants, passports, signing_keys, tokens, vault
from boss_engine.identity.authn import AuthnError
from boss_engine.identity.delegation import CascadeTrigger, GrantRequest, TokenExchangeRequest

PROVIDER_LABELS = {"github": "GitHub"}


class NoPublicOrigin(Exception):
    """No origin to send a provider back to: BOSS_PUBLIC_URL unset and none bound at the claim."""


def _callback_url(request: Request, provider: str) -> str:
    """Where the provider sends the person back: the PUBLIC origin (BOSS_PUBLIC_URL, else the one
    bound at the claim) — never the Host this request was addressed to (H2). Behind the console
    that Host is the API's internal address (http://api:8000 on compose), which no browser can
    reach: Connect GitHub never came back (R2)."""
    import os

    from boss_engine.identity.authn_support import origin_of, public_origin

    base = origin_of(os.environ.get("BOSS_PUBLIC_URL") or "")
    if not base:
        with _engine().begin() as db:
            base = public_origin(db)
    if not base:
        raise NoPublicOrigin()
    return f"{base.rstrip('/')}/v1/identity/me/connections/{provider}/callback"


TOKEN_FIELDS = ("grant_type", "subject_token", "subject_token_type", "actor_token", "actor_token_type",
                "audience", "scope", "requested_token_type")


def _engine():
    from boss_engine.db import get_engine

    return get_engine()


def _ctx(request: Request):
    """The request's AuthContext from its ONE verified credential (S1's authenticate)."""
    existing = getattr(request.state, "identity", None)
    if existing is not None:
        return existing
    from ..identity_guard import request_auth

    ctx = request_auth(request)
    if ctx is None:
        raise AuthnError("unauthenticated", 401)
    return ctx


def _err(code: str, status: int, **extra: Any) -> JSONResponse:
    headers = {}
    if extra.get("retry_after"):
        headers["Retry-After"] = str(extra.pop("retry_after"))
    if status == 401:
        headers["WWW-Authenticate"] = 'DPoP error="invalid_token"'
    body = {"error": code, **{k: v for k, v in extra.items() if v is not None}}
    return JSONResponse(status_code=status, content=body, headers=headers or None)


def _map(exc: Exception) -> JSONResponse:
    if isinstance(exc, tokens.TokenError):
        return _err(exc.code, exc.status, retry_after=exc.retry_after)
    if isinstance(exc, AuthnError):
        return _err(exc.code, exc.status)
    if isinstance(exc, grants.GrantRefused):
        return _err(exc.code, exc.status, **{k: v for k, v in exc.detail.items() if k in ("permission", "permissions", "agent", "project", "repo", "max_days")})
    if isinstance(exc, passports.PassportError):
        return _err(exc.code, exc.status, **{k: v for k, v in exc.detail.items() if k in ("permission", "key", "provider", "message")})
    if isinstance(exc, vault.VaultError):
        return _err(exc.code if exc.status < 500 else "vault_error", exc.status)
    if isinstance(exc, PermissionError):
        return _err("forbidden", 403)
    raise exc


def _hue(principal_id: str) -> int:
    import hashlib

    return int(hashlib.sha256(principal_id.encode()).hexdigest()[:4], 16) % 12


def _names(db, ids) -> dict[str, str]:
    from sqlalchemy import text

    ids = [i for i in ids if i]
    if not ids:
        return {}
    rows = db.execute(text("SELECT id, display_name FROM identity_principals WHERE id = ANY(:i)"), {"i": list(ids)}).all()
    return {r[0]: r[1] for r in rows}


_STATUS = {"active": "active", "suspended": "paused", "revoked": "revoked", "expired": "expired"}


def _grants_json(gs, db) -> list[dict[str, Any]]:
    """The console's `Delegation` (apps/web/lib/identity/types.ts) for many grants: names, last
    use and last run in one statement each, never per grant (BOSSAPP-1538)."""
    from sqlalchemy import text

    gs = [g for g in gs if g is not None]
    if not gs:
        return []
    ids = [g.id for g in gs]
    names = _names(db, sorted({p for g in gs for p in (g.user_principal_id, *g.agent_ids)}))
    last_used = dict(db.execute(text("SELECT id, last_used_at FROM identity_delegation_grants WHERE id = ANY(:g)"),
                                {"g": ids}).all())
    last_run = dict(db.execute(text(
        "SELECT DISTINCT ON (grant_id) grant_id, run_id FROM identity_run_credentials WHERE grant_id = ANY(:g) "
        "ORDER BY grant_id, issued_at DESC"), {"g": ids}).all())
    out = []
    for g in gs:
        gh = grants.github_resources(g)
        loc = grants.local_resources(g)
        last = last_used.get(g.id)
        person = names.get(g.user_principal_id, g.user_principal_id)
        out.append({
            "id": g.id, "kind": "task" if g.task_run_id else "standing",
            "user": {"id": g.user_principal_id, "name": person.split(" ")[0], "hue": _hue(g.user_principal_id)},
            "agents": [{"id": a, "name": names.get(a, a)} for a in g.agent_ids],
            "label": g.purpose or "acting for me", "permissions": sorted(g.permissions), "projects": list(g.project_ids),
            "github": ({"repos": list(gh.get("repos") or []), "contents": gh.get("contents"),
                        "pull_requests": gh.get("pull_requests"),
                        "ref_rule": "boss/*" if gh.get("contents") == "write" else None,
                        "as_user": bool(gh.get("as_user"))} if gh else None),
            # Repositories on this machine the grant covers (BOSSAPP-1163; grants.local_resources).
            "local": ({"repos": list(loc.get("repos") or [])} if loc.get("repos") else None),
            "subdelegation": {"allowed": g.allow_subdelegation, "to": list(g.allowed_children)},
            "max_depth": g.max_depth, "created_at": g.created_at.isoformat(),
            "expires_at": g.expires_at.isoformat() if g.expires_at else None, "purpose": g.purpose or None,
            "status": _STATUS.get(g.status.value, g.status.value),
            "last_used_at": last.isoformat() if last else None, "last_used_run": last_run.get(g.id),
            "task_run_id": g.task_run_id,
        })
    return out


def _grant_json(g, db) -> dict[str, Any]:
    """The console's `Delegation` for one grant (the same shape the lists answer)."""
    return _grants_json([g], db)[0]


# ---- Passports: one identity per role (BOSSAPP-1538) ------------------------------------------------
#
# Identity › Agents lists IDENTITIES, not the per-project seats copied into every project: a seat
# merged into its role's identity (identity_agent_aliases, identity/agent_merge.py) is not listed.
# A page is a FIXED set of statements whatever the org holds — page, ceilings, grant counts,
# projects, totals, by-role summary, project filter — never one per agent.

LIST_LIMIT, LIST_MAX = 50, 200
LIST_STATUSES = ("active", "suspended", "revoked", "never_used", "unsponsored")

#: Every agent principal with a Passport, its last run and its sponsor (the shared FROM).
_AGENTS = (
    "FROM identity_principals p JOIN identity_agent_passports a ON a.agent_id = p.id "
    "LEFT JOIN identity_agent_last_run lr ON lr.agent_id = p.id "
    "LEFT JOIN identity_principals sp ON sp.id = a.sponsor_principal_id "
    "WHERE p.org_id = :o AND p.kind = 'agent' ")
_NOT_ALIAS = "AND NOT EXISTS (SELECT 1 FROM identity_agent_aliases x WHERE x.agent_id = p.id) "
#: The seats (project, role) each identity works in: its own, and every seat merged into it.
_SEATS = ("SELECT coalesce(x.canonical_agent_id, r.agent_id) AS ident, r.project_id, r.agent_id AS seat "
          "FROM roles r LEFT JOIN identity_agent_aliases x ON x.agent_id = r.agent_id WHERE r.agent_id IS NOT NULL")


class BadListQuery(ValueError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _like(q: str) -> str:
    return "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _filters(q: Optional[str], role: Optional[str], project: Optional[str], status: Optional[str],
             params: dict[str, Any], *, with_role: bool = True) -> str:
    sql = ""
    if q:
        params["q"] = _like(q.strip()[:100])
        sql += "AND (p.display_name ILIKE :q OR a.role_key ILIKE :q) "
    if role and with_role:
        params["role"] = role
        sql += "AND a.role_key = :role "
    if project:
        params["project"] = project
        sql += f"AND EXISTS (SELECT 1 FROM ({_SEATS}) s WHERE s.ident = p.id AND s.project_id = :project) "
    if status:
        if status not in LIST_STATUSES:
            raise BadListQuery("bad_status")
        sql += {"active": "AND p.status = 'active' ", "suspended": "AND p.status = 'suspended' ",
                "revoked": "AND p.status = 'revoked' ",
                "never_used": "AND lr.last_run_at IS NULL AND p.status <> 'revoked' ",
                "unsponsored": "AND sp.id IS NULL "}[status]
    return sql


def _cursor(after: Optional[str]) -> Optional[tuple[str, str]]:
    import base64
    import json

    if not after:
        return None
    try:
        name, agent = json.loads(base64.urlsafe_b64decode(after.encode() + b"==").decode())
        return str(name), str(agent)
    except Exception as exc:  # noqa: BLE001 — anything but our own cursor
        raise BadListQuery("bad_cursor") from exc


def _next_cursor(name: str, agent: str) -> str:
    import base64
    import json

    return base64.urlsafe_b64encode(json.dumps([name, agent]).encode()).decode().rstrip("=")


_ROW = ("SELECT p.id, p.display_name, p.status, p.org_id, a.role_key, a.sponsor_principal_id, a.ceiling_preset, "
        "a.can_spawn, a.allowed_children, a.max_depth, a.autonomous, a.external_ceiling, a.version, a.reissued_from, "
        "lr.last_run_at, sp.id AS sponsor_id, sp.display_name AS sponsor_name, "
        "EXISTS (SELECT 1 FROM identity_role_bindings b WHERE b.subject_type = 'principal' AND b.subject_id = sp.id "
        "  AND b.role_id = 'arl_owner' AND b.scope_type = 'org') AS sponsor_is_owner, "
        "(SELECT count(*) FROM identity_principals p2 JOIN identity_agent_passports a2 ON a2.agent_id = p2.id "
        "  WHERE p2.org_id = p.org_id AND p2.kind = 'agent' AND a2.role_key = a.role_key "
        "  AND p2.display_name = p.display_name AND p2.status <> 'revoked' "
        "  AND NOT EXISTS (SELECT 1 FROM identity_agent_aliases x2 WHERE x2.agent_id = p2.id)) > 1 AS shared_name ")


def _rows_json(db, org_id: str, rows) -> list[dict[str, Any]]:
    """Each row in the console's `Passport` shape, its ceilings, grant counts and projects read in
    ONE statement each for all the rows."""
    from sqlalchemy import text

    ids = [r["id"] for r in rows]
    if not ids:
        return []
    ceilings: dict[str, list[str]] = {i: [] for i in ids}
    for agent, key in db.execute(text("SELECT agent_id, permission_key FROM identity_agent_ceilings "
                                      "WHERE agent_id = ANY(:i) ORDER BY permission_key"), {"i": ids}).all():
        ceilings[agent].append(key)
    grant_counts = dict(db.execute(text(
        "SELECT ag, count(*) FROM identity_delegation_grants g, unnest(g.agent_ids) ag "
        "WHERE g.org_id = :o AND g.status = 'active' AND ag = ANY(:i) GROUP BY ag"), {"o": org_id, "i": ids}).all())
    projects: dict[str, list[dict[str, str]]] = {i: [] for i in ids}
    for ident, pid, name in db.execute(text(
            f"SELECT DISTINCT s.ident, s.project_id, pr.name FROM ({_SEATS}) s JOIN projects pr ON pr.id = s.project_id "
            "WHERE s.ident = ANY(:i) ORDER BY pr.name, s.project_id"), {"i": ids}).all():
        projects[ident].append({"id": pid, "name": name})
    facts = _project_facts(db, sorted({p["id"] for ps in projects.values() for p in ps}))
    out = []
    for r in rows:
        mine = projects[r["id"]]
        name = r["display_name"]
        if r["shared_name"] and len(mine) <= 1:
            # Two identities of one role under one name: say which one this is.
            name = f"{name} ({mine[0]['name'] if mine else 'no project'})"
        sponsor = ({"id": r["sponsor_id"], "name": r["sponsor_name"], "hue": _hue(r["sponsor_id"]),
                    "owner": bool(r["sponsor_is_owner"])} if r["sponsor_id"] else None)
        out.append({
            "id": r["id"], "agent_id": r["id"], "name": name, "role_key": r["role_key"],
            "title": (r["ceiling_preset"] or "agent").replace("_", " ").capitalize(), "sponsor": sponsor,
            "ceiling_preset": r["ceiling_preset"], "ceiling": ceilings[r["id"]],
            "external_ceiling": dict(r["external_ceiling"] or {}), "can_spawn": r["can_spawn"],
            "allowed_children": list(r["allowed_children"] or ()), "max_depth": r["max_depth"],
            "autonomous": r["autonomous"], "status": r["status"], "sealed": r["version"] > 1,
            "active_grants": int(grant_counts.get(r["id"], 0)),
            "last_run_at": r["last_run_at"].isoformat() if r["last_run_at"] else None,
            "lineage": [], "version": r["version"], "reissued_from": r["reissued_from"],
            "projects": {"count": len(mine), "first": mine[:3]},
            "project": mine[0] if len(mine) == 1 else None,
            # EVERY project it works in, archived or not and when it last saw work (G11): the
            # Agents page groups by project and hides archived and quiet ones behind a toggle.
            "project_list": [{**p, **facts.get(p["id"], {})} for p in mine],
        })
    return out


def _project_facts(db, project_ids: list[str]) -> dict[str, dict[str, Any]]:
    """{project id: {archived, last_activity_at}} in one statement: archived when `archived_at`
    is set; last activity is the newest build, workflow run or meeting (else its creation)."""
    from sqlalchemy import text

    if not project_ids:
        return {}
    rows = db.execute(text(
        "SELECT pr.id, pr.archived_at IS NOT NULL AS archived, GREATEST(pr.created_at, "
        "(SELECT max(c.updated_at) FROM code_task_runs c WHERE c.project_id = pr.id), "
        "(SELECT max(w.updated_at) FROM workflow_runs w WHERE w.project_id = pr.id), "
        "(SELECT max(m.updated_at) FROM meetings m WHERE m.project_id = pr.id)) AS last_activity_at "
        "FROM projects pr WHERE pr.id = ANY(:p)"), {"p": project_ids}).mappings().all()
    return {r["id"]: {"archived": bool(r["archived"]),
                      "last_activity_at": r["last_activity_at"].isoformat() if r["last_activity_at"] else None}
            for r in rows}


def list_page(db, org_id: str, *, limit: int = LIST_LIMIT, cursor: Optional[str] = None, q: Optional[str] = None,
              role: Optional[str] = None, project: Optional[str] = None,
              status: Optional[str] = None, group: Optional[str] = None) -> dict[str, Any]:
    """GET /v1/identity/agents: one page of identities, its totals, the org's counts, a by-role
    summary and the projects to filter by. Seven statements, whatever the org holds.

    `group=role` pages ROLES instead (eight statements): one entry per role with how many
    identities it has and one of them to draw — so 29 unmerged copies of a role are one card,
    before an Owner confirms any merge."""
    from sqlalchemy import text

    if group not in (None, "", "role"):
        raise BadListQuery("bad_group")
    limit = max(1, min(int(limit or LIST_LIMIT), LIST_MAX))
    after = _cursor(cursor)
    params: dict[str, Any] = {"o": org_id}
    where = _filters(q, role, project, status, params)
    keyset = ""
    roles_page: list[Any] = []
    if group == "role":
        if after:
            params["an"], params["ai"] = after
            keyset = 'WHERE (g.name COLLATE "C", g.role_key COLLATE "C") > (CAST(:an AS TEXT) COLLATE "C", CAST(:ai AS TEXT) COLLATE "C") '
        roles_page = db.execute(text(
            "SELECT g.*, count(*) OVER () AS roles_total FROM (SELECT a.role_key, min(p.display_name COLLATE \"C\") AS name, "
            "count(*) AS agents, count(*) FILTER (WHERE p.status = 'active') AS active, "
            "count(*) FILTER (WHERE p.status = 'suspended') AS suspended, "
            "(array_agg(p.id ORDER BY (p.status = 'active') DESC, p.created_at, p.id))[1] AS rep "
            + _AGENTS + _NOT_ALIAS + where + "GROUP BY a.role_key) g " + keyset
            + 'ORDER BY g.name COLLATE "C", g.role_key COLLATE "C" LIMIT :n'), {**params, "n": limit + 1}).mappings().all()
        more = len(roles_page) > limit
        roles_page = roles_page[:limit]
        rows = db.execute(text(_ROW + _AGENTS + "AND p.id = ANY(:reps)"),
                          {"o": org_id, "reps": [r["rep"] for r in roles_page]}).mappings().all() if roles_page else []
        by_id = {r["id"]: r for r in rows}
        rows = [by_id[r["rep"]] for r in roles_page if r["rep"] in by_id]
    else:
        if after:
            params["an"], params["ai"] = after
            keyset = 'AND (p.display_name COLLATE "C", p.id COLLATE "C") > (CAST(:an AS TEXT) COLLATE "C", CAST(:ai AS TEXT) COLLATE "C") '
        rows = db.execute(text(
            _ROW + _AGENTS + _NOT_ALIAS + where + keyset
            + 'ORDER BY p.display_name COLLATE "C", p.id COLLATE "C" LIMIT :n'), {**params, "n": limit + 1}).mappings().all()
        more = len(rows) > limit
        rows = rows[:limit]
    totals = db.execute(text(
        "SELECT count(*) FILTER (WHERE true " + where + ") AS total, "
        "count(*) FILTER (WHERE p.status <> 'revoked') AS all_, "
        "count(*) FILTER (WHERE p.status = 'active') AS active, "
        "count(*) FILTER (WHERE p.status = 'suspended') AS suspended, "
        "count(*) FILTER (WHERE p.status = 'revoked') AS revoked, "
        "count(*) FILTER (WHERE lr.last_run_at IS NULL AND p.status <> 'revoked') AS never_used, "
        "count(*) FILTER (WHERE sp.id IS NULL) AS unsponsored " + _AGENTS + _NOT_ALIAS), params).mappings().one()
    role_params: dict[str, Any] = {"o": org_id}
    role_where = _filters(q, None, project, status, role_params, with_role=False)
    by_role = db.execute(text(
        "SELECT a.role_key, min(p.display_name) AS name, count(DISTINCT p.id) AS agents, "
        "count(DISTINCT s.project_id) AS projects, count(DISTINCT p.id) FILTER (WHERE p.status = 'active') AS active "
        + _AGENTS.replace("WHERE p.org_id", f"LEFT JOIN ({_SEATS}) s ON s.ident = p.id WHERE p.org_id")
        + _NOT_ALIAS + role_where + "GROUP BY a.role_key ORDER BY min(p.display_name), a.role_key"),
        role_params).mappings().all()
    projects = db.execute(text(
        "SELECT pr.id, pr.name FROM projects pr JOIN workspaces w ON w.id = pr.workspace_id WHERE w.org_id = :o "
        "AND EXISTS (SELECT 1 FROM roles r WHERE r.project_id = pr.id AND r.agent_id IS NOT NULL) "
        "ORDER BY pr.name, pr.id"), {"o": org_id}).mappings().all()
    agents = _rows_json(db, org_id, rows)
    extra: dict[str, Any] = {}
    if group == "role":
        reps = {a["id"]: a for a in agents}
        projects_by_role = {r["role_key"]: int(r["projects"]) for r in by_role}
        extra["roles"] = [{"role_key": r["role_key"], "name": r["name"], "agents": int(r["agents"]),
                           "active": int(r["active"]), "suspended": int(r["suspended"]),
                           "projects": projects_by_role.get(r["role_key"], 0), "agent": reps.get(r["rep"])}
                          for r in roles_page]
        extra["roles_total"] = int(roles_page[0]["roles_total"]) if roles_page else 0
        next_cursor = _next_cursor(roles_page[-1]["name"], roles_page[-1]["role_key"]) if more and roles_page else None
    else:
        next_cursor = _next_cursor(rows[-1]["display_name"], rows[-1]["id"]) if more and rows else None
    return {
        **extra,
        "agents": agents, "total": int(totals["total"]), "limit": limit,
        "next_cursor": next_cursor,
        "counts": {"all": int(totals["all_"]), "active": int(totals["active"]),
                   "suspended": int(totals["suspended"]), "revoked": int(totals["revoked"]),
                   "never_used": int(totals["never_used"]), "unsponsored": int(totals["unsponsored"])},
        "by_role": [{"role_key": r["role_key"], "name": r["name"], "agents": int(r["agents"]),
                     "projects": int(r["projects"]), "active": int(r["active"])} for r in by_role],
        "projects": [{"id": r["id"], "name": r["name"]} for r in projects],
    }


def _passport_json(p, db=None) -> dict[str, Any]:
    """The console's `Passport` (apps/web/lib/identity/types.ts) — with `db`, exactly the list's
    row for it (_rows_json), plus what only its own page shows: lineage (its merged copies'
    too), the projects it works in with each seat's customisation, and the merge record."""
    out = {"id": p.agent_id, "agent_id": p.agent_id, "name": p.role_key.capitalize(), "role_key": p.role_key,
           "title": (p.ceiling_preset or "agent").replace("_", " ").capitalize(), "sponsor": None,
           "ceiling_preset": p.ceiling_preset, "ceiling": sorted(p.ceiling), "external_ceiling": dict(p.external_ceiling),
           "can_spawn": p.can_spawn, "allowed_children": list(p.allowed_children), "max_depth": p.max_depth,
           "autonomous": p.autonomous, "status": p.status, "sealed": p.version > 1, "active_grants": 0,
           "last_run_at": None, "lineage": [], "version": p.version, "reissued_from": p.reissued_from}
    if db is None:
        return out
    from sqlalchemy import text

    from boss_engine.identity import agent_merge
    from boss_engine.identity import lineage as _lineage

    rows = db.execute(text(_ROW + _AGENTS + "AND p.id = :one"), {"o": p.org_id, "one": p.agent_id}).mappings().all()
    if rows:
        out = _rows_json(db, p.org_id, rows)[0]
    merged = agent_merge.aliases_of(db, p.agent_id)
    out["lineage"] = [{"at": e["at"], "event": e["label"], "detail": e["detail"]}
                      for e in _lineage.for_agent(db, p.org_id, p.agent_id, limit=10,
                                                  aliases=[m["agent_id"] for m in merged])["events"]]
    seats = db.execute(text(
        f"SELECT s.project_id, pr.name AS project_name, s.seat, r.display_name, r.identity_version, r.fingerprint "
        f"FROM ({_SEATS}) s JOIN roles r ON r.agent_id = s.seat JOIN projects pr ON pr.id = s.project_id "
        "WHERE s.ident = :a ORDER BY pr.name, s.project_id"), {"a": p.agent_id}).mappings().all()
    prints = [r["fingerprint"] for r in seats if r["fingerprint"]]
    # the role's usual definition: the fingerprint most seats share (none when no two share one)
    usual = max(set(prints), key=prints.count) if prints else None
    if usual is not None and prints.count(usual) < 2:
        usual = None
    out["works_in"] = [{"project": {"id": r["project_id"], "name": r["project_name"]}, "seat": r["seat"],
                        "name": r["display_name"], "version": r["identity_version"],
                        # skills, MCP servers or settings changed for this project only
                        "customised": bool(usual and r["fingerprint"] and r["fingerprint"] != usual)}
                       for r in seats]
    out["merged"] = merged
    return out


def _report_json(r) -> dict[str, Any]:
    """The console's `CascadePreview` {items, halts}, plus the raw `report`."""
    runs = list(r.runs_halted)
    children = [g for g in r.grants_revoked if g != r.target_id]
    items = [{"kind": "runs", "label": "Halts running agents",
              "detail": ", ".join(runs[:3]) + (f" and {len(runs) - 3} more" if len(runs) > 3 else "") or "none running",
              "count": len(runs)}]
    if r.run_tokens_revoked:
        items.append({"kind": "tokens", "label": "Revokes run tokens", "detail": f"{r.run_tokens_revoked} live tokens",
                      "count": r.run_tokens_revoked})
    if r.github_tokens_revoked and r.egress_credentials_revoked:
        items.append({"kind": "github", "label": "Revokes the GitHub token",
                      "detail": "installation tokens for the runs' repos", "count": r.egress_credentials_revoked})
    if children:
        items.append({"kind": "grants", "label": "Revokes the child grant" if len(children) == 1 else "Revokes child grants",
                      "detail": ", ".join(children[:3]), "count": len(children)})
    if r.grants_suspended:
        items.append({"kind": "grants", "label": "Pauses grants", "detail": ", ".join(r.grants_suspended[:3]),
                      "count": len(r.grants_suspended)})
    if r.schedules_paused:
        items.append({"kind": "schedules", "label": "Pauses a schedule" if len(r.schedules_paused) == 1 else "Pauses schedules",
                      "detail": ", ".join(r.schedules_paused[:3]), "count": len(r.schedules_paused)})
    return {"halts": len(runs), "items": items, "report": {
        "trigger": r.trigger.value, "target": r.target_id, "dry_run": r.dry_run,
        "grants_revoked": list(r.grants_revoked), "grants_suspended": list(r.grants_suspended),
        "run_tokens_revoked": r.run_tokens_revoked, "egress_credentials_revoked": r.egress_credentials_revoked,
        "github_tokens_revoked": r.github_tokens_revoked, "runs_halted": runs,
        "schedules_paused": list(r.schedules_paused), "passports_suspended": list(r.passports_suspended),
        "sessions_revoked": r.sessions_revoked}}


async def _form(request: Request) -> dict[str, str]:
    ctype = request.headers.get("content-type", "")
    if ctype.startswith("application/json"):
        data = await request.json()
    else:
        data = dict(await request.form())
    # Only the RFC 8693 fields are read. A client-supplied `act` or `boss_chain` is never a field
    # here: the chain is assembled from verified tokens alone (A44).
    return {k: str(data[k]) for k in TOKEN_FIELDS if isinstance(data, dict) and k in data and data[k] is not None}


def build_identity_agents_router() -> APIRouter:
    router = APIRouter(tags=["identity"])

    # ---- tokens ---------------------------------------------------------------------------------
    @router.get("/.well-known/boss-jwks.json")
    @public(reason=PublicReason.JWKS)
    def jwks_document():
        with _engine().begin() as db:
            doc = signing_keys.jwks_document(db=db)
        return JSONResponse(doc, headers={"Cache-Control": "public, max-age=300"})

    @router.get("/v1/agents/{agent_id}/jwks")
    @public(reason=PublicReason.JWKS)
    def agent_jwks(agent_id: str):
        """BOSSAPP-859: one agent's public signing keys (active + retired; never revoked), so a
        third party can check what the agent signed without calling BOSS for anything else."""
        from boss_engine.services import agent_identity, agent_keys

        if not agent_identity.AGENT_ID.fullmatch(agent_id or ""):
            return JSONResponse({"error": "not_found"}, status_code=404)
        with _engine().begin() as db:
            doc = agent_keys.jwks_for_agent(db, agent_id)
            if doc is not None:
                # P8b-9: the agent CA callers pin to reach this agent's VIP (§3.17.2).
                from boss_engine.services import agent_ca

                anchor = agent_ca.published_anchor(db)
                if anchor:
                    doc = {**doc, "boss_agent_ca": anchor}
        if doc is None:
            return JSONResponse({"error": "not_found"}, status_code=404)
        return JSONResponse(doc, headers={"Cache-Control": "public, max-age=300"})

    @router.post("/v1/identity/token")
    @public(reason=PublicReason.AUTH_ENDPOINT, verifier=tokens.exchange_token)
    async def token(request: Request):
        form = await _form(request)
        htu = str(request.url).split("?", 1)[0]
        proof = request.headers.get("dpop")
        from starlette.concurrency import run_in_threadpool

        def run():
            with _engine().begin() as db:
                if form.get("grant_type") == tokens.GRANT_TYPE_RENEW:
                    return tokens.renew_run_token(form.get("subject_token", ""), dpop_proof=proof, htm="POST",
                                                  htu=htu, db=db)
                if form.get("grant_type") != delegation.GRANT_TYPE_TOKEN_EXCHANGE:
                    raise tokens.TokenError("unsupported_grant_type", 400, "grant_type")
                req = TokenExchangeRequest(
                    subject_token=form.get("subject_token", ""), subject_token_type=form.get("subject_token_type", ""),
                    actor_token=form.get("actor_token", ""), actor_token_type=form.get("actor_token_type", ""),
                    audience=form.get("audience", ""), scope=frozenset(form.get("scope", "").split()),
                    requested_token_type=form.get("requested_token_type", delegation.TOKEN_TYPE_RUN),
                    dpop_proof=proof)
                return tokens.exchange_token(req, htm="POST", htu=htu, db=db)

        try:
            issued = await run_in_threadpool(run)
        except Exception as exc:  # noqa: BLE001
            return _map(exc)
        return JSONResponse({"access_token": issued.access_token, "issued_token_type": issued.issued_token_type,
                             "token_type": issued.token_type, "expires_in": issued.expires_in,
                             "scope": " ".join(sorted(issued.scope))},
                            headers={"Cache-Control": "no-store", "Pragma": "no-cache"})

    @router.post("/v1/identity/introspect")
    @public(reason=PublicReason.EGRESS_SERVICE_CREDENTIAL, verifier=tokens.egress_caller_ok)
    async def introspect(request: Request):
        # Never public in effect: only the egress service may ask (A40) — as sys_egress with its
        # boss_sak_ key, or with the legacy BOSS_EGRESS_SERVICE_KEY shared key.
        from starlette.concurrency import run_in_threadpool

        form = dict(await request.form()) if not request.headers.get("content-type", "").startswith(
            "application/json") else await request.json()

        def run():
            with _engine().begin() as db:
                if not tokens.egress_caller_ok(request.headers.get("authorization"),
                                               request.headers.get("x-boss-egress-key"), db=db,
                                               ip=request.client.host if request.client else None):
                    return None
                return tokens.introspect(str(form.get("token", "")), db=db)

        answer = await run_in_threadpool(run)
        if answer is None:
            return _err("unauthenticated", 401)
        return JSONResponse(answer, headers={"Cache-Control": "no-store"})

    @router.post("/v1/identity/spawn")
    @authenticated()
    async def spawn(request: Request):
        """The supervisor's half of spawn_subagent: an actor assertion for a child run of the CALLER's
        run, bound to the child's DPoP key. The exchange (and every check) happens at /token."""
        body = await request.json()
        try:
            ctx = _ctx(request)
            if ctx.run_token is None:
                return _err("run_token_required", 403)
            child_agent, child_name, child_jkt = str(body["child_agent"]), str(body["child_name"]), str(body["child_jkt"])
            if not child_name.replace("-", "").replace("_", "").isalnum():
                return _err("bad_child_name", 422)
            with _engine().begin() as db:
                assertion = tokens.mint_actor_assertion(
                    parent=ctx.run_token, child_agent_id=child_agent,
                    child_run_id=f"{ctx.run_token.task.run_id}/{child_name}", child_jkt=child_jkt, db=db)
        except KeyError:
            return _err("invalid_request", 400)
        except Exception as exc:  # noqa: BLE001
            return _map(exc)
        return JSONResponse({"actor_token": assertion, "actor_token_type": delegation.TOKEN_TYPE_ACTOR},
                            headers={"Cache-Control": "no-store"})

    @router.post("/v1/identity/credentials/github")
    @authenticated()
    def jit_github(request: Request):
        try:
            ctx = _ctx(request)
            if ctx.run_token is None:
                return _err("run_token_required", 403)
            with _engine().begin() as db:
                cred = vault.get_credential(vault.ConnectionRef("github", None), vault.CredentialPurpose.GITHUB_JIT,
                                            ctx=ctx, task=ctx.run_token.task, db=db)
        except Exception as exc:  # noqa: BLE001
            from boss_engine.identity import github_app

            if isinstance(exc, github_app.GitHubRefused):
                return _err(exc.code, exc.status)
            return _map(exc)
        return JSONResponse({"token": cred.token, "expires_at": cred.expires_at.isoformat(),
                             "scopes": sorted(cred.scopes)}, headers={"Cache-Control": "no-store"})

    # ---- Passports ----------------------------------------------------------------------------------
    @router.get("/v1/identity/agents")
    @permit(P.AGENT_PASSPORT_READ, scope=Scope.org())
    def list_agents(request: Request, limit: int = LIST_LIMIT, cursor: Optional[str] = None,
                    q: Optional[str] = None, role: Optional[str] = None, project: Optional[str] = None,
                    status: Optional[str] = None, group: Optional[str] = None):
        """One identity per role (BOSSAPP-1538): a page (`limit` <= 200, `cursor`), `q` on name or
        role, `role` / `project` / `status` filters, the totals and a by-role summary; `group=role`
        pages roles (one entry per role, its identities counted)."""
        ctx = _ctx(request)
        try:
            with _engine().begin() as db:
                return list_page(db, ctx.principal.org_id, limit=limit, cursor=cursor, q=q, role=role,
                                 project=project, status=status, group=group)
        except BadListQuery as exc:
            return _err(exc.code, 422)

    def _get_passport(agent_id: str, request: Request):
        from boss_engine.identity import agent_merge

        ctx = _ctx(request)
        with _engine().begin() as db:
            # A merged seat's id opens its role's identity (an old link, a run that named it).
            p = passports.get(agent_merge.identity_of(db, agent_id), db=db)
            if p is None or p.org_id != ctx.principal.org_id:
                return _err("not_found", 404)
            body = _passport_json(p, db)
            if p.agent_id != agent_id:
                body["resolved_from"] = agent_id
            return body

    @router.get("/v1/identity/agents/{agent_id}")
    @permit(P.AGENT_PASSPORT_READ, scope=Scope.org())
    def get_agent(agent_id: str, request: Request):
        return _get_passport(agent_id, request)

    @router.get("/v1/identity/agents/{agent_id}/passport")
    @permit(P.AGENT_PASSPORT_READ, scope=Scope.org())
    def get_agent_passport(agent_id: str, request: Request):
        return _get_passport(agent_id, request)

    async def _patch_passport(agent_id: str, request: Request):
        """One PATCH for everything a Passport holds: `ceiling`, `external_ceiling`, the spawn rules,
        the depth cap and the sponsor. Unknown fields are 422 (no mass assignment)."""
        body = await request.json()
        allowed = {"ceiling", "can_spawn", "allowed_children", "max_depth", "sponsor", "external_ceiling"}
        if not isinstance(body, dict) or set(body) - allowed:
            return _err("unknown_fields", 422)
        try:
            ctx = _ctx(request)
            with _engine().begin() as db:
                current = passports.get(agent_id, db=db)
                if current is None or current.org_id != ctx.principal.org_id:
                    return _err("not_found", 404)
                if "ceiling" in body:
                    passports.set_ceiling(ctx, agent_id, frozenset(body.get("ceiling") or []), db=db)
                rules = {k: body[k] for k in body if k != "ceiling"}
                if rules:
                    passports.set_rules(ctx, agent_id, db=db, can_spawn=rules.get("can_spawn"),
                                        allowed_children=tuple(rules["allowed_children"]) if "allowed_children" in rules else None,
                                        max_depth=rules.get("max_depth"), sponsor_principal_id=rules.get("sponsor"),
                                        external_ceiling=rules.get("external_ceiling"))
                return _passport_json(passports.require(agent_id, db=db), db)
        except Exception as exc:  # noqa: BLE001
            return _map(exc)

    @router.patch("/v1/identity/agents/{agent_id}")
    @permit(P.AGENT_PASSPORT_MANAGE, scope=Scope.org())
    async def patch_agent(agent_id: str, request: Request):
        return await _patch_passport(agent_id, request)

    @router.patch("/v1/identity/agents/{agent_id}/passport")
    @permit(P.AGENT_PASSPORT_MANAGE, scope=Scope.org())
    async def patch_agent_passport(agent_id: str, request: Request):
        return await _patch_passport(agent_id, request)

    def _passport_action(action: str):
        async def handler(agent_id: str, request: Request):
            body = await request.json() if request.headers.get("content-type", "").startswith("application/json") else {}
            reason = str((body or {}).get("reason") or action)[:300]
            try:
                with _engine().begin() as db:
                    fn = {"suspend": passports.suspend, "resume": passports.resume, "revoke": passports.revoke}[action]
                    out = fn(_ctx(request), agent_id, reason=reason, db=db)
                    return _passport_json(passports.require(agent_id, db=db), db) if action == "resume" else \
                        {**_passport_json(passports.require(agent_id, db=db), db), "cascade": _report_json(out)}
            except Exception as exc:  # noqa: BLE001
                return _map(exc)
        return handler

    router.post("/v1/identity/agents/{agent_id}/suspend")(
        permit(P.AGENT_PASSPORT_SUSPEND, scope=Scope.org())(_passport_action("suspend")))
    router.post("/v1/identity/agents/{agent_id}/resume")(
        permit(P.AGENT_PASSPORT_SUSPEND, scope=Scope.org())(_passport_action("resume")))
    router.post("/v1/identity/agents/{agent_id}/revoke")(
        permit(P.AGENT_PASSPORT_REVOKE, scope=Scope.org())(_passport_action("revoke")))

    # ---- one identity per role: the merge an Owner confirms (BOSSAPP-1538) -----------------------------
    @router.get("/v1/identity/agent-merge")
    @permit(P.AGENT_PASSPORT_READ, scope=Scope.org())
    def agent_merge_plan(request: Request):
        """The plan boot / the maintenance tick stored: per role, ready | deferred | excluded."""
        from boss_engine.identity import agent_merge

        ctx = _ctx(request)
        with _engine().begin() as db:
            return agent_merge.stored_plan(db, ctx.principal.org_id,
                                           can_merge=agent_merge.can_merge(db, ctx, ctx.principal.org_id))

    @router.post("/v1/identity/agent-merge")
    @permit(P.AGENT_PASSPORT_MANAGE, scope=Scope.org())
    async def agent_merge_apply(request: Request):
        """An Owner merges exactly the roles reviewed: {roles: {role_key: digest}} — the digest of
        each plan entry shown. 409 plan_changed (with the fresh plan) when any differs now:
        nothing merges then."""
        from boss_engine.identity import agent_merge

        body = await request.json() if request.headers.get("content-type", "").startswith("application/json") else {}
        roles = body.get("roles") if isinstance(body, dict) else None
        if not isinstance(body, dict) or set(body) - {"roles"} or not isinstance(roles, dict) or not roles \
                or not all(isinstance(k, str) and isinstance(v, str) for k, v in roles.items()):
            return _err("invalid_request", 422)
        ctx = _ctx(request)
        try:
            with _engine().begin() as db:
                report = agent_merge.apply(db, ctx, ctx.principal.org_id, confirmed=roles)
                agent_merge.store_plan(db, ctx.principal.org_id)
                return report
        except agent_merge.PlanChanged as exc:
            with _engine().begin() as db:              # the merge rolled back; store and show the plan now
                agent_merge.store_plan(db, ctx.principal.org_id)
                fresh = agent_merge.stored_plan(db, ctx.principal.org_id,
                                                can_merge=agent_merge.can_merge(db, ctx, ctx.principal.org_id))
            return JSONResponse(status_code=409, content={"error": "plan_changed", "roles": exc.detail["roles"],
                                                          "plan": fresh})
        except agent_merge.MergeRefused as exc:
            return _err(exc.code, exc.status)
        except Exception as exc:  # noqa: BLE001
            return _map(exc)

    @router.post("/v1/identity/agents/{agent_id}/unmerge")
    @permit(P.AGENT_PASSPORT_MANAGE, scope=Scope.org())
    def agent_unmerge(agent_id: str, request: Request):
        """An Owner splits a merged seat back out, with the Passport it had when it merged."""
        from boss_engine.identity import agent_merge

        try:
            ctx = _ctx(request)
            with _engine().begin() as db:
                return agent_merge.unmerge(db, ctx, agent_id)
        except agent_merge.MergeRefused as exc:
            return _err(exc.code, exc.status, **exc.detail)
        except Exception as exc:  # noqa: BLE001
            return _map(exc)

    @router.get("/v1/identity/agents/{agent_id}/lineage")
    @permit(P.AGENT_PASSPORT_READ, scope=Scope.org())
    def agent_lineage(agent_id: str, request: Request, limit: int = 50, before: Optional[int] = None):
        """§7.12 lineage by agent: Passport, grant and token events, newest first (`before` pages)."""
        from boss_engine.identity import agent_merge
        from boss_engine.identity import lineage as _lineage

        ctx = _ctx(request)
        with _engine().begin() as db:
            p = passports.get(agent_merge.identity_of(db, agent_id), db=db)
            if p is None or p.org_id != ctx.principal.org_id:
                return _err("not_found", 404)
            merged = [m["agent_id"] for m in agent_merge.aliases_of(db, p.agent_id)]
            return _lineage.for_agent(db, ctx.principal.org_id, p.agent_id, limit=limit, before=before,
                                      aliases=merged)

    @router.post("/v1/identity/agents/{agent_id}/reissue", status_code=201)
    @permit(P.AGENT_PASSPORT_MANAGE, scope=Scope.org())
    def reissue_agent(agent_id: str, request: Request):
        """§7.1: a revoked Passport comes back only as a new one (new id, `reissued_from`)."""
        from boss_engine.identity.ids import new_id

        try:
            ctx = _ctx(request)
            with _engine().begin() as db:
                p = passports.get(agent_id, db=db)
                if p is None or p.org_id != ctx.principal.org_id:
                    return _err("not_found", 404)
                new = passports.reissue(ctx, agent_id, new_id("agt"), db=db)
                return JSONResponse(_passport_json(new, db), status_code=201)
        except Exception as exc:  # noqa: BLE001
            return _map(exc)

    @router.get("/v1/identity/agents/{agent_id}/cascade-preview")
    @permit(P.AGENT_PASSPORT_READ, scope=Scope.org())
    def agent_cascade_preview(agent_id: str, request: Request, action: str = "suspend"):
        trigger = CascadeTrigger.PASSPORT_REVOKED if action == "revoke" else CascadeTrigger.PASSPORT_SUSPENDED
        ctx = _ctx(request)
        with _engine().begin() as db:
            p = passports.get(agent_id, db=db)
            if p is None or p.org_id != ctx.principal.org_id:
                return _err("not_found", 404)
            return _report_json(cascade.preview(trigger, agent_id, actor=ctx, db=db))

    # ---- delegation grants ----------------------------------------------------------------------------
    @router.get("/v1/identity/me/delegations")
    @authenticated(self_only=True)
    def my_delegations(request: Request):
        ctx = _ctx(request)
        with _engine().begin() as db:
            return {"delegations": _grants_json(grants.for_person(ctx.principal.id, db=db), db)}

    @router.get("/v1/identity/me/consent-requests/{consent_id}")
    @authenticated(self_only=True)
    def my_consent_request(request: Request, consent_id: str):
        """A consent request raised where no sheet could open (an agent turn, Metatron, an MCP
        call, a key): the console's link /account/agents?consent=<id> opens the same sheet from it.
        Only the person it was raised for reads it: another person's of this org is 403
        for_someone_else (nothing of it shown); an expired or unknown id is 404."""
        ctx = _ctx(request)
        with _engine().begin() as db:
            body = consent.pending_consent(db, consent_id, principal_id=ctx.principal.id)
            other = body is None and consent.for_someone_else(
                db, consent_id, principal_id=ctx.principal.id, org_id=ctx.principal.org_id)
        if other:
            # Bound to the person asked (G11): the link names nothing of the request.
            return _err("for_someone_else", 403)
        if body is None:
            return _err("not_found", 404)
        return body

    @router.post("/v1/identity/me/delegations")
    @permit(P.DELEGATION_GRANT, scope=Scope.org())
    async def create_delegation(request: Request):
        """Accepts the console's shape ({agents, permissions, projects, kind: task|standing, days,
        purpose}, plus `task_run_id` from a 409 consent_required) and the long form (resources,
        sub-delegation, max_depth, expires_at). `kind: task` without a run id is bound to a fresh
        `pending:` id that the person's next matching run claims."""
        body = await request.json()
        try:
            req = _grant_request(body)
            if isinstance(req, JSONResponse):
                return req
            with _engine().begin() as db:
                g = grants.create_grant(_ctx(request), req, db=db)
                return JSONResponse(_grant_json(g, db), status_code=201)
        except (TypeError, ValueError):
            return _err("invalid_request", 422)
        except Exception as exc:  # noqa: BLE001
            return _map(exc)

    @router.post("/v1/identity/me/delegations/preview")
    @permit(P.DELEGATION_GRANT, scope=Scope.org(), readonly_post=True)
    async def preview_delegation(request: Request):
        """The create body, answered with what a create would do — nothing is written (§7.3)."""
        body = await request.json()
        try:
            req = _grant_request(body)
            if isinstance(req, JSONResponse):
                return req
            ctx = _ctx(request)
            if not ctx.is_human_session:
                return _err("people_only", 403)
            with _engine().begin() as db:
                return grants.preview_grant(ctx, req, db=db)
        except (TypeError, ValueError):
            return _err("invalid_request", 422)
        except Exception as exc:  # noqa: BLE001
            return _map(exc)

    def _grant_request(body: Any):
        """The console's shape ({agents, permissions, projects, kind, days, purpose, …}) or the long
        form, as a GrantRequest — or the 422 refusal. Shared by create and preview."""
        import secrets as _secrets
        from datetime import timedelta, timezone

        known = {"agents", "permissions", "projects", "resources", "allow_subdelegation", "allowed_children",
                 "max_depth", "expires_at", "task_run_id", "purpose", "kind", "days", "github", "local"}
        if not isinstance(body, dict) or set(body) - known:
            return _err("unknown_fields", 422)          # mass assignment: no user/org/status fields
        kind = body.get("kind") or ("task" if body.get("task_run_id") else "standing")
        if kind not in ("task", "standing", "schedule"):
            return _err("invalid_request", 422)
        task_run_id = body.get("task_run_id")
        if kind == "task" and not task_run_id:
            task_run_id = grants.PENDING_PREFIX + _secrets.token_urlsafe(12)
        if task_run_id is not None and not (str(task_run_id).startswith(grants.PENDING_PREFIX)
                                            or str(task_run_id).startswith("run_")):
            return _err("invalid_request", 422)
        expires_at = datetime.fromisoformat(body["expires_at"]) if body.get("expires_at") else None
        if expires_at is None and body.get("days") and kind != "task":
            expires_at = datetime.now(timezone.utc) + timedelta(days=int(body["days"]))
        resources = dict(body.get("resources") or {})
        if body.get("github") and "github" not in resources:
            resources["github"] = body["github"]
        # The sheet's `local` block: repositories on this machine (grants._validate_local).
        if body.get("local") and "local" not in resources:
            resources["local"] = body["local"]
        return GrantRequest(
            agent_ids=tuple(body.get("agents") or ()), permissions=frozenset(body.get("permissions") or ()),
            project_ids=tuple(body.get("projects") or ()), resources=resources,
            allow_subdelegation=bool(body.get("allow_subdelegation", False)),
            allowed_children=tuple(body.get("allowed_children") or ()),
            max_depth=int(body.get("max_depth", delegation.DEFAULT_MAX_DEPTH)),
            expires_at=expires_at, task_run_id=task_run_id, purpose=str(body.get("purpose") or ""))

    async def _dry_run(request: Request) -> bool:
        if not request.headers.get("content-type", "").startswith("application/json"):
            return request.query_params.get("dry_run") in ("1", "true")
        try:
            body = await request.json()
        except ValueError:
            return False
        return bool(isinstance(body, dict) and body.get("dry_run"))

    def _revoke_grant(request: Request, grant_id: str, *, own_only: bool, dry_run: bool = False):
        ctx = _ctx(request)
        if ctx.run_token is not None:
            return _err("forbidden", 403, permission="delegation:revoke_any")
        with _engine().begin() as db:
            g = grants.load(grant_id, db=db)
            if g is None or g.org_id != ctx.principal.org_id or (own_only and g.user_principal_id != ctx.principal.id):
                return _err("not_found", 404)
            if g.status.value in ("revoked", "expired"):
                return _err("revoked_is_terminal", 409)
            report = cascade.revoke_cascade(CascadeTrigger.GRANT_REVOKED, grant_id, actor=ctx, dry_run=dry_run,
                                            reason="revoked by " + ("owner" if own_only else "admin"), db=db)
            return _report_json(report)

    @router.delete("/v1/identity/me/delegations/{grant_id}")
    @authenticated(self_only=True)
    def revoke_my_delegation(grant_id: str, request: Request):
        try:
            return _revoke_grant(request, grant_id, own_only=True)
        except Exception as exc:  # noqa: BLE001
            return _map(exc)

    @router.post("/v1/identity/me/delegations/{grant_id}/revoke")
    @authenticated(self_only=True)
    async def revoke_my_delegation_post(grant_id: str, request: Request):
        """{dry_run: true} answers the cascade preview and changes nothing."""
        dry = await _dry_run(request)
        try:
            return _revoke_grant(request, grant_id, own_only=True, dry_run=dry)
        except Exception as exc:  # noqa: BLE001
            return _map(exc)

    # ---- approval delegations (§6.15): "Approve on my behalf" -------------------------------------
    @router.get("/v1/identity/me/approval-delegations")
    @authenticated(self_only=True)
    def my_approval_delegations(request: Request):
        from boss_engine.identity import approval_delegations as ad

        ctx = _ctx(request)
        with _engine().begin() as db:
            return {"approval_delegations": [ad.view(db, g) for g in ad.for_person(db, ctx.principal.id)],
                    "kinds": [{"id": k, "label": ad.KIND_LABELS[k]} for k in ad.DELEGABLE_KINDS],
                    "max_days": ad.MAX_DAYS, "max_risk_tier": ad.configured_max_tier()}

    @router.post("/v1/identity/me/approval-delegations")
    @permit(P.SERVICE_ACCOUNT_MANAGE, scope=Scope.org())
    async def create_approval_delegation(request: Request):
        """{kinds, projects, days (<= 90), daily_cap?, extra_risk_tiers?, purpose?, name?}. Owner or
        Admin, in a human session with a fresh step-up (the declaration). Answers the grant and the
        delegate's key, ONCE (`secret`, `shown_once`): BOSS keeps only its hash."""
        from boss_engine.identity import api_keys
        from boss_engine.identity import approval_delegations as ad

        body = await request.json()
        known = {"kinds", "projects", "days", "daily_cap", "extra_risk_tiers", "purpose", "name"}
        if not isinstance(body, dict) or set(body) - known:
            return _err("unknown_fields", 422)
        try:
            with _engine().begin() as db:
                grant, created = ad.create(
                    db, _ctx(request), kinds=body.get("kinds") or (), projects=body.get("projects") or (),
                    days=body.get("days"), daily_cap=body.get("daily_cap"),
                    extra_risk_tiers=body.get("extra_risk_tiers") or (), purpose=str(body.get("purpose") or ""),
                    name=body.get("name"))
                issued = api_keys.issued(db, created)
                return JSONResponse({"approval_delegation": ad.view(db, grant), "key": issued["key"],
                                     "secret": issued["secret"], "shown_once": True,
                                     "use": "Send it as the X-BOSS-API-Key header (or Bearer) to "
                                            "POST /v1/decisions/{id}/approve or /reject."},
                                    status_code=201)
        except ad.DelegationRefused as exc:
            return JSONResponse(status_code=exc.status, content=exc.body())
        except api_keys.KeyRefused as exc:
            return _err(exc.code, exc.status)
        except (TypeError, ValueError):
            return _err("invalid_request", 422)

    @router.post("/v1/identity/me/approval-delegations/{delegation_id}/revoke")
    @authenticated(self_only=True)
    def revoke_my_approval_delegation(delegation_id: str, request: Request):
        """The person ends their delegation now. No step-up: stopping a delegate is never harder
        than starting one."""
        from boss_engine.identity import approval_delegations as ad

        ctx = _ctx(request)
        with _engine().begin() as db:
            grant = ad.get(db, delegation_id)
            if grant is None or grant.person_principal_id != ctx.principal.id:
                return _err("not_found", 404)
            try:
                return {"approval_delegation": ad.view(db, ad.revoke(db, ctx, delegation_id))}
            except ad.DelegationRefused as exc:
                return JSONResponse(status_code=exc.status, content=exc.body())

    @router.get("/v1/identity/delegations")
    @permit(P.DELEGATION_READ_ALL, scope=Scope.org())
    def all_delegations(request: Request, user: Optional[str] = None):
        from sqlalchemy import text

        ctx = _ctx(request)
        with _engine().begin() as db:
            ids = db.execute(text("SELECT id FROM identity_delegation_grants WHERE org_id = :o "
                                  "AND (CAST(:u AS TEXT) IS NULL OR user_principal_id = :u) "
                                  "ORDER BY created_at DESC LIMIT 500"),
                             {"o": ctx.principal.org_id, "u": user}).scalars().all()
            return {"delegations": _grants_json(grants.load_many(list(ids), db=db), db)}

    @router.get("/v1/identity/delegations/{grant_id}")
    @authenticated()
    def one_delegation(grant_id: str, request: Request):
        """One grant, in exactly the shape the lists answer (_grant_json), for the person who
        granted it or a reader of every grant (`delegation:read_all`); 404 otherwise — another
        org's grant and an unknown id read the same."""
        ctx = _ctx(request)
        with _engine().begin() as db:
            g = grants.load(grant_id, db=db)
            if not _may_read_grant(ctx, g, db):
                return _err("not_found", 404)
            return _grant_json(g, db)

    @router.delete("/v1/identity/delegations/{grant_id}")
    @permit(P.DELEGATION_REVOKE_ANY, scope=Scope.org())
    def revoke_any_delegation(grant_id: str, request: Request):
        try:
            return _revoke_grant(request, grant_id, own_only=False)
        except Exception as exc:  # noqa: BLE001
            return _map(exc)

    @router.post("/v1/identity/delegations/{grant_id}/revoke")
    @permit(P.DELEGATION_REVOKE_ANY, scope=Scope.org())
    async def revoke_any_delegation_post(grant_id: str, request: Request):
        """{dry_run: true} answers the cascade preview (console's CascadePreview) and changes nothing."""
        dry = await _dry_run(request)
        try:
            return _revoke_grant(request, grant_id, own_only=False, dry_run=dry)
        except Exception as exc:  # noqa: BLE001
            return _map(exc)

    @router.post("/v1/identity/delegations/{grant_id}/extend")
    @permit(P.DELEGATION_GRANT, scope=Scope.org())
    async def extend_delegation(grant_id: str, request: Request):
        """{days}: only the person who granted it; re-checked against their live access."""
        body = await request.json()
        try:
            days = int((body or {}).get("days") or 30)
            ctx = _ctx(request)
            with _engine().begin() as db:
                g = grants.load(grant_id, db=db)
                if g is None or g.org_id != ctx.principal.org_id:
                    return _err("not_found", 404)
                return _grant_json(grants.extend_grant(ctx, grant_id, days, db=db), db)
        except (TypeError, ValueError):
            return _err("invalid_request", 422)
        except Exception as exc:  # noqa: BLE001
            return _map(exc)

    @router.post("/v1/identity/delegations/{grant_id}/narrow")
    @authenticated()
    async def narrow_delegation(grant_id: str, request: Request):
        """{permissions[]}: the new, smaller set (the grantor, or `delegation:revoke_any`)."""
        body = await request.json()
        perms = (body or {}).get("permissions")
        if not isinstance(perms, list):
            return _err("invalid_request", 422)
        try:
            ctx = _ctx(request)
            with _engine().begin() as db:
                g = grants.load(grant_id, db=db)
                if g is None or g.org_id != ctx.principal.org_id:
                    return _err("not_found", 404)
                return _grant_json(grants.narrow_grant(ctx, grant_id, frozenset(map(str, perms)), db=db), db)
        except Exception as exc:  # noqa: BLE001
            return _map(exc)

    def _may_read_grant(ctx, g, db) -> bool:
        if g is None or g.org_id != ctx.principal.org_id:
            return False
        if g.user_principal_id == ctx.principal.id:
            return True
        from boss_engine.identity import authz
        from boss_engine.identity.scope import ResolvedScope

        return authz.check(ctx, "delegation:read_all", ResolvedScope.org_level(g.org_id), db=db).allowed

    @router.get("/v1/identity/delegations/{grant_id}/cascade-preview")
    @authenticated()
    def grant_cascade_preview(grant_id: str, request: Request):
        ctx = _ctx(request)
        with _engine().begin() as db:
            if not _may_read_grant(ctx, grants.load(grant_id, db=db), db):
                return _err("not_found", 404)
            return _report_json(cascade.preview(CascadeTrigger.GRANT_REVOKED, grant_id, actor=ctx, db=db))

    @router.get("/v1/identity/delegations/{grant_id}/claims")
    @authenticated()
    def grant_token_claims(grant_id: str, request: Request, run: Optional[str] = None):
        """"Show token claims": the claims of the newest live run token under this grant (or for
        `run`), WITHOUT signature, raw token, DPoP key or any secret. `scope` is the live
        intersection the token is decided against now (the ledger keeps only a scope hash)."""
        from boss_engine.identity import claims_view

        ctx = _ctx(request)
        with _engine().begin() as db:
            g = grants.load(grant_id, db=db)
            if not _may_read_grant(ctx, g, db):
                return _err("not_found", 404)
            return claims_view.for_grant(g, run_id=run, db=db)

    # ---- connections ------------------------------------------------------------------------------------
    def _connections(db, org_id: str, owner: Optional[str]):
        from sqlalchemy import text

        rows = db.execute(text(
            "SELECT id, owner_principal_id, kind, provider, provider_subject, connection_name, granted_scopes, status, "
            " created_at, last_used_at, access_expires_at FROM identity_vault_items WHERE org_id = :o "
            " AND kind IN ('oauth_user','legacy_pat') AND (CAST(:u AS TEXT) IS NULL OR owner_principal_id = :u) "
            " ORDER BY created_at DESC"), {"o": org_id, "u": owner}).mappings().all()
        return [{"id": r["id"], "owner": r["owner_principal_id"], "kind": r["kind"],
                 "provider": PROVIDER_LABELS.get(r["provider"] or "", r["provider"]), "provider_key": r["provider"],
                 "account": r["provider_subject"], "name": r["connection_name"], "scopes": r["granted_scopes"] or [],
                 "status": r["status"], "legacy": r["kind"] == "legacy_pat",
                 "linked_at": r["created_at"].isoformat(), "created_at": r["created_at"].isoformat(),
                 "last_used_at": r["last_used_at"].isoformat() if r["last_used_at"] else None} for r in rows]

    @router.get("/v1/identity/me/connections")
    @authenticated(self_only=True)
    def my_connections(request: Request):
        ctx = _ctx(request)
        with _engine().begin() as db:
            return {"connections": _connections(db, ctx.principal.org_id, ctx.principal.id)}

    @router.post("/v1/identity/me/connections")
    @permit(P.CONNECTION_USE_OWN, scope=Scope.org())
    async def connect_mine(request: Request):
        """{provider} -> {redirect}: the provider's consent page. The callback below completes it
        for the SAME signed-in person (signed, expiring, single-use state)."""
        body = await request.json()
        provider = str((body or {}).get("provider") or "github").lower()
        if provider not in PROVIDER_LABELS:
            return _err("unknown_provider", 404)
        try:
            ctx = _ctx(request)
            if not ctx.is_human_session:
                return _err("people_only", 403)
            from boss_engine.identity import github_app

            url = github_app.authorize_url(ctx.principal.id, _callback_url(request, provider))
        except Exception as exc:  # noqa: BLE001
            from boss_engine.identity import github_app

            if isinstance(exc, github_app.GitHubRefused):
                return _err(exc.code, exc.status)
            if isinstance(exc, NoPublicOrigin):
                return _err("public_origin_required", 409)
            return _map(exc)
        return {"redirect": url}

    @router.get("/v1/identity/me/connections/{provider}/callback")
    @authenticated(self_only=True, people_only=True)
    def connect_callback(provider: str, request: Request, code: str = "", state: str = ""):
        from fastapi.responses import RedirectResponse

        from boss_engine.identity import github_app

        if provider not in PROVIDER_LABELS:
            return _err("unknown_provider", 404)
        try:
            ctx = _ctx(request)
            if not ctx.is_human_session:
                return _err("people_only", 403)
            with _engine().begin() as db:
                github_app.complete_oauth(person_id=ctx.principal.id, org_id=ctx.principal.org_id, code=code,
                                          state=state, redirect_uri=_callback_url(request, provider), db=db)
        except github_app.GitHubRefused as exc:
            # Never a token or code in the redirect: only the outcome.
            return RedirectResponse(f"/account/agents?connect_error={exc.code}", status_code=303)
        except NoPublicOrigin:
            return RedirectResponse("/account/agents?connect_error=public_origin_required", status_code=303)
        except Exception as exc:  # noqa: BLE001
            return _map(exc)
        return RedirectResponse(f"/account/agents?connected={provider}", status_code=303)

    @router.delete("/v1/identity/me/connections/{item_id}")
    @authenticated(self_only=True)
    def disconnect_mine(item_id: str, request: Request):
        try:
            ctx = _ctx(request)
            with _engine().begin() as db:
                mine = [c["id"] for c in _connections(db, ctx.principal.org_id, ctx.principal.id)]
                if item_id not in mine:
                    return _err("not_found", 404)
                vault.revoke(item_id, ctx=ctx, reason="disconnected by owner", db=db)
        except Exception as exc:  # noqa: BLE001
            return _map(exc)
        return {"revoked": item_id}

    @router.get("/v1/identity/connections")
    @permit(P.CONNECTION_READ_ALL, scope=Scope.org())
    def all_connections(request: Request):
        ctx = _ctx(request)
        with _engine().begin() as db:
            return {"connections": _connections(db, ctx.principal.org_id, None)}

    @router.delete("/v1/identity/connections/{item_id}")
    @permit(P.CONNECTION_REVOKE_ANY, scope=Scope.org())
    def disconnect_any(item_id: str, request: Request):
        try:
            ctx = _ctx(request)
            with _engine().begin() as db:
                if item_id not in [c["id"] for c in _connections(db, ctx.principal.org_id, None)]:
                    return _err("not_found", 404)
                vault.revoke(item_id, ctx=ctx, reason="disconnected by admin", db=db)
        except Exception as exc:  # noqa: BLE001
            return _map(exc)
        return {"revoked": item_id}

    return router


def install_consent_handler(app) -> None:
    """Render `ConsentRequired` as a FLAT 409 body ({"error": "consent_required", ...}) wherever it
    is raised (build start, run start). Without it FastAPI still answers 409, as {"detail": {...}}."""
    from boss_engine.identity.consent import ConsentRequired

    async def handler(_request, exc: ConsentRequired):
        return JSONResponse(status_code=409, content=exc.body)

    app.add_exception_handler(ConsentRequired, handler)

    from boss_engine.identity.consent import AgentWithoutPassport

    async def no_passport(_request, exc: AgentWithoutPassport):
        return JSONResponse(status_code=409, content={
            "error": "agent_without_passport", "role_key": exc.role_key,
            "message": "This agent has no Passport, so it cannot act for anyone. An Owner can give "
                       "it one under Identity › Agents."})

    app.add_exception_handler(AgentWithoutPassport, no_passport)

    from boss_engine.identity.approvals import ApprovalPending, ApprovalRefused

    async def approval_refused(_request, exc: ApprovalRefused):
        return JSONResponse(status_code=exc.status, content=exc.body())

    async def approval_pending(_request, exc: ApprovalPending):
        # A path that let the exception escape its transaction did NOT keep the approval: say so
        # plainly rather than report it recorded. POST /v1/decisions/{id}/approve keeps it (202).
        return JSONResponse(status_code=409, content={
            "error": "approve_from_the_decision", "message": "A tier-3 decision is approved by two "
            "people, one at a time, from the decision itself."})

    app.add_exception_handler(ApprovalRefused, approval_refused)
    app.add_exception_handler(ApprovalPending, approval_pending)

    from boss_engine.identity.job_permissions import JobKindRefused

    async def job_kind_refused(_request, exc: JobKindRefused):
        # C-2: queuing or re-queuing a job of a kind the caller may not run (nothing was queued:
        # the exception left its transaction).
        return JSONResponse(status_code=exc.status, content=exc.body)

    app.add_exception_handler(JobKindRefused, job_kind_refused)
