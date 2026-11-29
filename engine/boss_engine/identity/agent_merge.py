"""One agent identity per role per org (BOSSAPP-1538; docs/design/AGENT_IDENTITY_PER_ROLE.md).

Every project copies the default role agents: each copy is a `roles` row (a SEAT, with its own
roles.agent_id). The seat stays — the agent world keys versions, fingerprints, keys and events on
it — but it need not be its own identity: `identity_agent_aliases` maps it to the org's one
principal and Passport for that role, and `runs.agent_for_role` resolves through it.

    identity_of(db, agent_id)       the identity a seat acts as (itself when not an alias)
    attach_seat(db, ...)            a NEW default seat joins its role's identity (no principal)
    plan(db, org_id)                what a merge of the copies an earlier version minted would do
    store_plan(db, org_id)          boot and the maintenance tick: the plan, kept for the console
    apply(db, ctx, org_id, roles)   an Owner confirms it (audited)
    unmerge(db, ctx, agent_id)      an Owner splits a seat back out, exactly as it was

The merge is PROPOSED, never automatic, and never widens authority:

  * only DEFAULT copies merge (born by the spec pack or BOSS, not a clone, not a person's), on the
    SAME preset; a copy is left alone when anything on it could carry authority into another
    project: a `custom` (person-set) ceiling, a role binding or group membership, a live API key, a
    grant (active or suspended) reaching past its projects, a suspended or revoked status, or an
    Owner's earlier unmerge. A role whose copies sit on different presets is excluded and listed;
  * the identity's ceiling is the role's CURRENT preset ∩ the union of the copies' ceilings, grown
    to the preset exactly as `passports.upgrade_from_roles` grows every preset Passport — so the
    next upgrade changes nothing, and what the merge records is what the identity holds;
  * a role any of whose identities (the canonical included) a live run stands on is deferred: the
    ceiling is read live at every hop, so a run in flight never changes under it;
  * the spawn rules are the narrowest of the copies; every difference is kept on the alias row and
    in `agent.passport.merged`, and the identity epoch moves in the same transaction;
  * a merged principal is revoked ('merged into …') with `agent.passport.merged_into`, never
    deleted, so its run credentials, audit and lineage keep reading by name.
"""
from __future__ import annotations

import json
import logging
import os
import re
from typing import Any, Iterable, Optional

ACTOR = "sys_migration"
#: Seat ids BOSS mints (agent_identity.new_agent_id). Fixed system agents (agt_sys_repo_reader,
#: agt_boss_maintainer) never match, so they are never merged.
AGENT_ID = re.compile(r"^agt_[0-9a-hjkmnp-tv-z]{10}$")
#: Who bears a default seat: BOSS itself (agent_identity._SYSTEM_ACTORS), never a person.
SYSTEM_BORN = frozenset({"spec-pack", "system", "bootstrap", "boss", "onboarding", "seed", ""})
#: Who made the identity of a seat whose roles row is gone (the Passport upgrade, the migration).
DEFAULT_CREATORS = frozenset({"sys_migration", "migration"})
#: Grants a merge rewrites (and that bound what may merge): live ones and ones a person may resume.
OPEN_GRANTS = ("active", "suspended")
_LEVEL = {"none": 0, "read": 1, "write": 2}

log = logging.getLogger("boss.identity.agent_merge")


class MergeRefused(Exception):
    def __init__(self, code: str, status: int = 409, **detail: Any):
        super().__init__(code)
        self.code, self.status, self.detail = code, status, detail


class PlanChanged(MergeRefused):
    """The plan the Owner confirmed is not the plan now (a run started, a copy changed, the
    canonical moved): nothing merged; the caller answers 409 with the fresh plan to review."""

    def __init__(self, roles: list[str]):
        super().__init__("plan_changed", 409, roles=roles)


def digest(entry: dict[str, Any]) -> str:
    """What an Owner confirms for a role: its canonical, its copies, the ceiling, rules and
    external limit the merge gives it, and its state. Any change makes a new digest."""
    import hashlib

    body = {k: entry.get(k) for k in ("role_key", "status", "canonical", "ceiling", "rules", "external_ceiling")}
    body["copies"] = sorted(entry.get("copies") or [])
    return hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()[:32]


def _text(sql: str):
    from sqlalchemy import text

    return text(sql)


def merge_off() -> bool:
    """The opt-out: BOSS_AGENT_MERGE=off keeps every copy its own identity (no plan, no merge)."""
    return os.environ.get("BOSS_AGENT_MERGE", "").strip().lower() in ("off", "0", "false", "no")


#: Databases (by URL) seen to have the alias table: asked once, so resolving a role's agent costs
#: one statement, not two (bounded-query views call runs.agent_for_role). Positive answers only.
_ALIASES_SEEN: set[str] = set()


def _has_aliases(db: Any) -> bool:
    key = str(getattr(getattr(db, "engine", None), "url", ""))
    if key and key in _ALIASES_SEEN:
        return True
    found = bool(db.execute(_text("SELECT to_regclass('identity_agent_aliases') IS NOT NULL")).scalar())
    if found and key:
        _ALIASES_SEEN.add(key)
    return found


