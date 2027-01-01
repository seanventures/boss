"""The control mapping (`packs/case-management/controls.yaml`, SPEC §7.4) and its report.

`validate_controls` holds the file to the pack: every evidence event is in the SPEC §7.1 catalogue,
every acceptance test id exists (AT-01..AT-26), every area is declared, and every case-decisions
feature names a module or attribute that really exists. `control_report` is what the auditor
export renders: each control with its features and the count of its evidence events in range
(a control with no evidence in the range is reported as such, never hidden).
"""
from __future__ import annotations

import importlib
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

import yaml

from .audit import CaseAuditEvent

CONTROLS_PATH = Path(__file__).resolve().parents[3] / "controls.yaml"

#: SPEC §7.1, every audit event of the pack.
SPEC_EVENTS = frozenset("""
ingest.file_received ingest.file_processed ingest.row_rejected alert.ingested alert.deduplicated
alert.scored alert.routed
alert.claimed alert.assigned alert.released alert.viewed alert.fp_proposed alert.fp_approved
alert.fp_returned alert.closed alert.promoted alert.reopened alert.sla_warned alert.sla_breached
case.created case.viewed case.state_changed case.field_changed case.alert_linked case.escalated
case.reassigned case.legal_hold_set case.reopened
note.added attachment.uploaded attachment.downloaded screening.requested screening.hit_dispositioned
ai.requested ai.draft_produced narrative.edited narrative.accepted
decision.proposed decision.approved decision.returned decision.rejected decision.routed_next_tier
sar.drafted sar.edited sar.marked_ready sar.exported sar.filing_recorded sar.withdrawn
evidence_pack.built evidence_pack.downloaded evidence_pack.verified
config.overlay_proposed config.overlay_applied user.role_mapped retention.purge_run
export.audit_bundle
qa.sample_drawn qa.review_submitted qa.finding_raised
auth.denied pii.unmask
""".split())
ACCEPTANCE_TESTS = frozenset(f"AT-{n:02d}" for n in range(1, 27))
STREAMS = frozenset({"case-core", "case-decisions", "case-investigator", "case-ops", "case-ui",
                     "framework"})


def load_controls(path: Optional[Path] = None) -> dict[str, Any]:
    return yaml.safe_load((path or CONTROLS_PATH).read_text(encoding="utf-8"))


def _resolves(dotted: str) -> bool:
    parts = dotted.split(".")
    for i in range(len(parts), 0, -1):
        try:
            obj: Any = importlib.import_module(".".join(parts[:i]))
        except ImportError:
            continue
        for attr in parts[i:]:
            if not hasattr(obj, attr):
                return False
            obj = getattr(obj, attr)
        return True
    return False


def validate_controls(doc: Mapping[str, Any]) -> list[str]:
    problems: list[str] = []
    if doc.get("format") != "case-controls/v1":
        problems.append("format: must be case-controls/v1")
    areas = set((doc.get("areas") or {}).keys())
    seen: set[str] = set()
    for i, c in enumerate(doc.get("controls") or []):
        where = f"controls[{i}] {c.get('id')}"
        if c.get("id") in seen:
            problems.append(f"{where}: duplicate id")
        seen.add(c.get("id"))
        if c.get("area") not in areas:
            problems.append(f"{where}: area {c.get('area')!r} is not declared")
        if not c.get("features"):
            problems.append(f"{where}: maps to no feature")
        for f in c.get("features") or []:
            if f.get("stream") not in STREAMS:
                problems.append(f"{where}: unknown stream {f.get('stream')!r}")
            if f.get("stream") == "case-decisions" and not _resolves(str(f.get("module"))):
                problems.append(f"{where}: module {f.get('module')!r} does not exist")
        for e in c.get("evidence") or []:
            if e not in SPEC_EVENTS:
                problems.append(f"{where}: evidence event {e!r} is not in the pack's catalogue")
        if not c.get("evidence"):
            problems.append(f"{where}: produces no evidence")
        for t in c.get("acceptance_tests") or []:
            if t not in ACCEPTANCE_TESTS:
                problems.append(f"{where}: unknown acceptance test {t!r}")
    return problems


def control_report(events: Iterable[CaseAuditEvent], *, doc: Optional[Mapping[str, Any]] = None
                   ) -> list[dict[str, Any]]:
    """Each control with its evidence counted from `events` (already cut to the export range)."""
    doc = doc or load_controls()
    counts: dict[str, int] = {}
    for e in events:
        counts[e.action] = counts.get(e.action, 0) + 1
    out = []
    for c in doc["controls"]:
        evidence = {e: counts.get(e, 0) for e in c["evidence"]}
        out.append({"id": c["id"], "area": c["area"], "title": c["title"],
                    "features": [f["name"] for f in c["features"]],
                    "acceptance_tests": list(c.get("acceptance_tests") or []),
                    "evidence": evidence,
                    "status": "evidenced" if any(evidence.values()) else "no_evidence_in_range"})
    return out
