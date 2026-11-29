"""One agent identity per role per org (BOSSAPP-1538; docs/design/AGENT_IDENTITY_PER_ROLE.md).

Every project copies the default role agents: each copy is a `roles` row (a SEAT, with its own
roles.agent_id). The seat stays — the agent world keys versions, fingerprints, keys and events on
it — but it is not its own identity: `identity_agent_aliases` maps it to the org's one principal
and Passport for that role, and `runs.agent_for_role` resolves through it (`identity_of`).

    identity_of(db, agent_id)          the identity a seat acts as (itself when not an alias)
    attach_seat(db, ...)               a NEW default seat joins its role's identity (no principal)
    reconcile(db, org_id)              merge the copies an earlier version minted, safely

`reconcile` is idempotent and resumable, and never widens authority:

  * only DEFAULT copies merge (born by the spec pack or BOSS, not a clone, not a person's): a
    customised agent stays its own identity;
  * a copy is left alone when anything on it could carry authority into another project: a
    'custom' (person-set) ceiling, a role binding or group membership, a live API key, an active
    grant reaching past its own project, a suspended or revoked status. A copy with a LIVE run
    credential waits for a later pass, so a run in flight is never cut;
  * the canonical Passport becomes the NARROWEST of the merged ones (ceiling intersection, lowest
    external level, spawn/autonomy only if all had it, smallest depth); each difference is kept on
    the alias row and in an `agent.passport.merged` lineage event for the operator to review;
  * a merged principal is revoked ('merged into …') with `agent.passport.merged_into`, never
    deleted, so its run credentials, audit and lineage keep reading by name.
"""
from __future__ import annotations

import json
import logging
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
_LEVEL = {"none": 0, "read": 1, "write": 2}

log = logging.getLogger("boss.identity.agent_merge")


def _text(sql: str):
    from sqlalchemy import text

    return text(sql)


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
        "SELECT x.agent_id, x.merged_at, x.reason, x.differences, p.display_name FROM identity_agent_aliases x "
        "LEFT JOIN identity_principals p ON p.id = x.agent_id WHERE x.canonical_agent_id = :a "
        "ORDER BY x.merged_at, x.agent_id"), {"a": agent_id}).mappings().all()
    return [{"agent_id": r["agent_id"], "name": r["display_name"], "merged_at": r["merged_at"].isoformat(),
             "reason": r["reason"], "differences": dict(r["differences"] or {})} for r in rows]


def is_default_seat(born_by: Optional[str], born_kind: Optional[str]) -> bool:
    return (born_by or "") in SYSTEM_BORN and (born_kind or "") != "clone"


def canonical_for_role(db: Any, org_id: str, role_key: str) -> Optional[str]:
    """The org's identity for a default role: the target existing aliases name, else the oldest
    active default identity that nothing marks as customised or as holding outside authority."""
    if not _has_aliases(db):
        return None
    found = db.execute(_text(
        "SELECT x.canonical_agent_id FROM identity_agent_aliases x JOIN identity_principals p "
        "ON p.id = x.canonical_agent_id AND p.status = 'active' WHERE x.org_id = :o AND x.role_key = :r "
        "ORDER BY x.merged_at LIMIT 1"), {"o": org_id, "r": role_key}).scalar()
    if found:
        return found
    group = [m for m in _members(db, org_id, role_key=role_key) if m["status"] == "active" and _default(m)]
    if not group:
        return None
    ids = [m["id"] for m in group]
    elsewhere = _authority_elsewhere(db, org_id, ids)
    reach = _reaching_grants(db, org_id, ids)
    return next((m["id"] for m in group if m["id"] not in elsewhere and m["id"] not in reach), None)


def _projects_of(db: Any, ids: list[str]) -> dict[str, set[str]]:
    """The projects each identity works in: its own seat's, and every seat merged into it."""
    out: dict[str, set[str]] = {i: set() for i in ids}
    for ident, project in db.execute(_text(
            "SELECT coalesce(x.canonical_agent_id, r.agent_id), r.project_id FROM roles r "
            "LEFT JOIN identity_agent_aliases x ON x.agent_id = r.agent_id "
            "WHERE r.agent_id = ANY(:i) OR x.canonical_agent_id = ANY(:i)"), {"i": ids}).all():
        out.setdefault(ident, set()).add(project)
    return out