def identity_of(db: Any, agent_id: Optional[str]) -> Optional[str]:
    """The identity a seat acts as: its canonical agent when it was merged, else itself."""
    if not agent_id or not _has_aliases(db):
        return agent_id
    found = db.execute(_text("SELECT canonical_agent_id FROM identity_agent_aliases WHERE agent_id = :a"),
                       {"a": agent_id}).scalar()
    return found or agent_id


def aliases_of(db: Any, agent_id: str) -> list[dict[str, Any]]:
    """The seats merged into this identity, oldest merge first (the Passport page lists them)."""
    rows = db.execute(_text(
        "SELECT x.agent_id, x.merged_at, x.reason, x.differences, coalesce(p.display_name, r.display_name) AS name, "
        "r.project_id, pr.name AS project_name FROM identity_agent_aliases x "
        "LEFT JOIN identity_principals p ON p.id = x.agent_id LEFT JOIN roles r ON r.agent_id = x.agent_id "
        "LEFT JOIN projects pr ON pr.id = r.project_id WHERE x.canonical_agent_id = :a "
        "ORDER BY pr.name, x.merged_at, x.agent_id"), {"a": agent_id}).mappings().all()
    return [{"agent_id": r["agent_id"], "name": r["name"], "merged_at": r["merged_at"].isoformat(),
             "project": {"id": r["project_id"], "name": r["project_name"]} if r["project_id"] else None,
             "reason": r["reason"], "differences": dict(r["differences"] or {})} for r in rows]


def is_default_seat(born_by: Optional[str], born_kind: Optional[str]) -> bool:
    return (born_by or "") in SYSTEM_BORN and (born_kind or "") != "clone"


# ---- who is who --------------------------------------------------------------------------------------

def _members(db: Any, org_id: str, *, role_key: Optional[str] = None) -> list[dict[str, Any]]:
    """Every agent identity with a Passport (not an alias), with what decides whether it may merge."""
    rows = db.execute(_text(
        "SELECT p.id, a.role_key, p.status, p.created_at, p.created_by, p.display_name, a.ceiling_preset, "
        " a.can_spawn, a.allowed_children, a.max_depth, a.autonomous, a.external_ceiling, a.version, "
        " a.sponsor_principal_id, r.project_id, r.born_by, r.born_from->>'kind' AS born_kind, "
        " r.spec->'persona'->>'callsign' AS callsign, (r.agent_id IS NOT NULL) AS seated, lr.last_run_at, "
        " EXISTS (SELECT 1 FROM identity_agent_unmerged u WHERE u.agent_id = p.id) AS unmerged "
        "FROM identity_principals p JOIN identity_agent_passports a ON a.agent_id = p.id "
        "LEFT JOIN roles r ON r.agent_id = p.id "
        "LEFT JOIN identity_agent_last_run lr ON lr.agent_id = p.id "
        "WHERE p.org_id = :o AND p.kind = 'agent' AND (CAST(:r AS TEXT) IS NULL OR a.role_key = :r) "
        "AND NOT EXISTS (SELECT 1 FROM identity_agent_aliases x WHERE x.agent_id = p.id) "
        "ORDER BY a.role_key, p.created_at, p.id"), {"o": org_id, "r": role_key}).mappings().all()
    return [dict(r) for r in rows]


def _default(m: dict[str, Any]) -> bool:
    if not AGENT_ID.match(m["id"]) or m["ceiling_preset"] == "custom":
        return False
    if not m["seated"]:
        return (m["created_by"] or "") in DEFAULT_CREATORS
    return is_default_seat(m["born_by"], m["born_kind"])


def _authority_elsewhere(db: Any, org_id: str, ids: list[str]) -> set[str]:
    """The ids holding authority that is not the role's own: a role binding, a group, a live key."""
    if not ids:
        return set()
    rows = db.execute(_text(
        "SELECT subject_id FROM identity_role_bindings WHERE org_id = :o AND subject_type = 'principal' "
        "AND subject_id = ANY(:i) "
        "UNION SELECT principal_id FROM identity_group_members WHERE principal_id = ANY(:i) "
        "UNION SELECT principal_id FROM identity_api_credentials WHERE principal_id = ANY(:i) "
        "AND revoked_at IS NULL"), {"o": org_id, "i": list(ids)}).scalars().all()
    return set(rows)


def _grants(db: Any, org_id: str) -> list[dict[str, Any]]:
    rows = db.execute(_text(
        "SELECT id, agent_ids, project_ids, allowed_children, authority_kind, status FROM identity_delegation_grants "
        "WHERE org_id = :o AND status = ANY(:s)"), {"o": org_id, "s": list(OPEN_GRANTS)}).mappings().all()
    return [dict(r) for r in rows]


def _projects_of(db: Any, ids: list[str]) -> dict[str, set[str]]:
    """The projects each identity works in: its own seat's, and every seat merged into it."""
    out: dict[str, set[str]] = {i: set() for i in ids}
    if not ids:
        return out
    for ident, project in db.execute(_text(
            "SELECT coalesce(x.canonical_agent_id, r.agent_id), r.project_id FROM roles r "
            "LEFT JOIN identity_agent_aliases x ON x.agent_id = r.agent_id "
            "WHERE r.agent_id = ANY(:i) OR x.canonical_agent_id = ANY(:i)"), {"i": ids}).all():
        out.setdefault(ident, set()).add(project)
    return out


