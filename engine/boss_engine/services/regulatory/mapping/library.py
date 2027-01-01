"""The control library: controls as ``control`` nodes of the knowledge graph.

``node_key = control:<control_id>``, ``name`` = title, ``body`` = description, the rest in attrs.
A control is written by a person and so is ``governed``; the store refuses an agent that tries to
overwrite one. Retiring a control sets ``control_status = retired`` and keeps the node (mappings
and attestations that cite it stay readable); ``delete_control`` closes the node's validity and is
refused while a confirmed mapping still points at it, unless ``force``.
"""
from __future__ import annotations

import csv
import io
import json
from collections.abc import Iterable, Mapping
from typing import Any, Optional

from sqlalchemy import text
from sqlalchemy.engine import Connection

from ...knowledge.ontology_packs import has_pack, set_project_pack
from ...knowledge.store import PostgresKnowledgeStore
from .model import (CONTROL_KIND, PACK_ID, MappingError, NotFound, control_key, normalize_control)

STORE = PostgresKnowledgeStore()
SOURCE = "regulatory_controls"
MAX_IMPORT = 2000
CSV_COLUMNS = ("control_id", "title", "description", "owner_role", "frequency", "type", "status",
               "data_class", "domain")


def ensure_pack(connection: Connection, project_id: str, actor_ref: str = "system") -> None:
    """The project holds the regulatory-controls ontology pack (idempotent), so its kinds write."""
    if not has_pack(connection, project_id=project_id, pack_id=PACK_ID):
        set_project_pack(connection, project_id=project_id, pack_id=PACK_ID, set_by=actor_ref)


def _present(row: Mapping[str, Any]) -> dict[str, Any]:
    attrs = row.get("attrs") or {}
    if isinstance(attrs, str):
        attrs = json.loads(attrs)
    return {
        "node_id": row["id"],
        "control_id": attrs.get("control_id") or str(row["node_key"]).removeprefix("control:"),
        "title": row["name"],
        "description": row["body"],
        "owner_role": attrs.get("owner_role"),
        "frequency": attrs.get("frequency"),
        "type": attrs.get("control_type"),
        "status": attrs.get("control_status"),
        "data_class": attrs.get("data_class"),
        "domain": attrs.get("domain"),
        "trust_tier": row.get("trust_tier"),
        "recorded_at": row["recorded_at"].isoformat() if row.get("recorded_at") else None,
    }


_SELECT = ("SELECT id, node_key, name, body, attrs, trust_tier, recorded_at FROM kg_nodes "
           "WHERE project_id = :p AND kind = 'control' AND valid_to IS NULL")


def list_controls(connection: Connection, *, project_id: str, status: Optional[str] = None,
                  domain: Optional[str] = None, owner_role: Optional[str] = None,
                  q: Optional[str] = None, limit: int = 500) -> list[dict[str, Any]]:
    """The library, by control id. Filters are exact, except ``q`` (words in the title or text)."""
    STORE.ensure_schema(connection)
    sql = _SELECT
    params: dict[str, Any] = {"p": project_id, "n": max(1, min(int(limit), 5000))}
    if status:
        sql += " AND attrs->>'control_status' = :status"
        params["status"] = status
    if domain:
        sql += " AND attrs->>'domain' = :domain"
        params["domain"] = domain
    if owner_role:
        sql += " AND attrs->>'owner_role' = :owner"
        params["owner"] = owner_role
    if q:
        sql += " AND search_tsv @@ websearch_to_tsquery('english', :q)"
        params["q"] = q
    sql += " ORDER BY node_key LIMIT :n"
    return [_present(r) for r in connection.execute(text(sql), params).mappings().all()]


def get_control(connection: Connection, *, project_id: str, control_id: str) -> dict[str, Any]:
    STORE.ensure_schema(connection)
    row = connection.execute(text(_SELECT + " AND node_key = :k"),
                             {"p": project_id, "k": control_key(control_id)}).mappings().first()
    if row is None:
        raise NotFound(f"control {control_id!r} not found")
    return _present(row)


