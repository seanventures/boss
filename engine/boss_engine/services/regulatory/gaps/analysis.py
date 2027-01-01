"""Deterministic gap analysis: obligations + version diff + mappings -> gaps. No model, no network.

Gap kinds:
  UNCOVERED  a current obligation with no confirmed control (proposed or rejected do not count)
  IMPACTED   a changed obligation whose confirmed controls need review
  STALE      a removed obligation that still has confirmed controls (they may be retired)
"""
from __future__ import annotations

import hashlib
from typing import Any, Iterable, Mapping, Optional

from . import adapters

UNCOVERED, IMPACTED, STALE = "UNCOVERED", "IMPACTED", "STALE"
SEVERITIES = ("low", "medium", "high", "critical")
_BASE = {UNCOVERED: 2, IMPACTED: 1, STALE: 0}   # index into SEVERITIES


def gap_id(kind: str, obligation_id: str, from_version: str, to_version: str) -> str:
    """Stable: the same change of the same obligation always yields the same id."""
    raw = f"{kind}|{obligation_id}|{from_version}|{to_version}"
    return "gap_" + hashlib.sha256(raw.encode()).hexdigest()[:16]


def _severity(kind: str, ob: Mapping[str, Any], change: str) -> str:
    i = _BASE[kind]
    if ob.get("modality") in ("should", "may", "recommended"):
        i -= 1
    if ob.get("critical"):
        i += 1
    if kind == UNCOVERED and change == "existing":
        i -= 1   # a long-standing hole is real, but the change itself is the urgent signal
    return SEVERITIES[max(0, min(len(SEVERITIES) - 1, i))]


def analyze(obligations: Optional[Iterable[Any]], diff: Optional[Mapping[str, Any]],
            mappings: Optional[Iterable[Mapping[str, Any]]],
            controls: Optional[Iterable[Mapping[str, Any]]] = None,
            code_links: Optional[Iterable[Mapping[str, Any]]] = None) -> list[dict[str, Any]]:
    """`obligations`: the CURRENT (to_version) register. `diff`: added/changed/removed."""
    d = adapters.norm_diff(diff)
    ctl = adapters.norm_controls(controls, code_links)
    confirmed: dict[str, list[str]] = {}
    for m in adapters.norm_mappings(mappings):
        if m["confirmed"] and m["control_id"] not in confirmed.setdefault(m["obligation_id"], []):
            confirmed[m["obligation_id"]].append(m["control_id"])

    current: dict[str, dict[str, Any]] = {}
    for o in obligations or []:
        n = adapters.norm_obligation(o)
        if n["id"] and n["id"] not in d["removed"]:
            current[n["id"]] = n
    for bucket in ("added", "changed"):       # a diff may name obligations the register omits
        for oid, n in d[bucket].items():
            current.setdefault(oid, n)

    fv, tv = d["from_version"], d["to_version"]
    gaps: list[dict[str, Any]] = []

    def build(kind: str, ob: Mapping[str, Any], change: str, cids: list[str], reason: str) -> None:
        links = sorted({x for c in cids if c in ctl for x in ctl[c]["code_links"]})
        gaps.append({
            "id": gap_id(kind, ob["id"], fv, tv), "kind": kind,
            "severity": _severity(kind, ob, change), "status": "open",
            "obligation_id": ob["id"], "obligation_title": ob["title"], "change": change,
            "control_ids": sorted(cids), "code_links": links,
            "from_version": fv, "to_version": tv, "reason": reason,
        })

    for oid in sorted(current):
        ob = current[oid]
        change = "added" if oid in d["added"] else "changed" if oid in d["changed"] else "existing"
        cids = confirmed.get(oid, [])
        if not cids:
            build(UNCOVERED, ob, change, [], f"{change} obligation has no confirmed control")
        elif change == "changed":
            build(IMPACTED, ob, change, cids, "changed obligation: review its mapped controls")
    for oid in sorted(d["removed"]):
        cids = confirmed.get(oid, [])
        if cids:
            build(STALE, d["removed"][oid], "removed", cids,
                  "obligation removed: its controls may be retired")
    rank = {s: i for i, s in enumerate(reversed(SEVERITIES))}
    gaps.sort(key=lambda g: (rank[g["severity"]], g["kind"], g["obligation_id"]))
    return gaps


def summarize(gaps: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    by_kind: dict[str, int] = {}
    by_sev: dict[str, int] = {}
    n = 0
    for g in gaps:
        n += 1
        by_kind[g["kind"]] = by_kind.get(g["kind"], 0) + 1
        by_sev[g["severity"]] = by_sev.get(g["severity"], 0) + 1
    return {"total": n, "by_kind": by_kind, "by_severity": by_sev}
