"""Assemble the traceability chain from narrow source interfaces.

`ChainSource` is what the obligations and mapping streams will provide; until they merge, the
tests and the synthetic data use in-memory fakes. Attestations come from the attest store.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Iterable, Mapping, Protocol

FORMAT = "boss-regulatory-report/1"


class ChainSource(Protocol):
    def obligations(self) -> Iterable[Mapping[str, Any]]:
        """Each: {id, title, source_ref?}"""

    def controls_for(self, obligation_id: str) -> Iterable[Mapping[str, Any]]:
        """Each: {id, title?, owner?}"""

    def evidence_for(self, control_id: str) -> Iterable[Mapping[str, Any]]:
        """Each: {ref, kind (code|build|approval|test|document), title?}"""


def _status(controls: list[dict[str, Any]]) -> str:
    if not controls:
        return "no_control"
    if any(not c["evidence"] for c in controls):
        return "no_evidence"
    if any(c["attestation"] is None for c in controls):
        return "not_attested"
    if any(c["attestation"]["outcome"] != "attested" or c["open_exception"] for c in controls):
        return "exception"
    return "complete"


def build_report(source: ChainSource, attestations: Any, *, generated_at: datetime,
                 period: str | None = None) -> dict[str, Any]:
    """One row per obligation, nested controls, each with evidence and its latest attestation
    (for `period` if given). Deterministic: rows sorted by id."""
    rows: list[dict[str, Any]] = []
    for ob in sorted(source.obligations(), key=lambda o: str(o["id"])):
        controls: list[dict[str, Any]] = []
        for c in sorted(source.controls_for(ob["id"]), key=lambda c: str(c["id"])):
            atts = sorted((a for a in attestations.for_control(c["id"])
                           if period is None or a.period == period),
                          key=lambda a: (a.attested_at or datetime.min.replace(tzinfo=generated_at.tzinfo), a.id))
            closed = {a.closes for a in atts if a.closes}
            open_exc = any(a.outcome == "exception" and a.id not in closed for a in atts)
            latest = atts[-1].to_dict() if atts else None
            controls.append({
                "id": c["id"], "title": c.get("title", ""), "owner": c.get("owner", ""),
                "evidence": sorted(({"ref": e["ref"], "kind": e.get("kind", "document"),
                                     "title": e.get("title", "")}
                                    for e in source.evidence_for(c["id"])), key=lambda e: e["ref"]),
                "attestation": latest, "open_exception": open_exc})
        rows.append({"obligation": {"id": ob["id"], "title": ob.get("title", ""),
                                    "source_ref": ob.get("source_ref", "")},
                     "status": _status(controls), "controls": controls})
    summary: dict[str, int] = {}
    for r in rows:
        summary[r["status"]] = summary.get(r["status"], 0) + 1
    return {"format": FORMAT, "generated_at": generated_at.isoformat(), "period": period,
            "summary": {"obligations": len(rows), **dict(sorted(summary.items()))},
            "rows": rows}
