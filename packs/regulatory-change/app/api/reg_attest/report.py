"""The regulator-ready report: obligation -> control -> implementation -> evidence -> attestation.

`build_report` walks the register (RegisterSource) and the attestation service into one document
(`boss-regchange-report/1`), filterable by regulation, version and status. Every non-retired
obligation that matches the regulation/version filter appears exactly once; one with no approved
control, or with an open gap, is a `gap` row, never silently missing. `completeness` says what a
regulator would ask about first (unmapped obligations, controls with no owner, no evidence, no
current attestation) and `complete` is true only when all of those are empty.

Row status, worst first:  gap > exception > overdue > unowned > pending > attested.
(`exception`: the owner attested the control did NOT operate; open until someone else closes it.)

Exports:
  to_json(report)   canonical UTF-8 JSON (sorted keys), carrying `content_sha256` over the
                    content; verify_report_json() re-computes it (a changed byte is caught).
  to_csv(report)    one row per obligation x control, formula-safe cells (ported from PR #686)
  to_pdf(report)    a deterministic PDF (reportlab, invariant): the same report -> the same bytes.
  bundle_attachments(report, audit)   the files the org's signed evidence bundle carries
                    (identity/audit_export.evidence_bundle(attachments=...), PR #667).
"""
from __future__ import annotations

import hashlib
import html
import io
import json
from dataclasses import asdict
from datetime import datetime
from typing import Any, Mapping, Optional

from . import schedule
from .attestation import AttestationService
from .audit import AuditLog
from .interface import RegisterSource

FORMAT = "boss-regchange-report/1"
STATUSES = ("gap", "exception", "overdue", "unowned", "pending", "attested")
_RANK = {s: i for i, s in enumerate(STATUSES)}
ATTACHMENT_DIR = "attachments/regulatory-change/"


def _plain(value: Any) -> Any:
    return json.loads(json.dumps(value, default=lambda v: v.isoformat() if hasattr(v, "isoformat") else str(v)))


def control_status(service: AttestationService, control_id: str, now: datetime) -> tuple[str, Optional[dict]]:
    """The control's status for the period that has just ended, and that attestation (or None)."""
    if control_id not in service.owners:
        latest = service.latest(control_id)
        return "unowned", latest.as_dict() if latest else None
    period = schedule.attestable_period(now.date(), service.cadence_of(control_id))
    current = next((a for a in service.history(control_id) if a.period == period.label), None)
    if current is None:
        return "pending", None
    if current.status == "attested":
        return "attested", current.as_dict()
    if current.status == "exception":
        return "exception", current.as_dict()
    if now.date() > current.due:
        return "overdue", current.as_dict()
    return "pending", current.as_dict()