def _reaching_grants(db: Any, org_id: str, ids: list[str], grants: Optional[list[dict[str, Any]]] = None) -> dict[str, str]:
    """id -> an open grant naming it for a project it does not work in. Moving such an identity into
    more projects (or more projects into it) would widen what that grant lets it do."""
    projects = _projects_of(db, ids)
    out: dict[str, str] = {}
    for g in grants if grants is not None else _grants(db, org_id):
        for a in g["agent_ids"] or ():
            if a in projects and set(g["project_ids"] or ()) - projects[a]:
                out.setdefault(a, g["id"])
    return out


def _live(db: Any, org_id: str) -> set[str]:
    """Agents a live (unexpired, unrevoked) run credential names, as subject or chain hop."""
    rows = db.execute(_text(
        "SELECT DISTINCT split_part(h, '#', 1) FROM identity_run_credentials r, LATERAL ("
        " SELECT r.subject_principal_id AS h UNION ALL SELECT jsonb_array_elements_text(CASE WHEN "
        " jsonb_typeof(r.chain) = 'array' THEN r.chain ELSE '[]'::jsonb END)) x "
        "WHERE r.org_id = :o AND r.revoked_at IS NULL AND r.expires_at > now()"), {"o": org_id}).scalars().all()
    return set(rows)


def _ceilings(db: Any, ids: list[str]) -> dict[str, frozenset[str]]:
    out: dict[str, set[str]] = {i: set() for i in ids}
    for a, k in db.execute(_text("SELECT agent_id, permission_key FROM identity_agent_ceilings "
                                 "WHERE agent_id = ANY(:i)"), {"i": ids}).all():
        out[a].add(k)
    return {a: frozenset(v) for a, v in out.items()}


def _narrowest_external(values: list[dict[str, Any]]) -> dict[str, Any]:
    """Per provider and key, the lowest level any copy had (a key a copy lacks is 'none'). A
    non-level key (push_refs) survives only when every copy agrees."""
    providers = set().union(*(set(v) for v in values)) if values else set()
    out: dict[str, Any] = {}
    for prov in sorted(providers):
        blocks = [dict(v.get(prov) or {}) for v in values]
        keys = set().union(*(set(b) for b in blocks))
        merged: dict[str, Any] = {}
        for k in sorted(keys):
            vals = [b.get(k) for b in blocks]
            if all(v in _LEVEL for v in vals if v is not None) and any(v in _LEVEL for v in vals):
                merged[k] = min((v if v is not None else "none" for v in vals), key=lambda v: _LEVEL[v])
            elif len({json.dumps(v, sort_keys=True) for v in vals}) == 1:
                merged[k] = vals[0]
        if merged:
            out[prov] = merged
    return out


def _pick_canonical(group: list[dict[str, Any]], existing: Optional[str], granted: set[str]) -> dict[str, Any]:
    if existing:
        for m in group:
            if m["id"] == existing:
                return m
    # run history first (latest), then a person's open grant, then the oldest identity
    return sorted(group, key=lambda m: (m["last_run_at"] is None,
                                        -(m["last_run_at"].timestamp() if m["last_run_at"] else 0),
                                        m["id"] not in granted, m["created_at"], m["id"]))[0]


def canonical_for_role(db: Any, org_id: str, role_key: str) -> Optional[str]:
    """The org's identity for a default role, for a NEW seat: the target existing aliases name
    (whatever its status but revoked: a suspended identity stays suspended for the new seat too),
    else the oldest default identity — active or suspended — holding no outside authority."""
    if not _has_aliases(db):
        return None
    found = db.execute(_text(
        "SELECT x.canonical_agent_id FROM identity_agent_aliases x JOIN identity_principals p "
        "ON p.id = x.canonical_agent_id AND p.status <> 'revoked' WHERE x.org_id = :o AND x.role_key = :r "
        "ORDER BY x.merged_at LIMIT 1"), {"o": org_id, "r": role_key}).scalar()
    if found:
        return found
    group = [m for m in _members(db, org_id, role_key=role_key)
             if m["status"] in ("active", "suspended") and _default(m) and not m["unmerged"]]
    if not group:
        return None
    ids = [m["id"] for m in group]
    elsewhere = _authority_elsewhere(db, org_id, ids)
    reach = _reaching_grants(db, org_id, ids)
    # a suspended identity first: an org-wide suspend is never sidestepped by a fresh active one
    group.sort(key=lambda m: (m["status"] != "suspended", m["created_at"], m["id"]))
    return next((m["id"] for m in group if m["id"] not in elsewhere and m["id"] not in reach), None)