def _reaching_grants(db: Any, org_id: str, ids: list[str]) -> dict[str, str]:
    """id -> an active grant naming it for a project it does not work in. Moving such an identity
    into more projects (or more projects into it) would widen what that grant lets it do."""
    projects = _projects_of(db, ids)
    out: dict[str, str] = {}
    for g in _grants(db, org_id):
        for a in g["agent_ids"] or ():
            if a in projects and set(g["project_ids"] or ()) - projects[a]:
                out.setdefault(a, g["id"])
    return out


def _authority_elsewhere(db: Any, org_id: str, ids: list[str]) -> set[str]:
    """The ids holding authority that is not the role's own: a role binding, a group, a live key."""
    rows = db.execute(_text(
        "SELECT subject_id FROM identity_role_bindings WHERE org_id = :o AND subject_type = 'principal' "
        "AND subject_id = ANY(:i) "
        "UNION SELECT principal_id FROM identity_group_members WHERE principal_id = ANY(:i) "
        "UNION SELECT principal_id FROM identity_api_credentials WHERE principal_id = ANY(:i) "
        "AND revoked_at IS NULL"), {"o": org_id, "i": list(ids)}).scalars().all()
    return set(rows)


def attach_seat(db: Any, *, org_id: str, agent_id: str, role_key: str, born_by: Optional[str],
                born_kind: Optional[str]) -> Optional[str]:
    """A default seat with no identity yet joins its role's identity: the alias row, no new
    principal. Returns the canonical id, or None when the seat must get its own identity."""
    if not AGENT_ID.match(agent_id or "") or not is_default_seat(born_by, born_kind) or not _has_aliases(db):
        return None
    canonical = canonical_for_role(db, org_id, role_key)
    if not canonical or canonical == agent_id:
        return None
    db.execute(_text(
        "INSERT INTO identity_agent_aliases (agent_id, canonical_agent_id, org_id, role_key, reason) "
        "VALUES (:a, :c, :o, :r, 'new project seat') ON CONFLICT (agent_id) DO NOTHING"),
        {"a": agent_id, "c": canonical, "o": org_id, "r": role_key})
    return canonical


# ---- the merge ----------------------------------------------------------------------------------------

