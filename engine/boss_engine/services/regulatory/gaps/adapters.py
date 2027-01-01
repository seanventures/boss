"""Tolerant adapters: plain dicts from the obligations and mapping streams -> the shapes used here.

No import from the sibling streams. Every reader accepts several key spellings and ignores
extra keys, so a field added upstream never breaks the analysis.
"""
from __future__ import annotations

from typing import Any, Iterable, Mapping, Optional

CONFIRMED_STATES = frozenset({"confirmed", "approved", "accepted", "active"})


def _first(d: Mapping[str, Any], *keys: str, default: Any = None) -> Any:
    for k in keys:
        if k in d and d[k] not in (None, ""):
            return d[k]
    return default


def obligation_id(o: Any) -> str:
    if isinstance(o, str):
        return o
    if isinstance(o, Mapping):
        return str(_first(o, "obligation_id", "id", "key", default=""))
    return ""


def norm_obligation(o: Any) -> dict[str, Any]:
    if isinstance(o, str):
        return {"id": o, "title": o, "modality": "must", "critical": False}
    if not isinstance(o, Mapping):
        return {"id": "", "title": "", "modality": "must", "critical": False}
    sev = str(_first(o, "severity", "criticality", "priority", default="")).lower()
    return {
        "id": obligation_id(o),
        "title": str(_first(o, "title", "summary", "text", "label", default=""))[:300],
        "modality": str(_first(o, "modality", "strength", default="must")).lower(),
        "critical": bool(o.get("critical")) or sev == "critical",
        "ref": _first(o, "ref", "citation", "section", default=None),
    }


def _diff_items(raw: Any) -> list[Any]:
    if not raw:
        return []
    if isinstance(raw, Mapping):
        return list(raw.values())
    return list(raw)


def norm_diff(diff: Optional[Mapping[str, Any]]) -> dict[str, Any]:
    """`diff_versions` output as a dict: added/changed/removed lists of obligations or ids.

    A changed item may be an obligation, an id, or {"before": ..., "after": ...}.
    """
    diff = diff or {}
    out: dict[str, Any] = {
        "from_version": str(_first(diff, "from_version", "old_version", "from", default="")),
        "to_version": str(_first(diff, "to_version", "new_version", "to", default="")),
        "added": {}, "changed": {}, "removed": {},
    }
    for bucket in ("added", "changed", "removed"):
        for item in _diff_items(diff.get(bucket)):
            if isinstance(item, Mapping) and bucket == "changed" and ("after" in item or "before" in item):
                base = item.get("after") or item.get("before")
            else:
                base = item
            n = norm_obligation(base)
            if n["id"]:
                out[bucket][n["id"]] = n
    return out


def norm_mappings(mappings: Optional[Iterable[Mapping[str, Any]]]) -> list[dict[str, Any]]:
    out = []
    for m in mappings or []:
        if not isinstance(m, Mapping):
            continue
        oid = str(_first(m, "obligation_id", "obligation", default=""))
        cid = str(_first(m, "control_id", "control", default=""))
        if not oid or not cid:
            continue
        status = str(_first(m, "status", "state", default="proposed")).lower()
        out.append({"obligation_id": oid, "control_id": cid, "status": status,
                    "confirmed": status in CONFIRMED_STATES or m.get("confirmed") is True})
    return out


def norm_controls(controls: Optional[Iterable[Mapping[str, Any]]],
                  code_links: Optional[Iterable[Mapping[str, Any]]] = None) -> dict[str, dict[str, Any]]:
    """control id -> {id, title, owner, code_links[list of str]}; links may sit on the control
    (`code_links`/`links`) or in a separate control->code list ({control_id, path|ref})."""
    out: dict[str, dict[str, Any]] = {}
    for c in controls or []:
        if not isinstance(c, Mapping):
            continue
        cid = str(_first(c, "control_id", "id", "key", default=""))
        if not cid:
            continue
        links = [_link(x) for x in (c.get("code_links") or c.get("links") or [])]
        out[cid] = {"id": cid, "title": str(_first(c, "title", "name", default=""))[:300],
                    "owner": _first(c, "owner", "owner_id", default=None),
                    "code_links": [x for x in links if x]}
    for link in code_links or []:
        if isinstance(link, Mapping):
            cid = str(_first(link, "control_id", "control", default=""))
            ref = _link(link)
            if cid in out and ref and ref not in out[cid]["code_links"]:
                out[cid]["code_links"].append(ref)
    return out


def _link(x: Any) -> str:
    if isinstance(x, str):
        return x
    if isinstance(x, Mapping):
        return str(_first(x, "path", "ref", "symbol", "target", default=""))
    return ""