def _write(connection: Connection, project_id: str, control: dict[str, Any], actor_ref: str) -> str:
    return STORE.upsert_node(
        connection, project_id=project_id, kind=CONTROL_KIND, node_key=control_key(control["control_id"]),
        name=control["title"], body=control["description"], trust_tier="governed", actor_kind="person",
        actor_ref=actor_ref, source=SOURCE,
        attrs={k: control[k] for k in ("control_id", "owner_role", "frequency", "control_type",
                                        "control_status", "data_class", "domain")})


def create_control(connection: Connection, *, project_id: str, control: Mapping[str, Any],
                   actor_ref: str) -> dict[str, Any]:
    """Add a control. A control id already in the library is refused (use update_control)."""
    normal = normalize_control(control)
    ensure_pack(connection, project_id, actor_ref)
    try:
        get_control(connection, project_id=project_id, control_id=normal["control_id"])
    except NotFound:
        pass
    else:
        raise MappingError(f"control {normal['control_id']!r} already exists")
    node_id = _write(connection, project_id, normal, actor_ref)
    STORE.audit(connection, project_id=project_id, action="regulatory.control.create", entity_id=node_id,
                actor_kind="person", actor_ref=actor_ref, detail={"control_id": normal["control_id"]})
    return get_control(connection, project_id=project_id, control_id=normal["control_id"])


def update_control(connection: Connection, *, project_id: str, control_id: str,
                   changes: Mapping[str, Any], actor_ref: str) -> dict[str, Any]:
    """Change fields of a control; what is not named stays. Audited with the changed fields."""
    current = get_control(connection, project_id=project_id, control_id=control_id)
    merged = {"control_id": control_id, "title": current["title"], "description": current["description"],
              "owner_role": current["owner_role"], "frequency": current["frequency"],
              "control_type": current["type"], "control_status": current["status"],
              "data_class": current["data_class"], "domain": current["domain"]}
    before = dict(merged)
    aliases = {"type": "control_type", "status": "control_status", "owner": "owner_role"}
    for key, value in changes.items():
        key = aliases.get(key, key)
        if key == "control_id":
            if str(value) != control_id:
                raise MappingError("a control's id cannot change; create a new control instead")
            continue
        if key in merged and value is not None:
            merged[key] = value
    normal = normalize_control(merged)
    node_id = _write(connection, project_id, normal, actor_ref)
    changed = sorted(k for k in normal if k in before and str(before[k]) != str(normal[k]))
    STORE.audit(connection, project_id=project_id, action="regulatory.control.update", entity_id=node_id,
                actor_kind="person", actor_ref=actor_ref,
                detail={"control_id": control_id, "changed": changed})
    return get_control(connection, project_id=project_id, control_id=control_id)


def delete_control(connection: Connection, *, project_id: str, control_id: str, actor_ref: str,
                   force: bool = False) -> dict[str, Any]:
    """Remove a control from the library (its validity is closed, the history kept). Refused while
    a confirmed mapping cites it, unless ``force``: retire it instead."""
    current = get_control(connection, project_id=project_id, control_id=control_id)
    cited = connection.execute(text(
        "SELECT count(*) FROM kg_edges e WHERE e.project_id = :p AND e.valid_to IS NULL "
        "AND e.attrs->>'status' = 'confirmed' AND e.kind IN ('mapped_to', 'implemented_by') "
        "AND (e.dst_id = :n OR e.src_id = :n)"), {"p": project_id, "n": current["node_id"]}).scalar()
    if cited and not force:
        raise MappingError(f"control {control_id!r} has {cited} confirmed mapping(s); "
                           "retire it (status=retired) or delete with force")
    STORE.close_validity(connection, project_id=project_id, actor_kind="person", node_id=current["node_id"])
    connection.execute(text(
        "UPDATE kg_edges SET valid_to = clock_timestamp() WHERE project_id = :p AND valid_to IS NULL "
        "AND kind IN ('mapped_to', 'implemented_by') AND (src_id = :n OR dst_id = :n)"),
        {"p": project_id, "n": current["node_id"]})
    STORE.audit(connection, project_id=project_id, action="regulatory.control.delete",
                entity_id=current["node_id"], actor_kind="person", actor_ref=actor_ref,
                detail={"control_id": control_id, "forced": bool(force), "confirmed_mappings": int(cited or 0)})
    return {"control_id": control_id, "deleted": True, "mappings_closed": int(cited or 0)}


