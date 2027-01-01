"""SAR/STR from a generated draft (SPEC §4.2, J1 step 8, template `generic-sar-v1`).

The draft is the template plus the case facts: every field is prefilled from a named source, and a
person edits and approves it. States: draft → ready (★ mlro) → filed (★ mlro, external ref +
date); `withdrawn` from ready (★ mlro; maker-checker'd when `sar.withdraw_requires_checker`).
v1 never transmits to a regulator: `export_sar` produces the filing file (JSON + PDF) and the MLRO
records the external reference afterwards.

TIPPING OFF (SPEC §7.3, AT-16): whether a SAR exists is class C+. `can_see_sar` is the one rule
(mlro, the assigned investigator, approvers on the case's decisions, auditor); a caller that gets
False answers 404, never 403, so existence does not leak.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

from . import pdf
from .audit import AuditSink, canonical, make_event, sha256_hex
from .decisions import Decision, DecisionError, Forbidden, GuardFailed, _deny, _refuse_agent
from .model import SAR_OUTCOMES, Actor, CaseFacts, DecisionKind

TEMPLATES_DIR = Path(__file__).resolve().parents[3] / "templates"


def load_template(name: str = "generic-sar-v1") -> dict[str, Any]:
    if "/" in name or "\\" in name or name.startswith("."):
        raise ValueError("a template name, not a path")
    return json.loads((TEMPLATES_DIR / f"{name}.json").read_text(encoding="utf-8"))


@dataclass(frozen=True)
class SarReport:
    sar_id: str
    case_id: str
    tenant_id: str
    template: str
    fields: Mapping[str, Any]
    sources: Mapping[str, str]
    state: str = "draft"            # draft | ready | filed | withdrawn
    drafted_at: Optional[datetime] = None
    edited_by: frozenset[str] = frozenset()
    external_ref: Optional[str] = None
    filed_at: Optional[datetime] = None
    filed_by: Optional[str] = None
    withdrawn_reason: Optional[str] = None
    exports: tuple[Mapping[str, str], ...] = ()

    def summary(self) -> dict[str, Any]:
        """What the evidence pack shows (§7.2.10): state, reference, dates; no field content."""
        return {"sar_id": self.sar_id, "template": self.template, "state": self.state,
                "external_ref": self.external_ref,
                "filed_at": self.filed_at.isoformat() if self.filed_at else None,
                "filed_by": self.filed_by, "exports": [dict(e) for e in self.exports]}


def _mlro(actor: Actor, sink: AuditSink, sar: SarReport, action: str, at: datetime) -> None:
    _refuse_agent(sink, actor, tenant=sar.tenant_id, action=action, object_type="sar",
                  object_id=sar.sar_id, at=at)
    if not actor.has("mlro") or actor.has("admin"):
        raise _deny(sink, actor, tenant=sar.tenant_id, action=action, object_type="sar",
                    object_id=sar.sar_id, at=at, code="mlro_only",
                    message="Only the MLRO can do this to a SAR.")


def draft_sar(facts: CaseFacts, decision: Decision, *, org: Mapping[str, Any], mlro_id: str,
              at: datetime, sink: AuditSink, actor: Actor, template: str = "generic-sar-v1",
              sar_id: Optional[str] = None) -> SarReport:
    """The generated draft, after the case's SAR/STR outcome is approved (approved → sar_drafting).
    Written by the system (or the MLRO); the AI prefill, when used, arrives as an edit."""
    if decision.kind is not DecisionKind.CASE_OUTCOME or decision.state != "approved" \
            or decision.proposed_outcome not in SAR_OUTCOMES or decision.target_id != facts.case_id:
        raise GuardFailed("sar_needs_approved_decision",
                          "A SAR is drafted only from this case's approved SAR/STR decision.")
    tpl = load_template(template)
    flagged = [t for t in facts.transactions if t.flagged] or list(facts.transactions)
    amount = sum((t.amount for t in flagged), Decimal(0))
    dates = sorted(t.booked_at for t in flagged)
    values: dict[str, Any] = {
        "report_type": "STR" if decision.proposed_outcome == "str_filed" else "SAR",
        "subject": {"customer_ids": list(facts.subject_customer_ids),
                    "kyc": {k: facts.kyc_snapshot[k] for k in sorted(facts.kyc_snapshot)}},
        "activity_period": {"from": dates[0].date().isoformat() if dates else None,
                            "to": dates[-1].date().isoformat() if dates else None},
        "amount": str(amount),
        "currency": facts.currency,
        "typologies": list(facts.typology_ids),
        "transactions": [{"txn_id": t.txn_id, "booked_at": t.booked_at.isoformat(),
                          "amount": str(t.amount), "currency": t.currency,
                          "direction": t.direction, "channel": t.channel,
                          "counterparty_id": t.counterparty_id, "country": t.country}
                         for t in flagged],
        "narrative": facts.narrative.body if facts.narrative else "",
        "linked_alerts": list(facts.linked_alert_ids),
        "filer": {"institution": org.get("name", ""), "mlro_id": mlro_id},
        "case_reference": facts.case_id,
    }
    fields = {f["key"]: values.get(f["key"]) for f in tpl["fields"]}
    sources = {f["key"]: f["source"] for f in tpl["fields"]}
    sar = SarReport(sar_id=sar_id or f"SAR-{facts.case_id}", case_id=facts.case_id,
                    tenant_id=facts.tenant_id, template=tpl["id"], fields=fields, sources=sources,
                    drafted_at=at)
    sink.emit(make_event("sar.drafted", actor=actor, role="system" if actor.kind.value == "system"
                         else "mlro", tenant=facts.tenant_id, object_type="sar",
                         object_id=sar.sar_id, at=at,
                         after={"case_id": facts.case_id, "sar_id": sar.sar_id, "state": "draft",
                                "decision_id": decision.decision_id}))
    return sar


def edit_sar(sar: SarReport, *, actor: Actor, changes: Mapping[str, Any], at: datetime,
             sink: AuditSink, assigned_investigator: Optional[str] = None) -> SarReport:
    """A person edits draft fields (the MLRO, or the case's assigned investigator). The event
    names the changed keys and their hashes, not their content (SAR content stays in the SAR)."""
    _refuse_agent(sink, actor, tenant=sar.tenant_id, action="sar_edit", object_type="sar",
                  object_id=sar.sar_id, at=at)
    if not (actor.has("mlro") or (actor.id == assigned_investigator and actor.has("investigator"))):
        raise _deny(sink, actor, tenant=sar.tenant_id, action="sar_edit", object_type="sar",
                    object_id=sar.sar_id, at=at, code="not_a_sar_editor",
                    message="Only the MLRO or the assigned investigator can edit the SAR draft.")
    if sar.state != "draft":
        raise GuardFailed("sar_not_draft", f"A SAR in {sar.state!r} cannot be edited.")
    unknown = sorted(set(changes) - set(sar.fields))
    if unknown:
        raise GuardFailed("unknown_sar_field", f"Not fields of {sar.template}: {', '.join(unknown)}")
    fields = dict(sar.fields)
    fields.update(changes)
    updated = replace(sar, fields=fields, edited_by=sar.edited_by | {actor.id})
    sink.emit(make_event("sar.edited", actor=actor, role="mlro" if actor.has("mlro")
                         else "investigator", tenant=sar.tenant_id, object_type="sar",
                         object_id=sar.sar_id, at=at,
                         after={"case_id": sar.case_id, "sar_id": sar.sar_id,
                                "changed": {k: sha256_hex(canonical(v)) for k, v in changes.items()}}))
    return updated


def missing_fields(sar: SarReport) -> list[str]:
    tpl = load_template(sar.template)
    out = []
    for f in tpl["fields"]:
        v = sar.fields.get(f["key"])
        empty = v is None or (isinstance(v, (str, list, dict)) and not v) or (
            isinstance(v, dict) and all(x in (None, "", [], {}) for x in v.values()))
        if f.get("required") and empty:
            out.append(f["key"])
    return out


def mark_ready(sar: SarReport, *, actor: Actor, at: datetime, sink: AuditSink) -> SarReport:
    """sar_drafting → sar_ready (★ mlro): every required field valid."""
    _mlro(actor, sink, sar, "mark_ready", at)
    if sar.state != "draft":
        raise GuardFailed("sar_not_draft", f"A SAR in {sar.state!r} cannot be marked ready.")
    missing = missing_fields(sar)
    if missing:
        raise GuardFailed("sar_fields_missing", "Required SAR fields are empty: " + ", ".join(missing))
    updated = replace(sar, state="ready")
    sink.emit(make_event("sar.marked_ready", actor=actor, role="mlro", tenant=sar.tenant_id,
                         object_type="sar", object_id=sar.sar_id, at=at,
                         before={"state": "draft"},
                         after={"case_id": sar.case_id, "sar_id": sar.sar_id, "state": "ready"}))
    return updated


def render_sar_pdf(sar: SarReport, *, footer: str = "Confidential: internal use") -> bytes:
    doc = pdf.Doc(f"{sar.template} {sar.sar_id}", footer=footer)
    doc.h1(f"{sar.fields.get('report_type') or 'SAR'} draft {sar.sar_id}")
    doc.p(f"Template {sar.template}. State {sar.state}. Case {sar.case_id}. "
          "Not transmitted to any regulator by this system.", small=True)
    for key, value in sar.fields.items():
        doc.h2(key.replace("_", " ").capitalize())
        if key == "transactions" and isinstance(value, list):
            doc.table([(t["txn_id"], t["booked_at"], t["amount"], t["currency"], t["direction"],
                        t["channel"], t.get("counterparty_id") or "") for t in value],
                      header=("Txn", "Booked", "Amount", "Ccy", "Dir", "Channel", "Counterparty"))
        elif isinstance(value, (dict, list)):
            doc.p(json.dumps(value, indent=1, sort_keys=True, ensure_ascii=False), small=True)
        else:
            doc.p("" if value is None else str(value))
    return doc.render()


def export_sar(sar: SarReport, *, actor: Actor, at: datetime,
               sink: AuditSink) -> tuple[SarReport, bytes, bytes]:
    """The filing file: `generic-sar-v1` JSON + PDF (ready or filed only). Returns the SAR with the
    export's hashes recorded, the JSON bytes and the PDF bytes."""
    _mlro(actor, sink, sar, "sar_export", at)
    if sar.state not in ("ready", "filed"):
        raise GuardFailed("sar_not_ready", "Only a SAR marked ready can be exported for filing.")
    body = json.dumps({"format": sar.template, "sar_id": sar.sar_id, "case_id": sar.case_id,
                       "state": sar.state, "fields": sar.fields}, indent=1, sort_keys=True,
                      ensure_ascii=False, default=str).encode("utf-8")
    pdf_bytes = render_sar_pdf(sar)
    record = {"at": at.isoformat(), "json_sha256": sha256_hex(body),
              "pdf_sha256": sha256_hex(pdf_bytes), "by": actor.id}
    updated = replace(sar, exports=sar.exports + (record,))
    sink.emit(make_event("sar.exported", actor=actor, role="mlro", tenant=sar.tenant_id,
                         object_type="sar", object_id=sar.sar_id, at=at,
                         after={"case_id": sar.case_id, "sar_id": sar.sar_id,
                                "json_sha256": record["json_sha256"],
                                "pdf_sha256": record["pdf_sha256"]}))
    return updated, body, pdf_bytes


def record_filing(sar: SarReport, *, actor: Actor, external_ref: str, filed_at: datetime,
                  at: datetime, sink: AuditSink) -> SarReport:
    """sar_ready → sar_filed (★ mlro): the regulator's reference and the filing date."""
    _mlro(actor, sink, sar, "record_filing", at)
    if sar.state != "ready":
        raise GuardFailed("sar_not_ready", "Filing can only be recorded for a SAR marked ready.")
    if not (external_ref or "").strip() or filed_at is None:
        raise GuardFailed("filing_reference_required", "The external reference and the filing "
                          "date are both required.")
    if not sar.exports:
        raise GuardFailed("sar_not_exported", "Export the filing file before recording the filing.")
    updated = replace(sar, state="filed", external_ref=external_ref.strip(), filed_at=filed_at,
                      filed_by=actor.id)
    sink.emit(make_event("sar.filing_recorded", actor=actor, role="mlro", tenant=sar.tenant_id,
                         object_type="sar", object_id=sar.sar_id, at=at,
                         before={"state": "ready"},
                         after={"case_id": sar.case_id, "sar_id": sar.sar_id, "state": "filed",
                                "external_ref": updated.external_ref, "filed_at": filed_at}))
    sink.emit(make_event("case.state_changed", actor=actor, role="mlro", tenant=sar.tenant_id,
                         object_type="case", object_id=sar.case_id, at=at,
                         before={"state": "sar_ready"},
                         after={"case_id": sar.case_id, "state": "sar_filed"}))
    return updated


def withdraw(sar: SarReport, *, actor: Actor, reason: str, at: datetime, sink: AuditSink,
             requires_checker: bool = True, decision: Optional[Decision] = None) -> SarReport:
    """sar_ready → withdrawn (case → closed, outcome no_action). With
    `sar.withdraw_requires_checker` (default true) an APPROVED `sar_withdraw` decision for this
    SAR (a second MLRO approved it) must be passed."""
    _mlro(actor, sink, sar, "withdraw", at)
    if sar.state != "ready":
        raise GuardFailed("sar_not_ready", "Only a SAR marked ready can be withdrawn.")
    if not (reason or "").strip():
        raise GuardFailed("reason_required", "A reason is required to withdraw a SAR.")
    if requires_checker and (decision is None or decision.kind is not DecisionKind.SAR_WITHDRAW
                             or decision.state != "approved" or decision.target_id != sar.sar_id):
        raise GuardFailed("withdraw_needs_checker", "Withdrawing a SAR needs an approved "
                          "sar_withdraw decision from a second approver.")
    updated = replace(sar, state="withdrawn", withdrawn_reason=reason)
    sink.emit(make_event("sar.withdrawn", actor=actor, role="mlro", tenant=sar.tenant_id,
                         object_type="sar", object_id=sar.sar_id, at=at, before={"state": "ready"},
                         after={"case_id": sar.case_id, "sar_id": sar.sar_id, "state": "withdrawn",
                                "decision_id": decision.decision_id if decision else None},
                         reason=reason))
    return updated


# ---- tipping-off protection ------------------------------------------------------------------------

def can_see_sar(actor: Actor, facts: CaseFacts, decisions: Iterable[Decision] = ()) -> bool:
    """SPEC §7.3: mlro, the assigned investigator, approvers on the case's decisions, auditor.
    Nobody else learns a SAR exists (agents included: the AI assistant never sees one)."""
    if actor.is_agent:
        return False
    if actor.has("mlro") or actor.has("auditor"):
        return True
    if facts.owner_id is not None and actor.id == facts.owner_id and actor.has("investigator"):
        return True
    return any(actor.id in d.approvers for d in decisions if d.target_id == facts.case_id)


class SarNotFound(DecisionError):
    status = 404


def sar_for(actor: Actor, facts: CaseFacts, sar: Optional[SarReport],
            decisions: Iterable[Decision] = ()) -> SarReport:
    """The SAR read door: a hidden SAR and a missing one give the same 404 (AT-16)."""
    if sar is None or not can_see_sar(actor, facts, decisions):
        raise SarNotFound("not_found", "Not found.")
    return sar


__all__ = ["SarReport", "draft_sar", "edit_sar", "mark_ready", "export_sar", "record_filing",
           "withdraw", "can_see_sar", "sar_for", "SarNotFound", "missing_fields", "load_template",
           "Forbidden"]
