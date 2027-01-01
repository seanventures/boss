"""The obligation register: obligations held in the knowledge graph, versioned, diffable.

Layout in the KG (ontology pack ``banking-regulatory``):

* one ``rulebook_version`` node per (rulebook, version), holding the source's hash, format,
  effective date and counts; it ``contains`` (edge) each obligation of that version;
* one ``obligation`` node per obligation per version (verbatim text as the node body).

A NEW VERSION is a new ``rulebook_version`` with its own obligation nodes; earlier versions are
never rewritten, so any two versions can be diffed by the obligation key (the paragraph number the
rulebook prints). ``diff_versions`` reports added, changed and removed obligations.
"""
from __future__ import annotations

import json
from typing import Any, Mapping, Optional, Sequence

from sqlalchemy import text
from sqlalchemy.engine import Connection

from ..core import now_utc
from ..knowledge import ontology_packs
from ..knowledge.store import PostgresKnowledgeStore
from .model import (KIND_OBLIGATION, KIND_RULEBOOK_VERSION, OBLIGATION_STATUSES, OBLIGATION_TYPES, PACK_ID,
                    ObligationRefused, ParsedRulebook, slug, version_key)
from .parse import parse_rulebook

STORE = PostgresKnowledgeStore()
#: The fields whose change makes an obligation "changed" (page and heading moving is not a change).
COMPARED = ("text", "type", "applies_to", "effective_date", "status", "data_classes")
MAX_LIMIT = 1000


def ensure_pack(connection: Connection, *, project_id: str, set_by: str = "system") -> None:
    """Grant the project the ontology pack that holds the obligation kinds (idempotent)."""
    if not ontology_packs.has_pack(connection, project_id=project_id, pack_id=PACK_ID):
        ontology_packs.set_project_pack(connection, project_id=project_id, pack_id=PACK_ID, set_by=set_by)


def _require_pack(connection: Connection, project_id: str) -> None:
    kinds = ontology_packs.effective_node_kinds(connection, project_id=project_id)
    if KIND_OBLIGATION not in kinds or KIND_RULEBOOK_VERSION not in kinds:
        raise ObligationRefused(
            f"Project {project_id!r} has no ontology pack granting obligations: assign the "
            f"'{PACK_ID}' pack first (POST /v1/knowledge/packs, or regulatory.ensure_pack).")


def _public(row: Mapping[str, Any]) -> dict[str, Any]:
    a = dict(row["attrs"] or {})
    return {
        "id": row["id"], "obligation_key": a.get("obligation_key"), "key": a.get("key"),
        "rulebook_id": a.get("rulebook_id"), "version": a.get("version"),
        "source": {"document": a.get("rulebook_title"), "section": a.get("section"),
                   "heading": a.get("heading"), "page": a.get("page"), "version": a.get("version"),
                   "sha256": a.get("source_sha256")},
        "text": row["body"], "type": a.get("type"), "applies_to": a.get("applies_to") or [],
        "effective_date": a.get("effective_date"), "effective_explicit": bool(a.get("effective_explicit")),
        "status": a.get("status"),
        "data_classes": a.get("data_classes") or [], "synthetic": bool(a.get("synthetic")),
    }


def _version_public(row: Mapping[str, Any]) -> dict[str, Any]:
    a = dict(row["attrs"] or {})
    return {k: a.get(k) for k in (
        "rulebook_id", "version", "title", "regulator", "effective_date", "status", "source_format",
        "source_sha256", "source_name", "obligation_count", "ingested_at", "ingested_by", "synthetic")} | {
        "id": row["id"]}


def list_rulebooks(connection: Connection, *, project_id: str) -> list[dict[str, Any]]:
    """Every ingested rulebook version, newest version first within each rulebook."""
    _require_pack(connection, project_id)
    rows = connection.execute(text(
        "SELECT id, attrs FROM kg_nodes WHERE project_id = :p AND kind = :k AND valid_to IS NULL"),
        {"p": project_id, "k": KIND_RULEBOOK_VERSION}).mappings().all()
    out = [_version_public(r) for r in rows]
    out.sort(key=lambda v: version_key(v["version"] or ""), reverse=True)
    out.sort(key=lambda v: v["rulebook_id"] or "")  # stable: newest version first within a rulebook
    return out