def build_report(register: RegisterSource, service: AttestationService, *, now: datetime,
                 regulation: Optional[str] = None, version: Optional[str] = None,
                 status: Optional[str] = None) -> dict[str, Any]:
    if status is not None and status not in STATUSES:
        raise ValueError(f"status must be one of {', '.join(STATUSES)}")
    controls = {c.id: c for c in register.controls()}
    by_obligation: dict[str, list] = {}
    for m in register.mappings():
        if m.status == "approved" and m.control_id in controls:
            by_obligation.setdefault(m.obligation_id, []).append(m)
    gaps_by_obligation: dict[str, list] = {}
    for g in register.gaps():
        gaps_by_obligation.setdefault(g.obligation_id, []).append(g)

    scoped = [o for o in register.obligations()
              if (regulation is None or o.regulation == regulation)
              and (version is None or o.version == version)]
    retired = [o for o in scoped if o.status == "retired"]
    live = sorted((o for o in scoped if o.status != "retired"),
                  key=lambda o: (o.regulation, o.version, o.citation, o.id))

    rows: list[dict[str, Any]] = []
    all_rows: list[dict[str, Any]] = []
    seen_controls: dict[str, dict[str, Any]] = {}
    for ob in live:
        entries = []
        for m in sorted(by_obligation.get(ob.id, []), key=lambda m: m.control_id):
            c = controls[m.control_id]
            c_status, att = control_status(service, c.id, now)
            entry = {
                "control": asdict(c),
                "owner_id": service.owners.get(c.id),
                "mapping": {"status": m.status, "rationale": m.rationale},
                "implementations": [asdict(i) for i in register.implementations(c.id)],
                "evidence": [asdict(e) for e in register.evidence(c.id)],
                "attestation": att,
                "attestation_history": [
                    {"id": a.id, "period": a.period, "status": a.status, "signer_id": a.signer_id,
                     "checker_id": a.checker_id, "signed_at": a.signed_at,
                     "payload_sha256": a.payload_sha256, "outcome": a.outcome,
                     "exception_closed_by": a.exception_closed_by}
                    for a in service.history(c.id)],
                "status": c_status,
            }
            entries.append(entry)
            seen_controls[c.id] = entry
        gaps = [asdict(g) for g in sorted(gaps_by_obligation.get(ob.id, []), key=lambda g: g.id)]
        open_gap = any(g["status"] != "closed" for g in gaps)
        row_status = "gap" if (not entries or open_gap) else min(
            (e["status"] for e in entries), key=lambda s: _RANK[s])
        row = {"obligation": asdict(ob), "status": row_status, "controls": entries, "gaps": gaps}
        all_rows.append(row)
        if status is None or row_status == status:
            rows.append(row)

    completeness = {
        "obligations_in_scope": len(live),
        "obligations_listed": len(rows),
        "retired_excluded": len(retired),
        "unmapped_obligations": [r["obligation"]["id"] for r in all_rows if not r["controls"]],
        "open_gaps": sorted(g["id"] for r in all_rows for g in r["gaps"] if g["status"] != "closed"),
        "controls_without_owner": sorted(c for c, e in seen_controls.items() if not e["owner_id"]),
        "controls_without_evidence": sorted(c for c, e in seen_controls.items() if not e["evidence"]),
        "controls_with_open_exception": sorted(
            c for c, e in seen_controls.items() if e["status"] == "exception"),
        "controls_without_current_attestation": sorted(
            c for c, e in seen_controls.items() if e["status"] != "attested"),
    }
    completeness["complete"] = not any(completeness[k] for k in (
        "unmapped_obligations", "open_gaps", "controls_without_owner", "controls_without_evidence",
        "controls_with_open_exception", "controls_without_current_attestation"))
    by_status = {s: 0 for s in STATUSES}
    for r in all_rows:
        by_status[r["status"]] += 1
    body = _plain({
        "format": FORMAT,
        "as_of": now.isoformat(),
        "filters": {"regulation": regulation, "version": version, "status": status},
        "summary": {"obligations": len(all_rows), "controls": len(seen_controls),
                    "by_status": by_status},
        "completeness": completeness,
        "rows": rows,
    })
    body["content_sha256"] = content_sha256(body)
    return body


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def content_sha256(report: Mapping[str, Any]) -> str:
    return hashlib.sha256(_canonical({k: v for k, v in report.items() if k != "content_sha256"})).hexdigest()


def to_json(report: Mapping[str, Any]) -> bytes:
    return json.dumps(report, sort_keys=True, indent=1, ensure_ascii=False).encode("utf-8") + b"\n"


def verify_report_json(data: bytes) -> dict[str, Any]:
    """Never raises: {ok, errors}. Checks the format and re-computes content_sha256."""
    try:
        doc = json.loads(data)
    except (ValueError, UnicodeDecodeError):
        return {"ok": False, "errors": ["not JSON"]}
    errors = []
    if not isinstance(doc, dict) or doc.get("format") != FORMAT:
        return {"ok": False, "errors": [f"not a {FORMAT} document"]}
    if content_sha256(doc) != doc.get("content_sha256"):
        errors.append("content_sha256 does not re-compute: the report was changed")
    return {"ok": not errors, "errors": errors}


# ---- CSV (formula-safe: a cell starting =, +, -, @, tab or CR gets a leading quote) ----------------

CSV_COLUMNS = ("regulation", "version", "citation", "obligation_id", "obligation_title", "row_status",
               "control_id", "control_name", "owner_id", "implementations", "evidence",
               "attestation_period", "attestation_status", "outcome", "signer_id", "checker_id",
               "exception_closed_by", "payload_sha256", "control_status", "gaps")
_FORMULA_STARTS = ("=", "+", "-", "@", "\t", "\r")


def _cell(value: Any) -> str:
    text = "" if value is None else str(value)
    return "'" + text if text.startswith(_FORMULA_STARTS) else text


def to_csv(report: Mapping[str, Any]) -> bytes:
    import csv

    out = io.StringIO()
    w = csv.writer(out, lineterminator="\n")
    w.writerow(CSV_COLUMNS)
    for row in report.get("rows") or []:
        ob = row["obligation"]
        gaps = ";".join(f"{g['id']}:{g['status']}" + (f":{g['remediation_build']}" if g.get("remediation_build") else "")
                        for g in row["gaps"])
        for e in row["controls"] or [None]:
            c = (e or {}).get("control") or {}
            att = (e or {}).get("attestation") or {}
            w.writerow([_cell(v) for v in (
                ob["regulation"], ob["version"], ob["citation"], ob["id"], ob["title"], row["status"],
                c.get("id"), c.get("name"), (e or {}).get("owner_id"),
                ";".join(f"{i['kind']}:{i['ref']}" for i in (e or {}).get("implementations", [])),
                ";".join(v["id"] for v in (e or {}).get("evidence", [])),
                att.get("period"), att.get("status"), att.get("outcome"), att.get("signer_id"),
                att.get("checker_id"), att.get("exception_closed_by"), att.get("payload_sha256"),
                (e or {}).get("status"), gaps)])
    return out.getvalue().encode("utf-8")