# --- import ------------------------------------------------------------------------------------

def parse_controls(content: str, fmt: str) -> list[dict[str, Any]]:
    """Controls from CSV (a header row naming the columns) or JSON (a list, or {"controls": [...]})."""
    fmt = (fmt or "").strip().lower()
    if fmt == "json":
        try:
            data = json.loads(content)
        except ValueError as error:
            raise MappingError(f"not valid JSON: {error}") from error
        rows = data.get("controls") if isinstance(data, dict) else data
        if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
            raise MappingError("JSON must be a list of controls, or an object with a 'controls' list")
        return rows
    if fmt == "csv":
        reader = csv.DictReader(io.StringIO(content))
        if not reader.fieldnames:
            raise MappingError("the CSV has no header row")
        names = {str(n).strip().lower() for n in reader.fieldnames}
        missing = {"control_id", "title"} - names
        if missing:
            raise MappingError(f"the CSV header lacks: {', '.join(sorted(missing))}")
        return [{(k or "").strip().lower(): (v or "").strip() for k, v in row.items()} for row in reader]
    raise MappingError("format must be csv or json")


def import_controls(connection: Connection, *, project_id: str, content: str, fmt: str, actor_ref: str,
                    dry_run: bool = False) -> dict[str, Any]:
    """Create or update controls from a CSV or JSON document. ALL OR NOTHING: one bad row refuses the
    whole file, with every row's problem listed, so a half-imported library never exists."""
    rows = parse_controls(content, fmt)
    if len(rows) > MAX_IMPORT:
        raise MappingError(f"at most {MAX_IMPORT} controls per import")
    normal: list[dict[str, Any]] = []
    problems: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, raw in enumerate(rows, start=1):
        try:
            item = normalize_control(raw)
            if item["control_id"] in seen:
                raise MappingError(f"control_id {item['control_id']!r} appears twice in the file")
            seen.add(item["control_id"])
            normal.append(item)
        except MappingError as error:
            problems.append({"row": index, "error": str(error)})
    if problems:
        raise MappingError("import refused, nothing written: " + "; ".join(
            f"row {p['row']}: {p['error']}" for p in problems[:10]) + (" ..." if len(problems) > 10 else ""))
    existing = {c["control_id"] for c in list_controls(connection, project_id=project_id, limit=5000)}
    created = [c["control_id"] for c in normal if c["control_id"] not in existing]
    updated = [c["control_id"] for c in normal if c["control_id"] in existing]
    if not dry_run and normal:
        ensure_pack(connection, project_id, actor_ref)
        for item in normal:
            _write(connection, project_id, item, actor_ref)
        STORE.audit(connection, project_id=project_id, action="regulatory.control.import",
                    entity_id=f"import:{len(normal)}", actor_kind="person", actor_ref=actor_ref,
                    detail={"format": fmt, "created": len(created), "updated": len(updated)})
    return {"dry_run": bool(dry_run), "created": created, "updated": updated, "count": len(normal)}


def export_controls(controls: Iterable[Mapping[str, Any]], fmt: str = "json") -> str:
    """The library as CSV or JSON, in the shape ``import_controls`` reads back."""
    rows = [dict(c) for c in controls]
    if fmt == "json":
        return json.dumps({"controls": [{k: r.get(k) for k in CSV_COLUMNS} for r in rows]}, indent=2)
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=list(CSV_COLUMNS), extrasaction="ignore", lineterminator="\n")
    writer.writeheader()
    for r in rows:
        writer.writerow({k: r.get(k) for k in CSV_COLUMNS})
    return out.getvalue()