def _members(db: Any, org_id: str, *, role_key: Optional[str] = None) -> list[dict[str, Any]]:
    rows = db.execute(_text(
        "SELECT p.id, a.role_key, p.status, p.created_at, p.created_by, p.display_name, a.ceiling_preset, "
        " a.can_spawn, a.allowed_children, a.max_depth, a.autonomous, a.external_ceiling, a.version, "
        " a.sponsor_principal_id, r.project_id, r.born_by, r.born_from->>'kind' AS born_kind, (r.agent_id IS NOT NULL) AS seated, "
        " lr.last_run_at "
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


def _live(db: Any, org_id: str) -> set[str]:
    """Agents a live (unexpired, unrevoked) run credential names, as subject or chain hop."""
    rows = db.execute(_text(
        "SELECT DISTINCT split_part(h, '#', 1) FROM identity_run_credentials r, LATERAL ("
        " SELECT r.subject_principal_id AS h UNION ALL SELECT jsonb_array_elements_text(CASE WHEN "
        " jsonb_typeof(r.chain) = 'array' THEN r.chain ELSE '[]'::jsonb END)) x "
        "WHERE r.org_id = :o AND r.revoked_at IS NULL AND r.expires_at > now()"), {"o": org_id}).scalars().all()
    return set(rows)


def _grants(db: Any, org_id: str) -> list[dict[str, Any]]:
    rows = db.execute(_text(
        "SELECT id, agent_ids, project_ids, allowed_children, authority_kind FROM identity_delegation_grants "
        "WHERE org_id = :o AND status = 'active'"), {"o": org_id}).mappings().all()
    return [dict(r) for r in rows]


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
    # run history first (latest), then a person's active grant, then the oldest identity
    return sorted(group, key=lambda m: (m["last_run_at"] is None,
                                        -(m["last_run_at"].timestamp() if m["last_run_at"] else 0),
                                        m["id"] not in granted, m["created_at"], m["id"]))[0]


def reconcile(db: Any, org_id: str, *, now: Any = None) -> dict[str, Any]:
    """Merge the default copies of each role into one identity. Returns a report:
    {merged: {canonical: [ids]}, kept: {id: reason}, deferred: [ids], narrowed: {canonical: diff}}."""
    from . import lineage, passports

    report: dict[str, Any] = {"merged": {}, "kept": {}, "deferred": [], "narrowed": {}}
    if not _has_aliases(db):
        return report
    members = _members(db, org_id)
    by_role: dict[str, list[dict[str, Any]]] = {}
    for m in members:
        by_role.setdefault(m["role_key"], []).append(m)
    # Quick exit: no role has two identities left to consider.
    if not any(len(g) > 1 for g in by_role.values()):
        return report
    live = _live(db, org_id)
    grants = _grants(db, org_id)
    ids = [m["id"] for m in members]
    elsewhere = _authority_elsewhere(db, org_id, ids)
    named: dict[str, list[dict[str, Any]]] = {}
    for g in grants:
        for a in g["agent_ids"] or ():
            named.setdefault(a, []).append(g)
    person_granted = {a for a, gs in named.items() if any(not g["authority_kind"] for g in gs)}
    reach = _reaching_grants(db, org_id, ids)
    existing = {r[0]: r[1] for r in db.execute(_text(
        "SELECT DISTINCT ON (role_key) role_key, canonical_agent_id FROM identity_agent_aliases WHERE org_id = :o "
        "ORDER BY role_key, merged_at"), {"o": org_id}).all()}

    def why_not(m: dict[str, Any]) -> Optional[str]:
        if not _default(m):
            return "customised"
        if m["status"] != "active":
            return m["status"]
        if m["id"] in elsewhere:
            return "holds a role binding, group or key"
        if m["id"] in reach:
            return f"grant {reach[m['id']]} reaches past its projects"
        return None

    for role_key, group in sorted(by_role.items()):
        if len(group) < 2:
            continue
        eligible = []
        for m in group:
            reason = why_not(m)
            if reason:
                report["kept"][m["id"]] = reason
            else:
                eligible.append(m)
        if len(eligible) < 2:
            continue
        canon = _pick_canonical(eligible, existing.get(role_key), person_granted)
        merging = [m for m in eligible if m["id"] != canon["id"] and m["id"] not in live]
        report["deferred"] += sorted(m["id"] for m in eligible if m["id"] != canon["id"] and m["id"] in live)
        if not merging:
            continue
        # Lock in id order (the canonical and every copy), so two passes never cross.
        lock_ids = sorted([canon["id"], *(m["id"] for m in merging)])
        db.execute(_text("SELECT id FROM identity_principals WHERE id = ANY(:i) ORDER BY id FOR UPDATE"),
                   {"i": lock_ids})
        # Read again under the lock: a copy suspended, or handed a run credential (tokens take a
        # share lock on the principals they stand on), since the first read stays as it is.
        still = set(db.execute(_text("SELECT id FROM identity_principals WHERE id = ANY(:i) AND status = 'active'"),
                               {"i": lock_ids}).scalars().all())
        late = _live(db, org_id)
        report["deferred"] += sorted(m["id"] for m in merging if m["id"] in late)
        merging = [m for m in merging if m["id"] in still and m["id"] not in late]
        if not merging or canon["id"] not in still:
            continue
        lock_ids = sorted([canon["id"], *(m["id"] for m in merging)])
        ceilings = _ceilings(db, lock_ids)
        all_m = [canon, *merging]
        final_ceiling = frozenset.intersection(*(ceilings[m["id"]] for m in all_m))
        final_ext = _narrowest_external([dict(m["external_ceiling"] or {}) for m in all_m])
        final_spawn = all(m["can_spawn"] for m in all_m)
        final_auto = all(m["autonomous"] for m in all_m)
        kids = [c for c in (canon["allowed_children"] or ()) if all(c in (m["allowed_children"] or ()) for m in all_m)]
        final_depth = min(m["max_depth"] for m in all_m)
        narrowed = {k: v for k, v in {
            "ceiling_removed": sorted(ceilings[canon["id"]] - final_ceiling),
            "external_ceiling": ({"before": dict(canon["external_ceiling"] or {}), "after": final_ext}
                                 if final_ext != dict(canon["external_ceiling"] or {}) else None),
            "can_spawn": (canon["can_spawn"], final_spawn) if canon["can_spawn"] != final_spawn else None,
            "autonomous": (canon["autonomous"], final_auto) if canon["autonomous"] != final_auto else None,
            "allowed_children_removed": sorted(set(canon["allowed_children"] or ()) - set(kids)) or None,
            "max_depth": (canon["max_depth"], final_depth) if canon["max_depth"] != final_depth else None,
        }.items() if v}
        if narrowed:
            db.execute(_text("DELETE FROM identity_agent_ceilings WHERE agent_id = :a AND NOT "
                             "(permission_key = ANY(:k))"), {"a": canon["id"], "k": sorted(final_ceiling)})
            db.execute(_text(
                "UPDATE identity_agent_passports SET can_spawn = :s, autonomous = :au, allowed_children = :c, "
                "max_depth = :d, external_ceiling = CAST(:e AS JSONB), version = version + 1, updated_at = now() "
                "WHERE agent_id = :a"),
                {"a": canon["id"], "s": final_spawn, "au": final_auto, "c": kids, "d": final_depth,
                 "e": json.dumps(final_ext)})
            report["narrowed"][canon["id"]] = narrowed
        for m in merging:
            diff = {k: v for k, v in {
                "ceiling_dropped": sorted(ceilings[m["id"]] - final_ceiling),
                "project_id": m["project_id"],
                "display_name": m["display_name"] if m["display_name"] != canon["display_name"] else None,
                "sponsor": (m["sponsor_principal_id"]
                            if m["sponsor_principal_id"] != canon["sponsor_principal_id"] else None),
            }.items() if v}
            db.execute(_text(
                "INSERT INTO identity_agent_aliases (agent_id, canonical_agent_id, org_id, role_key, reason, "
                "differences) VALUES (:a, :c, :o, :r, :why, CAST(:d AS JSONB)) ON CONFLICT (agent_id) DO NOTHING"),
                {"a": m["id"], "c": canon["id"], "o": org_id, "r": role_key,
                 "why": "default copy of the role", "d": json.dumps(diff, default=str)})
            db.execute(_text(
                "UPDATE identity_principals SET status = 'revoked', status_changed_at = now(), status_changed_by = :by, "
                "status_reason = :why, updated_at = now() WHERE id = :a AND status = 'active'"),
                {"a": m["id"], "by": ACTOR, "why": f"merged into {canon['id']}"})
        merged_ids = [m["id"] for m in merging]
        _rewrite_references(db, org_id, merged_ids, canon["id"], grants)
        canon_p = passports.get(canon["id"], db=db)
        for m in merging:
            gone = passports.get(m["id"], db=db)
            if gone is not None:
                lineage.passport_event(db, gone, "agent.passport.merged_into", actor_id=ACTOR,
                                       details={"into": canon["id"], "role_key": role_key,
                                                "project": m["project_id"]})
        if canon_p is not None:
            lineage.passport_event(db, canon_p, "agent.passport.merged", actor_id=ACTOR,
                                   details={"merged": len(merged_ids), "first": merged_ids[:5],
                                            "narrowed": narrowed})
        report["merged"][canon["id"]] = merged_ids
    if report["merged"]:
        log.info("agent identities: %d role(s) merged (%d copies), %d deferred", len(report["merged"]),
                 sum(len(v) for v in report["merged"].values()), len(report["deferred"]))
    return report


def _rewrite_references(db: Any, org_id: str, merged: list[str], canonical: str,
                        grants: Iterable[dict[str, Any]]) -> None:
    """Active grants and Passport spawn rules that name a merged copy name the identity instead
    (each grant is already known to be scoped to that copy's own project). Inactive grants are
    history and stay as they were. The copies' last runs fold into the identity's."""
    gone = set(merged)
    for g in grants:
        agents, kids = list(g["agent_ids"] or ()), list(g["allowed_children"] or ())
        if not (gone & set(agents)) and not (gone & set(kids)):
            continue
        new_agents = list(dict.fromkeys(canonical if a in gone else a for a in agents))
        new_kids = list(dict.fromkeys(canonical if a in gone else a for a in kids))
        db.execute(_text("UPDATE identity_delegation_grants SET agent_ids = :a, allowed_children = :k "
                         "WHERE id = :g AND status = 'active'"), {"g": g["id"], "a": new_agents, "k": new_kids})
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