# ---- PDF --------------------------------------------------------------------------------------------

def _esc(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=False)


def to_pdf(report: Mapping[str, Any]) -> bytes:
    """A deterministic PDF: reportlab's invariant mode fixes the dates and document id, so the same
    report always gives the same bytes. Every value is escaped: register text is data, not markup."""
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    ss = getSampleStyleSheet()
    h1 = ParagraphStyle("h1", parent=ss["Heading1"], fontSize=15, spaceAfter=4)
    h2 = ParagraphStyle("h2", parent=ss["Heading2"], fontSize=11, spaceBefore=8, spaceAfter=3)
    body = ParagraphStyle("b", parent=ss["BodyText"], fontSize=8.5, leading=11)
    small = ParagraphStyle("s", parent=body, fontSize=7, leading=9)

    def p(text: Any, style=body) -> Paragraph:
        return Paragraph(_esc(text), style)

    flow: list[Any] = [p("Obligations to controls: attestation report", h1)]
    f = report.get("filters") or {}
    flow.append(p(f"As of {report.get('as_of')} | regulation {f.get('regulation') or 'all'} | "
                  f"version {f.get('version') or 'all'} | status {f.get('status') or 'all'}"))
    summ = report.get("summary") or {}
    comp = report.get("completeness") or {}
    flow.append(p(f"{summ.get('obligations', 0)} obligations, {summ.get('controls', 0)} controls. "
                  + ", ".join(f"{k}: {v}" for k, v in (summ.get("by_status") or {}).items())))
    flow.append(p("Complete: " + ("yes" if comp.get("complete") else "no") + ". Unmapped: "
                  + (", ".join(comp.get("unmapped_obligations") or []) or "none") + ". Open gaps: "
                  + (", ".join(comp.get("open_gaps") or []) or "none") + "."))
    flow.append(p(f"Content SHA-256 {report.get('content_sha256')}", small))
    style = TableStyle([("GRID", (0, 0), (-1, -1), 0.25, colors.grey),
                        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#e8ecf2")),
                        ("VALIGN", (0, 0), (-1, -1), "TOP")])
    for row in report.get("rows") or []:
        ob = row["obligation"]
        flow.append(p(f"{ob['citation']} {ob['title']} [{row['status']}]", h2))
        flow.append(p(f"{ob['regulation']} {ob['version']} ({ob['status']}). {ob.get('text') or ''}"))
        data = [[p("Control", small), p("Implementation", small), p("Evidence", small),
                 p("Attestation", small)]]
        for e in row["controls"]:
            c = e["control"]
            att = e.get("attestation") or {}
            data.append([
                p(f"{c['id']} {c['name']} (owner {e.get('owner_id') or 'none'})", small),
                p("; ".join(f"{i['kind']}: {i['ref']}" for i in e["implementations"]) or "none", small),
                p("; ".join(f"{v['id']} {v['title']}" for v in e["evidence"]) or "none", small),
                p((f"{att.get('period')} {att.get('status')} ({att.get('outcome', 'effective')}) signed {att.get('signer_id') or '-'} "
                   f"checked {att.get('checker_id') or '-'} sha {str(att.get('payload_sha256') or '-')[:16]}"
                   if att else "none") + f" [{e['status']}]", small),
            ])
        for g in row["gaps"]:
            data.append([p(f"Gap {g['id']} ({g['kind']}, {g['status']})", small),
                         p(g["summary"], small),
                         p("build " + (g.get("remediation_build") or "none"), small),
                         p(", ".join(g.get("evidence_ids") or []) or "-", small)])
        t = Table(data, colWidths=[45 * mm, 45 * mm, 45 * mm, 45 * mm], repeatRows=1)
        t.setStyle(style)
        flow.append(t)
        flow.append(Spacer(1, 3 * mm))
    out = io.BytesIO()
    doc = SimpleDocTemplate(out, pagesize=A4, title="Attestation report", author="BOSS",
                            leftMargin=14 * mm, rightMargin=14 * mm, topMargin=14 * mm,
                            bottomMargin=14 * mm, invariant=1)
    doc.build(flow)
    return out.getvalue()


def bundle_attachments(report: Mapping[str, Any], audit: Optional[AuditLog] = None) -> dict[str, bytes]:
    """The files the signed evidence bundle carries for this pack (names under ATTACHMENT_DIR)."""
    files = {ATTACHMENT_DIR + "report.json": to_json(report),
             ATTACHMENT_DIR + "report.csv": to_csv(report),
             ATTACHMENT_DIR + "report.pdf": to_pdf(report)}
    if audit is not None:
        files[ATTACHMENT_DIR + "attestation-audit.json"] = json.dumps(
            audit.export(), sort_keys=True, indent=1, ensure_ascii=False).encode("utf-8") + b"\n"
    return files
