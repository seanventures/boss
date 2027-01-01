"""Traceability in both directions over the mappings.

* obligation -> controls -> code (symbols, endpoints, files)
* code (a symbol, endpoint or file key) -> controls -> obligations
* control -> obligations and code

By default only CONFIRMED mappings count, so a trace is what a person signed off. ``include_proposed``
adds the mapper's unreviewed proposals, each marked with its status; rejected mappings never appear.
"""
from __future__ import annotations

from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Connection

from .mappings import _attrs, _present_edge
from .model import CODE_KINDS, NotFound, control_key, obligation_key


def _statuses(include_proposed: bool) -> list[str]:
    return ["confirmed", "proposed"] if include_proposed else ["confirmed"]


def _controls_of_obligation(connection: Connection, project_id: str, node_id: str, statuses) -> list[dict]:
    rows = connection.execute(text(
        "SELECT e.id, e.attrs, c.id AS cid, c.node_key, c.name, c.attrs AS cattrs FROM kg_edges e "
        "JOIN kg_nodes c ON c.id = e.dst_id WHERE e.project_id = :p AND e.kind = 'mapped_to' "
        "AND e.valid_to IS NULL AND c.valid_to IS NULL AND e.src_id = :n AND e.attrs->>'status' = ANY(:s) "
        "ORDER BY COALESCE((e.attrs->>'confidence')::float, 0) DESC, c.node_key"),
        {"p": project_id, "n": node_id, "s": statuses}).mappings().all()
    return [_control_row(r) for r in rows]


def _control_row(r) -> dict[str, Any]:
    ca = _attrs(r["cattrs"])
    return {"node_id": r["cid"], "control_id": ca.get("control_id"), "title": r["name"],
            "owner_role": ca.get("owner_role"), "status": ca.get("control_status"),
            "mapping": _present_edge(r)}


def _code_of_control(connection: Connection, project_id: str, node_id: str, statuses) -> list[dict]:
    rows = connection.execute(text(
        "SELECT e.id, e.attrs, n.kind, n.node_key, n.name, n.path, n.repo FROM kg_edges e "
        "JOIN kg_nodes n ON n.id = e.dst_id WHERE e.project_id = :p AND e.kind = 'implemented_by' "
        "AND e.valid_to IS NULL AND n.valid_to IS NULL AND e.src_id = :n AND e.attrs->>'status' = ANY(:s) "
        "ORDER BY COALESCE((e.attrs->>'confidence')::float, 0) DESC, n.node_key"),
        {"p": project_id, "n": node_id, "s": statuses}).mappings().all()
    return [{"key": r["node_key"], "kind": r["kind"], "name": r["name"], "path": r["path"], "repo": r["repo"],
             "mapping": _present_edge(r)} for r in rows]


def _obligations_of_control(connection: Connection, project_id: str, node_id: str, statuses) -> list[dict]:
    rows = connection.execute(text(
        "SELECT e.id, e.attrs, o.node_key, o.name, o.body, o.attrs AS oattrs FROM kg_edges e "
        "JOIN kg_nodes o ON o.id = e.src_id WHERE e.project_id = :p AND e.kind = 'mapped_to' "
        "AND e.valid_to IS NULL AND o.valid_to IS NULL AND e.dst_id = :n AND e.attrs->>'status' = ANY(:s) "
        "ORDER BY o.node_key"), {"p": project_id, "n": node_id, "s": statuses}).mappings().all()
    out = []
    for r in rows:
        oa = _attrs(r["oattrs"])
        out.append({"obligation_id": oa.get("obligation_id") or r["node_key"].removeprefix("obligation:"),
                    "section": oa.get("section"), "version": oa.get("version"), "text": r["body"],
                    "mapping": _present_edge(r)})
    return out


def _find(connection: Connection, project_id: str, kind: str, key: str) -> dict[str, Any]:
    row = connection.execute(text(
        "SELECT id, kind, node_key, name, body, attrs FROM kg_nodes WHERE project_id = :p AND kind = :k "
        "AND node_key = :key AND valid_to IS NULL"), {"p": project_id, "k": kind, "key": key}).mappings().first()
    if row is None:
        raise NotFound(f"{kind} {key.split(':', 1)[-1]!r} not found")
    return dict(row)