def _versions(connection: Connection, project_id: str, rulebook_id: str) -> list[dict[str, Any]]:
    return [v for v in list_rulebooks(connection, project_id=project_id) if v["rulebook_id"] == rulebook_id]


def latest_version(connection: Connection, *, project_id: str, rulebook_id: str) -> Optional[str]:
    versions = _versions(connection, project_id, rulebook_id)
    return versions[0]["version"] if versions else None


def _obligations_of(connection: Connection, project_id: str, rulebook_id: str, version: str) -> list[dict[str, Any]]:
    rows = connection.execute(text(
        "SELECT id, body, attrs FROM kg_nodes WHERE project_id = :p AND kind = :k AND valid_to IS NULL "
        "AND attrs->>'rulebook_id' = :r AND attrs->>'version' = :v ORDER BY (attrs->>'ordinal')::int, id"),
        {"p": project_id, "k": KIND_OBLIGATION, "r": rulebook_id, "v": version}).mappings().all()
    return [_public(r) for r in rows]


def list_obligations(
    connection: Connection, *, project_id: str, rulebook_id: Optional[str] = None,
    version: Optional[str] = None, status: Optional[str] = None, type: Optional[str] = None,  # noqa: A002
    data_class: Optional[str] = None, query: Optional[str] = None, limit: int = 200, offset: int = 0,
) -> dict[str, Any]:
    """The register. Without ``version`` each rulebook shows its LATEST version; without
    ``rulebook_id`` every rulebook. Filters: status, type, one data-class tag, a text substring.
    Returns ``{"obligations": [...], "total": n}`` (total before paging)."""
    _require_pack(connection, project_id)
    if status and status not in OBLIGATION_STATUSES:
        raise ObligationRefused(f"status must be one of {', '.join(OBLIGATION_STATUSES)}.")
    if type and type not in OBLIGATION_TYPES:
        raise ObligationRefused(f"type must be one of {', '.join(OBLIGATION_TYPES)}.")
    books = [v for v in list_rulebooks(connection, project_id=project_id)
             if (not rulebook_id or v["rulebook_id"] == rulebook_id)]
    if version:
        wanted = {(v["rulebook_id"], v["version"]) for v in books if v["version"] == version.lstrip("vV")}
    else:
        wanted, seen = set(), set()
        for v in books:  # newest first per rulebook
            if v["rulebook_id"] not in seen:
                seen.add(v["rulebook_id"])
                wanted.add((v["rulebook_id"], v["version"]))
    items: list[dict[str, Any]] = []
    for rid, ver in sorted(wanted):
        items += _obligations_of(connection, project_id, rid, ver)
    needle = (query or "").strip().lower()
    items = [o for o in items
             if (not status or o["status"] == status) and (not type or o["type"] == type)
             and (not data_class or data_class in o["data_classes"])
             and (not needle or needle in o["text"].lower())]
    limit = max(1, min(int(limit), MAX_LIMIT))
    offset = max(0, int(offset))
    return {"obligations": items[offset:offset + limit], "total": len(items)}


def get_obligation(connection: Connection, *, project_id: str, obligation_id: str) -> dict[str, Any]:
    row = connection.execute(text(
        "SELECT id, body, attrs FROM kg_nodes WHERE project_id = :p AND id = :i AND kind = :k "
        "AND valid_to IS NULL"), {"p": project_id, "i": obligation_id, "k": KIND_OBLIGATION}).mappings().first()
    if row is None:
        raise LookupError(f"There is no obligation {obligation_id!r} in this project.")
    return _public(row)


# ── diff ───────────────────────────────────────────────────────────────────────────────────────

def _norm(o: Mapping[str, Any], field: str) -> Any:
    v = o.get(field)
    if field == "text":
        return " ".join(str(v or "").lower().split())
    if field in ("applies_to", "data_classes"):
        return sorted(str(x).lower() for x in (v or []))
    return v