def attach_seat(db: Any, *, org_id: str, agent_id: str, role_key: str, born_by: Optional[str],
                born_kind: Optional[str]) -> Optional[str]:
    """A default seat with no identity yet joins its role's identity: the alias row, no new
    principal. Returns the canonical id, or None when the seat must get its own identity."""
    if merge_off() or not AGENT_ID.match(agent_id or "") or not is_default_seat(born_by, born_kind) \
            or not _has_aliases(db):
        return None
    if db.execute(_text("SELECT 1 FROM identity_agent_unmerged WHERE agent_id = :a"), {"a": agent_id}).first():
        return None                      # an Owner split it out: it stays its own identity
    canonical = canonical_for_role(db, org_id, role_key)
    if not canonical or canonical == agent_id:
        return None
    db.execute(_text(
        "INSERT INTO identity_agent_aliases (agent_id, canonical_agent_id, org_id, role_key, reason, snapshot) "
        "VALUES (:a, :c, :o, :r, 'new project seat', '{\"new_seat\": true}') ON CONFLICT (agent_id) DO NOTHING"),
        {"a": agent_id, "c": canonical, "o": org_id, "r": role_key})
    return canonical


# ---- the plan -----------------------------------------------------------------------------------------

def _preset_ceiling(label: Optional[str]) -> Optional[frozenset[str]]:
    from . import passports

    if not label or label == "custom" or not passports._is_preset(label):  # noqa: SLF001
        return None
    return frozenset(passports._preset(label).permissions)  # noqa: SLF001


def plan(db: Any, org_id: str, *, role_keys: Optional[Iterable[str]] = None) -> list[dict[str, Any]]:
    """What a merge would do, per role with two or more identities. Reads only.

    Each entry: {role_key, status: ready | deferred | excluded, reason, canonical, copies: [ids],
    kept: {id: why}, ceiling: [...], external_ceiling, rules, differences: {canonical: {...},
    copies: {id: {...}}}}."""
    if merge_off() or not _has_aliases(db):
        return []
    wanted = set(role_keys) if role_keys is not None else None
    members = [m for m in _members(db, org_id) if wanted is None or m["role_key"] in wanted]
    by_role: dict[str, list[dict[str, Any]]] = {}
    for m in members:
        by_role.setdefault(m["role_key"], []).append(m)
    by_role = {k: g for k, g in by_role.items() if len(g) > 1}
    if not by_role:
        return []
    ids = [m["id"] for g in by_role.values() for m in g]
    live = _live(db, org_id)
    grants = _grants(db, org_id)
    elsewhere = _authority_elsewhere(db, org_id, ids)
    reach = _reaching_grants(db, org_id, ids, grants)
    person_granted = {a for g in grants if not g["authority_kind"] for a in (g["agent_ids"] or ())}
    existing = {r[0]: r[1] for r in db.execute(_text(
        "SELECT DISTINCT ON (role_key) role_key, canonical_agent_id FROM identity_agent_aliases WHERE org_id = :o "
        "ORDER BY role_key, merged_at"), {"o": org_id}).all()}
    ceilings = _ceilings(db, ids)

    def why_not(m: dict[str, Any]) -> Optional[str]:
        if m["unmerged"]:
            return "split out by an Owner"
        if not _default(m):
            return "customised"
        if m["status"] != "active":
            return m["status"]
        if m["id"] in elsewhere:
            return "holds a role binding, group or key"
        if m["id"] in reach:
            return f"grant {reach[m['id']]} reaches past its projects"
        return None

    out = []
    for role_key, group in sorted(by_role.items()):
        kept = {m["id"]: r for m in group if (r := why_not(m))}
        eligible = [m for m in group if m["id"] not in kept]
        prior = existing.get(role_key)
        if prior and eligible and prior not in {m["id"] for m in eligible}:
            # the role already has an identity, and it cannot take copies now (suspended, or kept
            # for a reason above): never a second identity for the role
            out.append({"role_key": role_key, "name": eligible[0]["display_name"], "canonical": prior,
                        "copies": [m["id"] for m in eligible], "kept": kept, "status": "excluded",
                        "reason": f"its identity is {kept.get(prior, 'not available')}"})
            continue
        if len(eligible) < 2:
            continue
        canon = _pick_canonical(eligible, prior, person_granted)
        copies = [m for m in eligible if m["id"] != canon["id"]]
        entry: dict[str, Any] = {"role_key": role_key, "name": canon["display_name"], "canonical": canon["id"],
                                 "copies": [m["id"] for m in copies], "kept": kept}
        labels = sorted({m["ceiling_preset"] or "" for m in eligible})
        preset = _preset_ceiling(labels[0]) if len(labels) == 1 else None
        if len(labels) > 1:
            out.append({**entry, "status": "excluded", "reason": "copies on different presets: " + ", ".join(labels)})
            continue
        if preset is None:
            out.append({**entry, "status": "excluded", "reason": f"not on a preset ({labels[0] or 'none'})"})
            continue
        busy = sorted(m["id"] for m in eligible if m["id"] in live)
        # The ceiling: the preset ∩ what the copies held, grown to the preset as every upgrade does.
        union = frozenset().union(*(ceilings[m["id"]] for m in eligible))
        kept_by_rule = preset & union
        grown = preset - union
        final = kept_by_rule | grown
        ext = _narrowest_external([dict(m["external_ceiling"] or {}) for m in eligible])
        rules = {"can_spawn": all(m["can_spawn"] for m in eligible),
                 "autonomous": all(m["autonomous"] for m in eligible),
                 "allowed_children": [c for c in (canon["allowed_children"] or ())
                                      if all(c in (m["allowed_children"] or ()) for m in eligible)],
                 "max_depth": min(m["max_depth"] for m in eligible)}

        def diff(m: dict[str, Any]) -> dict[str, Any]:
            had = ceilings[m["id"]]
            d = {"removed": sorted(had - final), "added": sorted(final - had)}
            for k in ("can_spawn", "autonomous", "max_depth"):
                if m[k] != rules[k]:
                    d[k] = [m[k], rules[k]]
            gone = sorted(set(m["allowed_children"] or ()) - set(rules["allowed_children"]))
            if gone:
                d["allowed_children_removed"] = gone
            if dict(m["external_ceiling"] or {}) != ext:
                d["external_ceiling"] = [dict(m["external_ceiling"] or {}), ext]
            if m["sponsor_principal_id"] != canon["sponsor_principal_id"]:
                d["sponsor"] = m["sponsor_principal_id"]
            if m["project_id"]:
                d["project_id"] = m["project_id"]
            return {k: v for k, v in d.items() if v}

        entry.update({"preset": labels[0], "ceiling": sorted(final), "grown_to_preset": sorted(grown),
                      "external_ceiling": ext, "rules": rules,
                      "differences": {"canonical": diff(canon), "copies": {m["id"]: diff(m) for m in copies}}})
        if busy:
            entry.update({"status": "deferred", "reason": "a run is in flight", "live": busy})
        else:
            entry.update({"status": "ready", "reason": None})
        out.append(entry)
    for e in out:
        e["digest"] = digest(e)
    return out