def obligation_trace(connection: Connection, *, project_id: str, obligation_id: str,
                     include_proposed: bool = False) -> dict[str, Any]:
    """An obligation, the controls it is mapped to, and the code implementing each control."""
    node = _find(connection, project_id, "obligation", obligation_key(obligation_id))
    statuses = _statuses(include_proposed)
    controls = _controls_of_obligation(connection, project_id, node["id"], statuses)
    for control in controls:
        control["code"] = _code_of_control(connection, project_id, control["node_id"], statuses)
    a = _attrs(node["attrs"])
    return {"obligation": {"id": obligation_id, "section": a.get("section"), "version": a.get("version"),
                           "text": node["body"]},
            "controls": controls, "covered": any(c["mapping"]["status"] == "confirmed" for c in controls),
            "includes_proposed": include_proposed}


def control_trace(connection: Connection, *, project_id: str, control_id: str,
                  include_proposed: bool = False) -> dict[str, Any]:
    node = _find(connection, project_id, "control", control_key(control_id))
    statuses = _statuses(include_proposed)
    a = _attrs(node["attrs"])
    return {"control": {"control_id": control_id, "title": node["name"], "owner_role": a.get("owner_role"),
                        "status": a.get("control_status")},
            "obligations": _obligations_of_control(connection, project_id, node["id"], statuses),
            "code": _code_of_control(connection, project_id, node["id"], statuses),
            "includes_proposed": include_proposed}


def code_trace(connection: Connection, *, project_id: str, code_key: str,
               include_proposed: bool = False) -> dict[str, Any]:
    """A code node (symbol, endpoint or file key, or node id), the controls implemented by it, and the
    obligations each control answers. A FILE also answers for the symbols it defines, so asking about
    a file finds the controls mapped to any function in it."""
    row = connection.execute(text(
        "SELECT id, kind, node_key, name, path, repo FROM kg_nodes WHERE project_id = :p AND valid_to IS NULL "
        "AND kind = ANY(:kinds) AND (node_key = :k OR id = :k) ORDER BY node_key LIMIT 1"),
        {"p": project_id, "kinds": list(CODE_KINDS), "k": code_key}).mappings().first()
    if row is None:
        raise NotFound(f"code node {code_key!r} not found")
    node = dict(row)
    ids = [node["id"]]
    if node["kind"] == "file":
        ids += [r[0] for r in connection.execute(text(
            "SELECT id FROM kg_nodes WHERE project_id = :p AND valid_to IS NULL AND kind IN ('symbol', 'endpoint') "
            "AND path = :path AND COALESCE(repo, '') = :repo"),
            {"p": project_id, "path": node["path"], "repo": node["repo"] or ""}).all()]
    statuses = _statuses(include_proposed)
    rows = connection.execute(text(
        "SELECT e.id, e.attrs, c.id AS cid, c.node_key, c.name, c.attrs AS cattrs, n.node_key AS via "
        "FROM kg_edges e JOIN kg_nodes c ON c.id = e.src_id JOIN kg_nodes n ON n.id = e.dst_id "
        "WHERE e.project_id = :p AND e.kind = 'implemented_by' AND e.valid_to IS NULL AND c.valid_to IS NULL "
        "AND e.dst_id = ANY(:ids) AND e.attrs->>'status' = ANY(:s) ORDER BY c.node_key, n.node_key"),
        {"p": project_id, "ids": ids, "s": statuses}).mappings().all()
    controls: dict[str, dict[str, Any]] = {}
    for r in rows:
        entry = controls.get(r["cid"])
        if entry is None:
            entry = _control_row(r)
            entry["via"] = []
            entry["obligations"] = _obligations_of_control(connection, project_id, r["cid"], statuses)
            controls[r["cid"]] = entry
        entry["via"].append({"key": r["via"], "mapping": _present_edge(r)})
        if r["via"] == node["node_key"]:
            entry["mapping"] = _present_edge(r)
    return {"code": {"key": node["node_key"], "kind": node["kind"], "name": node["name"], "path": node["path"]},
            "controls": list(controls.values()), "includes_proposed": include_proposed}