def diff_obligation_sets(before: Sequence[Mapping[str, Any]], after: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Compare two obligation lists by ``key`` (pure). ``changed`` entries carry the fields that
    differ and the before and after obligation. An obligation that only moved to another key with
    identical text is reported as ``changed`` with ``fields: ["key"]`` rather than added+removed."""
    def key(o: Mapping[str, Any]) -> str:
        return str(o.get("key") or (o.get("obligation_key") or "").split(":", 1)[-1])

    old = {key(o): o for o in before}
    new = {key(o): o for o in after}
    added = [new[k] for k in new if k not in old]
    removed = [old[k] for k in old if k not in new]
    changed: list[dict[str, Any]] = []
    unchanged = 0
    for k in new:
        if k in old:
            explicit = old[k].get("effective_explicit") or new[k].get("effective_explicit")
            fields = [f for f in COMPARED if (f != "effective_date" or explicit)
                      and _norm(old[k], f) != _norm(new[k], f)]
            if fields:
                changed.append({"key": k, "fields": fields, "before": old[k], "after": new[k]})
            else:
                unchanged += 1
    for a in list(added):
        match = next((r for r in removed if _norm(r, "text") == _norm(a, "text")), None)
        if match is not None:
            added.remove(a)
            removed.remove(match)
            changed.append({"key": key(a), "fields": ["key"], "before": match, "after": a})
    return {"added": added, "removed": removed, "changed": changed,
            "summary": {"added": len(added), "removed": len(removed), "changed": len(changed),
                        "unchanged": unchanged}}


def diff_versions(connection: Connection, *, project_id: str, rulebook_id: str,
                  from_version: str, to_version: str) -> dict[str, Any]:
    """What changed between two ingested versions of one rulebook (added, changed, removed)."""
    _require_pack(connection, project_id)
    have = {v["version"] for v in _versions(connection, project_id, rulebook_id)}
    frm, to = str(from_version).lstrip("vV"), str(to_version).lstrip("vV")
    for v in (frm, to):
        if v not in have:
            raise LookupError(f"Rulebook {rulebook_id!r} has no ingested version {v!r} "
                              f"(has: {', '.join(sorted(have, key=version_key)) or 'none'}).")
    result = diff_obligation_sets(_obligations_of(connection, project_id, rulebook_id, frm),
                                  _obligations_of(connection, project_id, rulebook_id, to))
    return {"rulebook_id": rulebook_id, "from_version": frm, "to_version": to, **result}


# ── ingest ─────────────────────────────────────────────────────────────────────────────────────

def ingest_parsed(connection: Connection, *, project_id: str, parsed: ParsedRulebook,
                  rulebook_id: Optional[str] = None, source_name: str = "", source_url: str = "",
                  actor_kind: str = "person", actor_ref: Optional[str] = None, replace: bool = False,
                  synthetic: bool = False) -> dict[str, Any]:
    _require_pack(connection, project_id)
    rid = slug(rulebook_id or parsed.title)
    if not rid:
        raise ObligationRefused("A rulebook needs a title or a rulebook_id.")
    tier = "governed" if actor_kind == "person" else "inferred"
    existing = [v for v in _versions(connection, project_id, rid) if v["version"] == parsed.version]
    if existing:
        if existing[0]["source_sha256"] == parsed.source_sha256 and not replace:
            return {**_summary(connection, project_id, rid, parsed.version), "created": False}
        if not replace:
            raise ObligationRefused(
                f"Version {parsed.version} of {rid!r} is already ingested from a different file. "
                "Ingest the new text as a new version, or pass replace to overwrite this one.")
        for old in _obligations_of(connection, project_id, rid, parsed.version):
            STORE.delete_node(connection, project_id=project_id, node_id=old["id"], actor_kind=actor_kind)
    now = now_utc().isoformat()
    version_id = STORE.upsert_node(
        connection, project_id=project_id, kind=KIND_RULEBOOK_VERSION,
        node_key=f"rulebook_version:{rid}:{parsed.version}", name=f"{parsed.title} v{parsed.version}",
        body=parsed.regulator, trust_tier=tier, actor_kind=actor_kind, actor_ref=actor_ref,
        attrs={"rulebook_id": rid, "version": parsed.version, "title": parsed.title,
               "regulator": parsed.regulator, "effective_date": parsed.effective_date, "status": parsed.status,
               "source_format": parsed.source_format, "source_sha256": parsed.source_sha256,
               "source_name": source_name, "source_url": source_url, "ingested_at": now,
               "ingested_by": actor_ref or actor_kind, "obligation_count": len(parsed.obligations),
               "synthetic": synthetic})
    ids: list[str] = []
    for ordinal, o in enumerate(parsed.obligations):
        node_id = STORE.upsert_node(
            connection, project_id=project_id, kind=KIND_OBLIGATION,
            node_key=f"obligation:{rid}:{parsed.version}:{o.key}", name=f"{o.key} {o.heading}".strip(),
            body=o.text, trust_tier=tier, actor_kind=actor_kind, actor_ref=actor_ref,
            attrs={"rulebook_id": rid, "rulebook_title": parsed.title, "version": parsed.version,
                   "key": o.key, "obligation_key": f"{rid}:{o.key}", "ordinal": ordinal,
                   "section": o.section, "heading": o.heading, "page": o.page, "type": o.type,
                   "applies_to": o.applies_to, "effective_date": o.effective_date,
                   "effective_explicit": o.effective_explicit, "status": o.status,
                   "data_classes": o.data_classes, "source_sha256": parsed.source_sha256,
                   "synthetic": synthetic, "compared": list(COMPARED)})
        STORE.upsert_edge(connection, project_id=project_id, src_id=version_id, dst_id=node_id,
                          kind="contains", actor_kind=actor_kind, actor_ref=actor_ref)
        ids.append(node_id)
    STORE.audit(connection, project_id=project_id, action="obligations.ingest", entity_id=version_id,
                actor_kind=actor_kind, actor_ref=actor_ref,
                detail={"rulebook_id": rid, "version": parsed.version, "obligations": len(ids),
                        "source_sha256": parsed.source_sha256, "replace": replace})
    return {**_summary(connection, project_id, rid, parsed.version), "created": True,
            "skipped": parsed.skipped[:50]}


def _summary(connection: Connection, project_id: str, rid: str, version: str) -> dict[str, Any]:
    versions = _versions(connection, project_id, rid)
    me = next(v for v in versions if v["version"] == version)
    ordered = sorted((v["version"] for v in versions), key=version_key)
    idx = ordered.index(version)
    previous = ordered[idx - 1] if idx > 0 else None
    out: dict[str, Any] = {
        "rulebook_id": rid, "version": version, "rulebook_version_id": me["id"], "title": me["title"],
        "obligation_count": me["obligation_count"], "source_sha256": me["source_sha256"],
        "previous_version": previous, "diff": None}
    if previous:
        out["diff"] = diff_versions(connection, project_id=project_id, rulebook_id=rid,
                                    from_version=previous, to_version=version)
    return out


def ingest_rulebook(
    connection: Connection, *, project_id: str, payload: bytes, filename: str = "rulebook",
    version: Optional[str] = None, rulebook_id: Optional[str] = None, title: Optional[str] = None,
    regulator: Optional[str] = None, effective_date: Optional[str] = None, source_url: str = "",
    actor_kind: str = "person", actor_ref: Optional[str] = None, replace: bool = False,
    synthetic: bool = False, refiner: Any = None,
) -> dict[str, Any]:
    """Read a rulebook file (PDF, HTML or text) and hold its obligations in the KG.

    Deterministic by default (no model). ``refiner`` (optional) is a callable
    ``refiner(obligations) -> obligations`` such as ``refine.engine_refiner(...)``: it may
    re-classify type, scope and data classes, never the text. Ingesting the same file twice is a
    no-op; the same version from a different file is refused unless ``replace``. When an earlier
    version exists the result carries ``diff`` against it."""
    parsed = parse_rulebook(payload, filename, title=title, version=version, regulator=regulator,
                            effective_date=effective_date)
    if refiner is not None:
        parsed.obligations = list(refiner(parsed.obligations))
        actor_kind = "agent"  # a model-assisted reading is a proposal (inferred), never governed
    return ingest_parsed(connection, project_id=project_id, parsed=parsed, rulebook_id=rulebook_id,
                         source_name=filename, source_url=source_url, actor_kind=actor_kind,
                         actor_ref=actor_ref, replace=replace, synthetic=synthetic)


def dumps(value: Any) -> str:
    return json.dumps(value, indent=2, sort_keys=True, default=str)