_RULE_WORDS = {"can_spawn": "Starts others", "autonomous": "On its own", "max_depth": "Max depth"}


def narrowing(p: dict[str, Any]) -> list[dict[str, Any]]:
    """Everything the merge takes from any copy (or the canonical), for the Owner's review:
    abilities beyond the preset, and spawn, autonomy, depth, children and external-limit rules."""
    diffs = [((p.get("differences") or {}).get("canonical") or {}),
             *(((p.get("differences") or {}).get("copies") or {}).values())]
    out: list[dict[str, Any]] = []
    removed = sorted({k for d in diffs for k in d.get("removed", [])})
    if removed:
        out.append({"kind": "abilities", "removed": removed})
    for key, label in _RULE_WORDS.items():
        seen = sorted({json.dumps(d[key]) for d in diffs if key in d})
        for pair in seen:
            before, after = json.loads(pair)
            out.append({"kind": "rule", "rule": key, "label": label, "from": before, "to": after})
    kids = sorted({c for d in diffs for c in d.get("allowed_children_removed", [])})
    if kids:
        out.append({"kind": "children", "removed": kids})
    if any("external_ceiling" in d for d in diffs):
        out.append({"kind": "external", "after": p.get("external_ceiling") or {}})
    return out


def store_plan(db: Any, org_id: str) -> dict[str, int]:
    """Boot and the maintenance tick: the plan, kept per role for Identity › Agents. Never merges."""
    if not _has_aliases(db) or not db.execute(_text("SELECT to_regclass('identity_agent_merge_plan') IS NOT NULL")).scalar():
        return {}
    entries = plan(db, org_id)
    db.execute(_text("DELETE FROM identity_agent_merge_plan WHERE org_id = :o"), {"o": org_id})
    for e in entries:
        db.execute(_text(
            "INSERT INTO identity_agent_merge_plan (org_id, role_key, status, reason, plan) VALUES "
            "(:o, :r, :s, :why, CAST(:p AS JSONB))"),
            {"o": org_id, "r": e["role_key"], "s": e["status"], "why": e["reason"], "p": json.dumps(e, default=str)})
    counts: dict[str, int] = {}
    for e in entries:
        counts[e["status"]] = counts.get(e["status"], 0) + 1
    counts["copies_ready"] = sum(len(e["copies"]) for e in entries if e["status"] == "ready")
    return counts


def stored_plan(db: Any, org_id: str, *, can_merge: bool = False) -> dict[str, Any]:
    """The plan Identity › Agents shows, as boot or the tick last stored it. `can_merge`: the
    viewer is an Owner in a person's session (anyone else sees the button disabled)."""
    rows = db.execute(_text(
        "SELECT role_key, status, reason, plan, computed_at FROM identity_agent_merge_plan WHERE org_id = :o "
        "ORDER BY status, role_key"), {"o": org_id}).mappings().all()
    roles = []
    for r in rows:
        p = dict(r["plan"] or {})
        roles.append({"role_key": r["role_key"], "name": p.get("name"), "status": r["status"], "reason": r["reason"],
                      "canonical": p.get("canonical"), "copies": len(p.get("copies") or []),
                      "kept": len(p.get("kept") or {}), "preset": p.get("preset"),
                      "ceiling_size": len(p.get("ceiling") or []),
                      "removed": sorted({k for d in (p.get("differences") or {}).get("copies", {}).values()
                                         for k in d.get("removed", [])}
                                        | set(((p.get("differences") or {}).get("canonical") or {}).get("removed", []))),
                      "narrowing": narrowing(p), "digest": p.get("digest") or digest(p),
                      "computed_at": r["computed_at"].isoformat()})
    ready = [r for r in roles if r["status"] == "ready"]
    return {"off": merge_off(), "roles": roles, "ready_roles": len(ready),
            "ready_copies": sum(r["copies"] for r in ready), "can_merge": can_merge}


