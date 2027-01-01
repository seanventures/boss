"""Mappings in the knowledge graph, and the mapper that proposes them.

* ``propose`` runs the deterministic scorer (scoring.py) over the obligations you pass and the
  library, and over the library and the project's code graph, and WRITES the proposals as edges
  with ``status=proposed`` (trust tier ``inferred``). It never overwrites an edge that already
  exists: a confirmed mapping stays confirmed, a rejected one stays rejected (so the mapper does
  not propose it again), a proposed one keeps its first score.
* ``confirm`` and ``reject`` are a person's decisions. A confirmed edge is ``governed`` and carries
  who confirmed it, when, in what role and why; every decision writes a ``kg_audit`` row. A
  rejected or confirmed mapping can be reconsidered, and each change is audited with its old state.
* ``add_mapping`` is a person mapping by hand (already confirmed).

No model is called and nothing leaves the process.
"""
from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import text
from sqlalchemy.engine import Connection

from ...knowledge.store import PostgresKnowledgeStore
from . import scoring
from .library import ensure_pack, list_controls
from .model import (CODE_KINDS, EDGE_CONTROL_CODE, EDGE_OBLIGATION_CONTROL, MAX_NOTE, MAX_RATIONALE,
                    OBLIGATION_KIND, MappingError, NotFound, control_key, normalize_obligation, obligation_key)

STORE = PostgresKnowledgeStore()
MAPPER = "boss-mapper"
MAX_OBLIGATIONS = 2000
MAX_CODE_NODES = 20000
_CODE_EDGE_KINDS = ("calls", "imports", "defines", "references", "exposes", "extends", "implements",
                    "dispatches_to", "overrides")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --- nodes -------------------------------------------------------------------------------------

def _node(connection: Connection, project_id: str, kind: str, key: str) -> Optional[dict[str, Any]]:
    row = connection.execute(text(
        "SELECT id, kind, node_key, name, body, attrs, path, repo FROM kg_nodes "
        "WHERE project_id = :p AND kind = :k AND node_key = :key AND valid_to IS NULL"),
        {"p": project_id, "k": kind, "key": key}).mappings().first()
    return dict(row) if row else None


def ensure_obligation_node(connection: Connection, project_id: str, obligation: Mapping[str, Any]) -> str:
    """The obligation's node id. An obligation the register already wrote is used as it is; one it
    has not is written as an ``observed`` node from the plain record, so a mapping can point at it."""
    ob = normalize_obligation(obligation)
    existing = _node(connection, project_id, OBLIGATION_KIND, obligation_key(ob["id"]))
    if existing:
        return existing["id"]
    ensure_pack(connection, project_id)
    return STORE.upsert_node(
        connection, project_id=project_id, kind=OBLIGATION_KIND, node_key=obligation_key(ob["id"]),
        name=(f"{ob['section']} " if ob["section"] else "") + ob["id"], body=ob["text"],
        trust_tier="observed", actor_kind="system", source="regulatory_mapping",
        attrs={"obligation_id": ob["id"], "section": ob["section"], "version": ob["version"],
               "scope": ob["scope"]})


def _control_node(connection: Connection, project_id: str, control_id: str) -> dict[str, Any]:
    node = _node(connection, project_id, "control", control_key(control_id))
    if node is None:
        raise NotFound(f"control {control_id!r} not found")
    return node


def _code_node(connection: Connection, project_id: str, ref: str) -> dict[str, Any]:
    """A code node by its key (``symbol:...``, ``file:...``, ``endpoint:...``) or its node id."""
    row = connection.execute(text(
        "SELECT id, kind, node_key, name, path, repo FROM kg_nodes WHERE project_id = :p "
        "AND valid_to IS NULL AND kind = ANY(:kinds) AND (node_key = :r OR id = :r) ORDER BY node_key LIMIT 1"),
        {"p": project_id, "kinds": list(CODE_KINDS), "r": ref}).mappings().first()
    if row is None:
        raise NotFound(f"code node {ref!r} not found in the code graph (a symbol, endpoint or file key)")
    return dict(row)


# --- edges -------------------------------------------------------------------------------------

def _edge(connection: Connection, project_id: str, src: str, dst: str, kind: str) -> Optional[dict[str, Any]]:
    row = connection.execute(text(
        "SELECT id, attrs, trust_tier, valid_to FROM kg_edges WHERE project_id = :p AND src_id = :s "
        "AND dst_id = :d AND kind = :k"), {"p": project_id, "s": src, "d": dst, "k": kind}).mappings().first()
    return dict(row) if row else None


def _attrs(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        return json.loads(value)
    return dict(value or {})


def _write_edge(connection: Connection, project_id: str, src: str, dst: str, kind: str, *,
                status: str, actor_kind: str, actor_ref: str, confidence: float, rationale: str,
                evidence: Optional[dict] = None, confirmed_role: Optional[str] = None) -> str:
    attrs: dict[str, Any] = {"status": status, "confidence": round(float(confidence), 4),
                             "rationale": rationale[:MAX_RATIONALE], "proposed_by": actor_ref,
                             "proposed_at": _now(), "scorer": scoring.SCORER_VERSION,
                             "evidence": evidence or {}}
    if status == "confirmed":
        attrs.update(confirmed_by=actor_ref, confirmed_at=_now(), confirmed_role=confirmed_role)
    edge_id = STORE.upsert_edge(connection, project_id=project_id, src_id=src, dst_id=dst, kind=kind,
                                actor_kind=actor_kind, actor_ref=actor_ref, attrs=attrs)
    return edge_id


def _present_edge(row: Mapping[str, Any]) -> dict[str, Any]:
    a = _attrs(row.get("attrs"))
    return {"mapping_id": row["id"], "status": a.get("status"), "confidence": a.get("confidence"),
            "rationale": a.get("rationale"), "proposed_by": a.get("proposed_by"),
            "confirmed_by": a.get("confirmed_by"), "confirmed_at": a.get("confirmed_at"),
            "confirmed_role": a.get("confirmed_role"), "rejected_by": a.get("rejected_by"),
            "rejected_at": a.get("rejected_at"), "note": a.get("note"),
            "evidence": a.get("evidence") or {}}


# --- reading what the proposer needs -------------------------------------------------------------

def load_code_graph(connection: Connection, project_id: str, *, repo: Optional[str] = None,
                    limit: int = MAX_CODE_NODES) -> tuple[list[dict[str, Any]], list[tuple[str, str]]]:
    """The project's symbols, endpoints and files, and the edges among them, from the code graph
    (code_index.py writes it). ``repo`` narrows to one repository."""
    params: dict[str, Any] = {"p": project_id, "kinds": list(CODE_KINDS), "n": int(limit)}
    repo_sql = ""
    if repo is not None:
        repo_sql = " AND COALESCE(repo, '') = :repo"
        params["repo"] = repo
    nodes = [dict(r) for r in connection.execute(text(
        "SELECT id, kind, node_key AS key, name, path, repo FROM kg_nodes WHERE project_id = :p "
        "AND valid_to IS NULL AND kind = ANY(:kinds)" + repo_sql + " ORDER BY node_key LIMIT :n"),
        params).mappings().all()]
    if not nodes:
        return [], []
    by_id = {n["id"]: n["key"] for n in nodes}
    edges = [(by_id[r[0]], by_id[r[1]]) for r in connection.execute(text(
        "SELECT src_id, dst_id FROM kg_edges WHERE project_id = :p AND valid_to IS NULL "
        "AND kind = ANY(:kinds) AND src_id = ANY(:ids)"),
        {"p": project_id, "kinds": list(_CODE_EDGE_KINDS), "ids": list(by_id)}).all() if r[1] in by_id]
    return nodes, edges


def _confirmed_pairs(connection: Connection, project_id: str) -> list[tuple[str, str, str]]:
    """(obligation id, control id, obligation text) of every confirmed obligation -> control mapping."""
    rows = connection.execute(text(
        "SELECT o.attrs->>'obligation_id', c.attrs->>'control_id' FROM kg_edges e "
        "JOIN kg_nodes o ON o.id = e.src_id JOIN kg_nodes c ON c.id = e.dst_id "
        "WHERE e.project_id = :p AND e.kind = 'mapped_to' AND e.valid_to IS NULL "
        "AND e.attrs->>'status' = 'confirmed'"), {"p": project_id}).all()
    return [(r[0], r[1], "") for r in rows if r[0] and r[1]]


def _confirmed_code_text(connection: Connection, project_id: str) -> dict[str, str]:
    rows = connection.execute(text(
        "SELECT c.attrs->>'control_id', n.name, n.path FROM kg_edges e "
        "JOIN kg_nodes c ON c.id = e.src_id JOIN kg_nodes n ON n.id = e.dst_id "
        "WHERE e.project_id = :p AND e.kind = 'implemented_by' AND e.valid_to IS NULL "
        "AND e.attrs->>'status' = 'confirmed'"), {"p": project_id}).all()
    out: dict[str, list[str]] = defaultdict(list)
    for cid, name, path in rows:
        out[cid].append(f"{str(name).split(':')[-1].replace('_', ' ')} {str(path or '').replace('/', ' ').replace('_', ' ')}")
    return {k: " ".join(v) for k, v in out.items()}


def _obligation_records(connection: Connection, project_id: str, ids: Iterable[str]) -> dict[str, dict[str, Any]]:
    keys = [obligation_key(i) for i in ids]
    if not keys:
        return {}
    rows = connection.execute(text(
        "SELECT attrs, body FROM kg_nodes WHERE project_id = :p AND kind = 'obligation' "
        "AND valid_to IS NULL AND node_key = ANY(:k)"), {"p": project_id, "k": keys}).mappings().all()
    out = {}
    for r in rows:
        a = _attrs(r["attrs"])
        if a.get("obligation_id"):
            out[a["obligation_id"]] = {"id": a["obligation_id"], "text": r["body"], "section": a.get("section"),
                                       "scope": a.get("scope")}
    return out


# --- propose -----------------------------------------------------------------------------------

def propose(connection: Connection, *, project_id: str, obligations: Sequence[Mapping[str, Any]] = (),
            code: bool = False, repo: Optional[str] = None, top_k: int = 3, code_top_k: int = 5,
            min_score: float = 0.15, code_min_score: float = 0.2, dry_run: bool = False,
            actor_ref: str = MAPPER, requested_by: Optional[str] = None) -> dict[str, Any]:
    """Score and (unless ``dry_run``) record mapping proposals. Returns every candidate, and what was
    written, so a reviewer sees what the mapper considered."""
    if len(obligations) > MAX_OBLIGATIONS:
        raise MappingError(f"at most {MAX_OBLIGATIONS} obligations per call")
    normal = [normalize_obligation(o) for o in obligations]
    controls = [_control_dict(c) for c in list_controls(connection, project_id=project_id, limit=5000)]
    result: dict[str, Any] = {"dry_run": bool(dry_run), "scorer": scoring.SCORER_VERSION, "controls": len(controls),
                              "obligation_proposals": [], "code_proposals": [],
                              "written": {"obligation_control": 0, "control_code": 0},
                              "skipped_existing": 0}
    if normal:
        pairs = _confirmed_pairs(connection, project_id)
        records = _obligation_records(connection, project_id, {o for o, _, _ in pairs})
        proposals = scoring.propose_controls(
            normal, controls, confirmed=[(o, c) for o, c, _ in pairs], obligation_texts=records,
            control_code_text=_confirmed_code_text(connection, project_id), top_k=top_k, min_score=min_score)
        by_id = {o["id"]: o for o in normal}
        for p in proposals:
            entry = p.as_dict()
            entry.update(obligation_id=p.src, control_id=p.dst,
                         state="would_write" if dry_run else "")
            result["obligation_proposals"].append(entry)
            if dry_run:
                continue
            src = ensure_obligation_node(connection, project_id, by_id[p.src])
            dst = _control_node(connection, project_id, p.dst)["id"]
            if _edge(connection, project_id, src, dst, EDGE_OBLIGATION_CONTROL):
                entry["state"] = "exists"
                result["skipped_existing"] += 1
                continue
            entry["mapping_id"] = _write_edge(connection, project_id, src, dst, EDGE_OBLIGATION_CONTROL,
                                              status="proposed", actor_kind="agent", actor_ref=actor_ref,
                                              confidence=p.score, rationale=p.rationale, evidence=p.evidence)
            entry["state"] = "proposed"
            result["written"]["obligation_control"] += 1
    if code:
        nodes, edges = load_code_graph(connection, project_id, repo=repo)
        result["code_nodes"] = len(nodes)
        ids = {n["key"]: n["id"] for n in nodes}
        for p in scoring.propose_code(controls, nodes, edges, top_k=code_top_k, min_score=code_min_score):
            entry = p.as_dict()
            entry.update(control_id=p.src, code_key=p.dst, state="would_write" if dry_run else "")
            result["code_proposals"].append(entry)
            if dry_run:
                continue
            src = _control_node(connection, project_id, p.src)["id"]
            if _edge(connection, project_id, src, ids[p.dst], EDGE_CONTROL_CODE):
                entry["state"] = "exists"
                result["skipped_existing"] += 1
                continue
            entry["mapping_id"] = _write_edge(connection, project_id, src, ids[p.dst], EDGE_CONTROL_CODE,
                                              status="proposed", actor_kind="agent", actor_ref=actor_ref,
                                              confidence=p.score, rationale=p.rationale, evidence=p.evidence)
            entry["state"] = "proposed"
            result["written"]["control_code"] += 1
    if not dry_run and (result["written"]["obligation_control"] or result["written"]["control_code"]):
        STORE.audit(connection, project_id=project_id, action="regulatory.mapping.propose",
                    entity_id=f"propose:{_now()}", actor_kind="agent", actor_ref=actor_ref,
                    detail={"written": result["written"], "scorer": scoring.SCORER_VERSION,
                            "requested_by": requested_by})
    return result


def _control_dict(c: Mapping[str, Any]) -> dict[str, Any]:
    return {"control_id": c["control_id"], "title": c["title"], "description": c["description"],
            "owner_role": c["owner_role"], "domain": c["domain"], "control_status": c["status"]}


# --- decide ------------------------------------------------------------------------------------

def _decision_edge(connection: Connection, project_id: str, mapping_id: str) -> dict[str, Any]:
    row = connection.execute(text(
        "SELECT id, src_id, dst_id, kind, attrs FROM kg_edges WHERE project_id = :p AND id = :id "
        "AND kind IN ('mapped_to', 'implemented_by') AND valid_to IS NULL"),
        {"p": project_id, "id": mapping_id}).mappings().first()
    if row is None:
        raise NotFound(f"mapping {mapping_id!r} not found")
    return dict(row)


def _decide(connection: Connection, *, project_id: str, mapping_id: str, status: str, actor_ref: str,
            actor_role: Optional[str], note: Optional[str], rationale: Optional[str] = None) -> dict[str, Any]:
    who = str(actor_ref or "").strip()
    if not who or who == MAPPER:
        raise MappingError("a mapping is decided by a named person, not by the mapper")
    note = (note or "").strip()
    if len(note) > MAX_NOTE:
        raise MappingError(f"note is longer than {MAX_NOTE} characters")
    edge = _decision_edge(connection, project_id, mapping_id)
    before = _attrs(edge["attrs"])
    if before.get("status") == status:
        raise MappingError(f"mapping is already {status}")
    patch: dict[str, Any] = {"status": status, "note": note or None}
    if status == "confirmed":
        patch.update(confirmed_by=who, confirmed_at=_now(), confirmed_role=(actor_role or "").strip() or None,
                     rejected_by=None, rejected_at=None)
    else:
        patch.update(rejected_by=who, rejected_at=_now(), confirmed_by=None, confirmed_at=None,
                     confirmed_role=None)
    if rationale:
        patch["rationale"] = rationale.strip()[:MAX_RATIONALE]
    history = list(before.get("history") or [])[-19:]
    history.append({"from": before.get("status"), "to": status, "by": who, "at": _now(), "note": note or None})
    patch["history"] = history
    # A confirmed edge is a person's fact (governed); a rejected one goes back to inferred, kept so the
    # mapper does not propose it again. The store has no edge-trust setter, so this is the one UPDATE.
    tier = "governed" if status == "confirmed" else "inferred"
    connection.execute(text(
        "UPDATE kg_edges SET attrs = attrs || CAST(:patch AS JSONB), trust_tier = :tier, layer = :layer, "
        "created_by = CASE WHEN :tier = 'governed' THEN :who ELSE created_by END, recorded_at = now() "
        "WHERE id = :id AND project_id = :p"),
        {"patch": json.dumps(patch), "tier": tier, "layer": "deterministic" if tier == "governed" else "inferred",
         "who": who, "id": mapping_id, "p": project_id})
    STORE.audit(connection, project_id=project_id, action=f"regulatory.mapping.{'confirm' if status == 'confirmed' else 'reject'}",
                entity_id=mapping_id, actor_kind="person", actor_ref=who,
                detail={"kind": edge["kind"], "from": before.get("status"), "to": status, "note": note or None,
                        "role": (actor_role or None), "src": edge["src_id"], "dst": edge["dst_id"],
                        "confidence": before.get("confidence")})
    return get_mapping(connection, project_id=project_id, mapping_id=mapping_id)


def confirm(connection: Connection, *, project_id: str, mapping_id: str, actor_ref: str,
            actor_role: Optional[str] = None, note: Optional[str] = None,
            rationale: Optional[str] = None) -> dict[str, Any]:
    return _decide(connection, project_id=project_id, mapping_id=mapping_id, status="confirmed",
                   actor_ref=actor_ref, actor_role=actor_role, note=note, rationale=rationale)


def reject(connection: Connection, *, project_id: str, mapping_id: str, actor_ref: str,
           actor_role: Optional[str] = None, note: Optional[str] = None) -> dict[str, Any]:
    return _decide(connection, project_id=project_id, mapping_id=mapping_id, status="rejected",
                   actor_ref=actor_ref, actor_role=actor_role, note=note)


def add_mapping(connection: Connection, *, project_id: str, control_id: str, actor_ref: str,
                obligation: Optional[Mapping[str, Any]] = None, code_key: Optional[str] = None,
                rationale: str = "", actor_role: Optional[str] = None) -> dict[str, Any]:
    """A person maps by hand: an obligation to a control, or a control to a code node. Recorded as
    confirmed (and audited) at once; confidence 1.0. Exactly one of obligation or code_key."""
    if (obligation is None) == (code_key is None):
        raise MappingError("give either an obligation or a code_key")
    who = str(actor_ref or "").strip()
    if not who or who == MAPPER:
        raise MappingError("a mapping is made by a named person")
    control = _control_node(connection, project_id, control_id)
    if obligation is not None:
        src, dst, kind = ensure_obligation_node(connection, project_id, obligation), control["id"], EDGE_OBLIGATION_CONTROL
    else:
        src, dst, kind = control["id"], _code_node(connection, project_id, str(code_key))["id"], EDGE_CONTROL_CODE
    existing = _edge(connection, project_id, src, dst, kind)
    if existing and _attrs(existing["attrs"]).get("status") == "confirmed" and existing["valid_to"] is None:
        raise MappingError("that mapping is already confirmed")
    why = (rationale or "").strip() or "mapped by hand"
    if existing:
        connection.execute(text("UPDATE kg_edges SET valid_to = NULL WHERE id = :id"), {"id": existing["id"]})
        return _decide(connection, project_id=project_id, mapping_id=existing["id"], status="confirmed",
                       actor_ref=who, actor_role=actor_role, note="mapped by hand", rationale=why)
    mapping_id = _write_edge(connection, project_id, src, dst, kind, status="confirmed", actor_kind="person",
                             actor_ref=who, confidence=1.0, rationale=why, confirmed_role=actor_role)
    STORE.audit(connection, project_id=project_id, action="regulatory.mapping.create", entity_id=mapping_id,
                actor_kind="person", actor_ref=who, detail={"kind": kind, "src": src, "dst": dst, "role": actor_role})
    return get_mapping(connection, project_id=project_id, mapping_id=mapping_id)


# --- read --------------------------------------------------------------------------------------

_LIST_SQL = """
SELECT e.id, e.kind, e.attrs, e.src_id, e.dst_id,
       s.kind AS src_kind, s.node_key AS src_key, s.name AS src_name, s.attrs AS src_attrs,
       d.kind AS dst_kind, d.node_key AS dst_key, d.name AS dst_name, d.path AS dst_path, d.attrs AS dst_attrs
FROM kg_edges e JOIN kg_nodes s ON s.id = e.src_id JOIN kg_nodes d ON d.id = e.dst_id
WHERE e.project_id = :p AND e.valid_to IS NULL AND e.kind IN ('mapped_to', 'implemented_by')
"""


def _row(r: Mapping[str, Any]) -> dict[str, Any]:
    out = _present_edge(r)
    sa, da = _attrs(r["src_attrs"]), _attrs(r["dst_attrs"])
    out["type"] = "obligation_control" if r["kind"] == EDGE_OBLIGATION_CONTROL else "control_code"
    if out["type"] == "obligation_control":
        out.update(obligation_id=sa.get("obligation_id"), control_id=da.get("control_id"),
                   control_title=r["dst_name"])
    else:
        out.update(control_id=sa.get("control_id"), control_title=r["src_name"], code_key=r["dst_key"],
                   code_kind=r["dst_kind"], code_name=r["dst_name"], code_path=r["dst_path"])
    return out


def list_mappings(connection: Connection, *, project_id: str, status: Optional[str] = None,
                  mapping_type: Optional[str] = None, control_id: Optional[str] = None,
                  obligation_id: Optional[str] = None, min_confidence: Optional[float] = None,
                  limit: int = 500) -> list[dict[str, Any]]:
    sql = _LIST_SQL
    params: dict[str, Any] = {"p": project_id, "n": max(1, min(int(limit), 5000))}
    if status:
        sql += " AND e.attrs->>'status' = :status"
        params["status"] = status
    if mapping_type:
        sql += " AND e.kind = :kind"
        params["kind"] = {"obligation_control": EDGE_OBLIGATION_CONTROL,
                          "control_code": EDGE_CONTROL_CODE}.get(mapping_type, "")
    if control_id:
        sql += (" AND ((e.kind = 'mapped_to' AND d.node_key = :ck) OR (e.kind = 'implemented_by' AND s.node_key = :ck))")
        params["ck"] = control_key(control_id)
    if obligation_id:
        sql += " AND e.kind = 'mapped_to' AND s.node_key = :ok"
        params["ok"] = obligation_key(obligation_id)
    if min_confidence is not None:
        sql += " AND COALESCE((e.attrs->>'confidence')::float, 0) >= :mc"
        params["mc"] = float(min_confidence)
    sql += " ORDER BY COALESCE((e.attrs->>'confidence')::float, 0) DESC, e.id LIMIT :n"
    return [_row(r) for r in connection.execute(text(sql), params).mappings().all()]


def get_mapping(connection: Connection, *, project_id: str, mapping_id: str) -> dict[str, Any]:
    row = connection.execute(text(_LIST_SQL + " AND e.id = :id"), {"p": project_id, "id": mapping_id}).mappings().first()
    if row is None:
        raise NotFound(f"mapping {mapping_id!r} not found")
    return _row(row)


def unmapped_obligations(connection: Connection, *, project_id: str,
                         obligations: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The given obligations that no CONFIRMED control covers: the input of a gap analysis."""
    covered = {o for o, _, _ in _confirmed_pairs(connection, project_id)}
    return [normalize_obligation(o) for o in obligations if normalize_obligation(o)["id"] not in covered]