def can_merge(db: Any, ctx: Any, org_id: str) -> bool:
    try:
        _require_owner(db, ctx, org_id)
        return True
    except Exception:  # noqa: BLE001 — anything but an Owner in a person's session
        return False


# ---- an Owner confirms --------------------------------------------------------------------------------

def _require_owner(db: Any, ctx: Any, org_id: str) -> None:
    from . import passports, users

    passports._require_human(ctx, "agent_passport:manage", org_id, db)  # noqa: SLF001
    if not users.is_owner(db, ctx.principal.id, org_id):
        raise MergeRefused("owner_only", 403)


def apply(db: Any, ctx: Any, org_id: str, *, confirmed: dict[str, str]) -> dict[str, Any]:
    """An Owner merges exactly the roles they reviewed: `confirmed` maps each role to the digest
    of the plan entry they were shown. The plan is computed again under a lock on every identity
    it touches; a role that is no longer ready with that same digest (a run started, a copy
    changed, another canonical) refuses the WHOLE confirm with PlanChanged — nothing merges.
    Audited as the Owner; the identity epoch moves in this transaction."""
    from . import authz

    if merge_off():
        raise MergeRefused("merge_off")
    _require_owner(db, ctx, org_id)
    if not confirmed:
        raise MergeRefused("nothing_confirmed", 422)
    roles = sorted(confirmed)
    entries = plan(db, org_id, role_keys=roles)
    ids = sorted({i for e in entries for i in (e["canonical"], *e["copies"]) if i})
    if ids:
        db.execute(_text("SELECT id FROM identity_principals WHERE id = ANY(:i) ORDER BY id FOR UPDATE"), {"i": ids})
        # read again under the lock: tokens take a share lock on what they stand on
        entries = plan(db, org_id, role_keys=roles)
    fresh = {e["role_key"]: e for e in entries}
    changed = [r for r in roles if r not in fresh or fresh[r]["status"] != "ready" or fresh[r]["digest"] != confirmed[r]]
    if changed:
        raise PlanChanged(changed)
    report: dict[str, Any] = {"merged": {}}
    grants = _grants(db, org_id)
    for r in roles:
        e = fresh[r]
        _merge_role(db, ctx, org_id, e, grants)
        report["merged"][e["canonical"]] = list(e["copies"])
    authz.bump_epoch(org_id, db=db, reason="agent.passport.merged")
    db.execute(_text("DELETE FROM identity_agent_merge_plan WHERE org_id = :o AND role_key = ANY(:r)"),
               {"o": org_id, "r": roles})
    return report


def _merge_role(db: Any, ctx: Any, org_id: str, e: dict[str, Any], grants: list[dict[str, Any]]) -> None:
    from . import lineage, passports

    canon, copies = e["canonical"], list(e["copies"])
    ids = [canon, *copies]
    had = _ceilings(db, ids)
    before = {r["agent_id"]: dict(r) for r in db.execute(_text(
        "SELECT agent_id, ceiling_preset, can_spawn, allowed_children, max_depth, autonomous, external_ceiling "
        "FROM identity_agent_passports WHERE agent_id = ANY(:i)"), {"i": ids}).mappings().all()}
    final = sorted(e["ceiling"])
    rules = e["rules"]
    db.execute(_text("DELETE FROM identity_agent_ceilings WHERE agent_id = :a AND NOT (permission_key = ANY(:k))"),
               {"a": canon, "k": final})
    for k in sorted(set(final) - had[canon]):
        db.execute(_text("INSERT INTO identity_agent_ceilings (agent_id, permission_key) VALUES (:a, :k) "
                         "ON CONFLICT DO NOTHING"), {"a": canon, "k": k})
    db.execute(_text(
        "UPDATE identity_agent_passports SET can_spawn = :s, autonomous = :au, allowed_children = :c, max_depth = :d, "
        "external_ceiling = CAST(:x AS JSONB), version = version + 1, updated_at = now() WHERE agent_id = :a"),
        {"a": canon, "s": rules["can_spawn"], "au": rules["autonomous"], "c": rules["allowed_children"],
         "d": rules["max_depth"], "x": json.dumps(e["external_ceiling"])})
    rewritten = _rewrite_references(db, copies, canon, grants)
    for c in copies:
        b = before[c]
        snapshot = {"ceiling": sorted(had[c]), "ceiling_preset": b["ceiling_preset"], "can_spawn": b["can_spawn"],
                    "allowed_children": list(b["allowed_children"] or ()), "max_depth": b["max_depth"],
                    "autonomous": b["autonomous"], "external_ceiling": dict(b["external_ceiling"] or {}),
                    "grants": rewritten.get(c, [])}
        db.execute(_text(
            "INSERT INTO identity_agent_aliases (agent_id, canonical_agent_id, org_id, role_key, reason, differences, "
            "snapshot) VALUES (:a, :c, :o, :r, :why, CAST(:d AS JSONB), CAST(:s AS JSONB)) "
            "ON CONFLICT (agent_id) DO NOTHING"),
            {"a": c, "c": canon, "o": org_id, "r": e["role_key"], "why": f"merged by {ctx.principal.id}",
             "d": json.dumps(e["differences"]["copies"].get(c, {})), "s": json.dumps(snapshot)})
        db.execute(_text(
            "UPDATE identity_principals SET status = 'revoked', status_changed_at = now(), status_changed_by = :by, "
            "status_reason = :why, updated_at = now() WHERE id = :a AND status = 'active'"),
            {"a": c, "by": ctx.principal.id, "why": f"merged into {canon}"})
        gone = passports.get(c, db=db)
        if gone is not None:
            lineage.passport_event(db, gone, "agent.passport.merged_into", ctx=ctx,
                                   details={"into": canon, "role_key": e["role_key"],
                                            **e["differences"]["copies"].get(c, {})})
    canon_p = passports.get(canon, db=db)
    if canon_p is not None:
        d = e["differences"]["canonical"]
        lineage.passport_event(db, canon_p, "agent.passport.merged", ctx=ctx,
                               details={"merged": len(copies), "first": copies[:5], "preset": e["preset"],
                                        "removed": d.get("removed", []), "added": d.get("added", []),
                                        "grown_to_preset": e["grown_to_preset"],
                                        **{k: v for k, v in d.items() if k not in ("removed", "added")}})


def _rewrite_references(db: Any, merged: list[str], canonical: str,
                        grants: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Open grants (active or suspended: a person may resume one) and Passport spawn rules that name
    a merged copy name the identity instead; each grant is already known to stay within the
    identity's projects. Closed grants are history. Last runs fold into the identity's.
    Returns copy -> [{id, canonical_added}] for unmerge."""
    gone = set(merged)
    out: dict[str, list[dict[str, Any]]] = {}
    for g in grants:
        agents, kids = list(g["agent_ids"] or ()), list(g["allowed_children"] or ())
        hit = gone & (set(agents) | set(kids))
        if not hit:
            continue
        added = canonical not in agents
        for c in hit:
            out.setdefault(c, []).append({"id": g["id"], "canonical_added": added})
        new_agents = list(dict.fromkeys(canonical if a in gone else a for a in agents))
        new_kids = list(dict.fromkeys(canonical if a in gone else a for a in kids))
        db.execute(_text("UPDATE identity_delegation_grants SET agent_ids = :a, allowed_children = :k "
                         "WHERE id = :g AND status = ANY(:s)"),
                   {"g": g["id"], "a": new_agents, "k": new_kids, "s": list(OPEN_GRANTS)})
        g["agent_ids"], g["allowed_children"] = new_agents, new_kids
    for a, kids in db.execute(_text("SELECT agent_id, allowed_children FROM identity_agent_passports "
                                    "WHERE allowed_children && CAST(:m AS TEXT[])"), {"m": merged}).all():
        db.execute(_text("UPDATE identity_agent_passports SET allowed_children = :k WHERE agent_id = :a"),
                   {"a": a, "k": list(dict.fromkeys(canonical if c in gone else c for c in kids))})
    db.execute(_text(
        "INSERT INTO identity_agent_last_run (agent_id, last_run_at) SELECT :c, max(last_run_at) "
        "FROM identity_agent_last_run WHERE agent_id = ANY(:m) HAVING max(last_run_at) IS NOT NULL "
        "ON CONFLICT (agent_id) DO UPDATE SET last_run_at = GREATEST(identity_agent_last_run.last_run_at, "
        "EXCLUDED.last_run_at)"), {"c": canonical, "m": merged})
    db.execute(_text("UPDATE identity_agent_aliases SET canonical_agent_id = :c WHERE canonical_agent_id = ANY(:m)"),
               {"c": canonical, "m": merged})
    return out


# ---- an Owner splits a seat back out ------------------------------------------------------------------

def unmerge(db: Any, ctx: Any, agent_id: str) -> dict[str, Any]:
    """The seat acts as itself again: the alias goes, its principal is active again with the
    Passport it had when it merged (ceiling, rules), the grants the merge rewrote name it again,
    and it is never proposed for a merge again. Audited as the Owner; the epoch moves."""
    from . import authz, lineage, passports

    row = db.execute(_text("SELECT agent_id, canonical_agent_id, org_id, role_key, snapshot FROM identity_agent_aliases "
                           "WHERE agent_id = :a FOR UPDATE"), {"a": agent_id}).mappings().first()
    if row is None:
        raise MergeRefused("not_merged", 404)
    org_id, canon = row["org_id"], row["canonical_agent_id"]
    if ctx.principal.org_id != org_id:
        raise MergeRefused("not_found", 404)
    _require_owner(db, ctx, org_id)
    # Never under a run: the split moves grants between the identity and the seat, and a run on
    # either would fail its next hop. Lock both (tokens take a share lock), then look.
    db.execute(_text("SELECT id FROM identity_principals WHERE id = ANY(:i) ORDER BY id FOR UPDATE"),
               {"i": sorted({agent_id, canon})})
    busy = sorted({agent_id, canon} & _live(db, org_id))
    if busy:
        raise MergeRefused("run_in_flight", 409, live=busy)
    snap = dict(row["snapshot"] or {})
    project = db.execute(_text("SELECT project_id FROM roles WHERE agent_id = :a"), {"a": agent_id}).scalar()
    db.execute(_text("DELETE FROM identity_agent_aliases WHERE agent_id = :a"), {"a": agent_id})
    principal = db.execute(_text("SELECT status, status_reason FROM identity_principals WHERE id = :a"),
                           {"a": agent_id}).first()
    if principal is None or passports.get(agent_id, db=db) is None:
        # a new project's seat that never had a Passport: it gets its own, on its role's preset
        seat = db.execute(_text("SELECT r.role_key, r.display_name FROM roles r WHERE r.agent_id = :a"),
                          {"a": agent_id}).mappings().first()
        canon_p = passports.get(canon, db=db)
        if seat is None or canon_p is None:
            raise MergeRefused("seat_gone", 409)
        passports.ensure_passport(org_id=org_id, agent_id=agent_id, role_key=seat["role_key"],
                                  display_name=seat["display_name"] or seat["role_key"],
                                  sponsor_principal_id=canon_p.sponsor_principal_id, db=db,
                                  preset=canon_p.ceiling_preset if canon_p.ceiling_preset != "custom" else None,
                                  created_by=ctx.principal.id)
    else:
        if principal[0] == "revoked" and str(principal[1] or "").startswith("merged into"):
            db.execute(_text("UPDATE identity_principals SET status = 'active', status_changed_at = now(), "
                             "status_changed_by = :by, status_reason = 'unmerged', updated_at = now() WHERE id = :a"),
                       {"a": agent_id, "by": ctx.principal.id})
        if "ceiling" in snap:
            db.execute(_text("DELETE FROM identity_agent_ceilings WHERE agent_id = :a"), {"a": agent_id})
            for k in snap["ceiling"]:
                db.execute(_text("INSERT INTO identity_agent_ceilings (agent_id, permission_key) VALUES (:a, :k) "
                                 "ON CONFLICT DO NOTHING"), {"a": agent_id, "k": k})
            db.execute(_text(
                "UPDATE identity_agent_passports SET ceiling_preset = :p, can_spawn = :s, autonomous = :au, "
                "allowed_children = :c, max_depth = :d, external_ceiling = CAST(:x AS JSONB), version = version + 1, "
                "updated_at = now() WHERE agent_id = :a"),
                {"a": agent_id, "p": snap.get("ceiling_preset"), "s": bool(snap.get("can_spawn")),
                 "au": bool(snap.get("autonomous")), "c": list(snap.get("allowed_children") or []),
                 "d": int(snap.get("max_depth", 3)), "x": json.dumps(snap.get("external_ceiling") or {})})
    for g in snap.get("grants") or []:
        ga = db.execute(_text("SELECT agent_ids FROM identity_delegation_grants WHERE id = :g AND status = ANY(:s)"),
                        {"g": g["id"], "s": list(OPEN_GRANTS)}).scalar()
        if ga is None:
            continue
        agents = list(ga)
        if g.get("canonical_added") and canon in agents:
            agents = [agent_id if a == canon else a for a in agents]
        elif agent_id not in agents:
            agents.append(agent_id)
        db.execute(_text("UPDATE identity_delegation_grants SET agent_ids = :a WHERE id = :g"),
                   {"g": g["id"], "a": list(dict.fromkeys(agents))})
    # Grants made AFTER the merge for the split-out project alone follow the seat; one that also
    # covers other projects stays on the identity and is named for the Owner to look at.
    moved, flagged = [], []
    if project:
        for gid, agents, projects in db.execute(_text(
                "SELECT id, agent_ids, project_ids FROM identity_delegation_grants WHERE org_id = :o "
                "AND status = ANY(:s) AND :c = ANY(agent_ids) AND :p = ANY(project_ids)"),
                {"o": org_id, "s": list(OPEN_GRANTS), "c": canon, "p": project}).all():
            if set(projects or ()) == {project}:
                new = list(dict.fromkeys(agent_id if a == canon else a for a in agents))
                db.execute(_text("UPDATE identity_delegation_grants SET agent_ids = :a WHERE id = :g"),
                           {"g": gid, "a": new})
                moved.append(gid)
            else:
                flagged.append(gid)
    db.execute(_text("INSERT INTO identity_agent_unmerged (agent_id, org_id, unmerged_by) VALUES (:a, :o, :by) "
                     "ON CONFLICT (agent_id) DO NOTHING"), {"a": agent_id, "o": org_id, "by": ctx.principal.id})
    authz.bump_epoch(org_id, db=db, reason="agent.passport.unmerged")
    mine, theirs = passports.get(agent_id, db=db), passports.get(canon, db=db)
    if mine is not None:
        lineage.passport_event(db, mine, "agent.passport.unmerged", ctx=ctx, details={"from": canon})
    if theirs is not None:
        lineage.passport_event(db, theirs, "agent.passport.unmerged", ctx=ctx, details={"split": agent_id})
    return {"agent_id": agent_id, "from": canon, "restored": "ceiling" in snap, "grants_moved": moved,
            "grants_kept_on_identity": flagged}
