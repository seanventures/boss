"""The attestation workflow: owners per control, a periodic schedule, signed statements with
evidence, maker-checker where the overlay says so, and escalation of overdue attestations.

    open ──submit──► attested                       (no maker-checker for this control)
    open ──submit──► pending_review ──approve──► attested
                                    └─return───► returned ──submit──► pending_review ...
    open ──submit(outcome=exception)──► exception ──close_exception──► attested

An EXCEPTION is the owner attesting that the control did NOT operate as designed (ported from the
duplicate stream PR #686). It never satisfies the period: the compliance lead is told at once, it
keeps escalating, and only someone else holding the checker role or the lead role closes it, with
the evidence of the fix (the person who raised it cannot close it).

Rules held here (every refusal is audited as `attestation.refused` and raised with its reason):
  * only the assigned owner signs; a statement is always required; at least
    `rules.attestation_min_evidence` evidence links, each an evidence id of this control, an
    https:// URL or a boss:// reference (never javascript:, data:, file: ...);
  * the checker holds `roles.attestation_checker_role` and is never the signer (four-eyes);
  * escalation is monotonic and idempotent: each level fires once per attestation, in order, and
    a level with nobody to tell falls through to the compliance lead, so nothing is dropped;
    while an attestation waits on its checker, step 1 tells the checkers, not the owner;
  * every action is one `AuditLog.emit` in the same call that makes the change.

Time is always passed in (`now`), so schedules and escalation are tested without a clock.
"""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime
from typing import Any, Optional, Protocol, Sequence

from . import schedule
from .audit import AuditLog
from .config import AttestationConfig
from .interface import Directory, RegisterSource, control_of

SYSTEM_ACTOR = "system:attestation-scheduler"
STATUSES = ("open", "pending_review", "returned", "exception", "attested")
OPEN_STATUSES = ("open", "pending_review", "returned", "exception")
OUTCOMES = ("effective", "exception")
_LINK = re.compile(r"^(https://[^\s<>\"']+|boss://[A-Za-z0-9._/:-]+)$")


@dataclass(frozen=True)
class Actor:
    id: str
    roles: frozenset[str] = frozenset()

    def has(self, role: str) -> bool:
        return role in self.roles


@dataclass(frozen=True)
class Notification:
    recipient_id: str
    attestation_id: str
    level: int
    subject: str
    body: str


class Notifier(Protocol):
    def send(self, note: Notification) -> None: ...


class MemoryNotifier:
    def __init__(self) -> None:
        self.sent: list[Notification] = []

    def send(self, note: Notification) -> None:
        self.sent.append(note)


@dataclass(frozen=True)
class Escalation:
    level: int
    at: str
    recipients: tuple[str, ...]


@dataclass(frozen=True)
class Attestation:
    id: str
    control_id: str
    period: str
    period_start: date
    period_end: date
    due: date
    owner_id: str
    maker_checker: bool
    status: str = "open"
    statement: str = ""
    evidence_links: tuple[str, ...] = ()
    signer_id: Optional[str] = None
    signed_at: Optional[str] = None
    payload_sha256: Optional[str] = None
    checker_id: Optional[str] = None
    reviewed_at: Optional[str] = None
    review_note: str = ""
    escalation_level: int = 0
    escalations: tuple[Escalation, ...] = ()
    opened_at: Optional[str] = None
    outcome: str = "effective"
    exception_raised_by: Optional[str] = None
    exception_closed_by: Optional[str] = None
    exception_closed_at: Optional[str] = None
    closure_note: str = ""
    closure_evidence: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        out = asdict(self)
        for k in ("period_start", "period_end", "due"):
            out[k] = getattr(self, k).isoformat()
        out["evidence_links"] = list(self.evidence_links)
        out["closure_evidence"] = list(self.closure_evidence)
        out["escalations"] = [dict(asdict(e), recipients=list(e.recipients)) for e in self.escalations]
        return out


class AttestationRefused(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def payload_digest(*, control_id: str, period: str, statement: str, evidence_links: Sequence[str],
                   signer_id: str, signed_at: str, outcome: str = "effective") -> str:
    """What the signer signed: a SHA-256 over the canonical statement payload. The report carries
    it; the signed evidence bundle (Ed25519 over its manifest) covers the report."""
    body = {"control_id": control_id, "period": period, "statement": statement,
            "evidence_links": sorted(evidence_links), "signer_id": signer_id, "signed_at": signed_at}
    if outcome != "effective":  # an effective attestation's digest is unchanged by the field
        body["outcome"] = outcome
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False).encode("utf-8")).hexdigest()


@dataclass
class AttestationService:
    register: RegisterSource
    directory: Directory
    cfg: AttestationConfig
    audit: AuditLog = field(default_factory=AuditLog)
    notifier: Notifier = field(default_factory=MemoryNotifier)
    owners: dict[str, str] = field(default_factory=dict)
    _items: dict[str, Attestation] = field(default_factory=dict)

    # ---- owners ---------------------------------------------------------------------------------

    def assign_owner(self, control_id: str, owner_id: str, *, by: Actor, now: datetime) -> None:
        if not (by.has(self.cfg.admin_role) or by.has(self.cfg.compliance_lead_role)):
            self._refuse("not_allowed", f"only {self.cfg.admin_role} or {self.cfg.compliance_lead_role} "
                         "assigns control owners", by, "control", control_id, now)
        if control_of(self.register, control_id) is None:
            self._refuse("unknown_control", f"no control {control_id}", by, "control", control_id, now)
        if not owner_id.strip():
            self._refuse("no_owner", "name the owner", by, "control", control_id, now)
        before = self.owners.get(control_id)
        self.owners[control_id] = owner_id
        self.audit.emit("owner.assigned", actor_id=by.id, object_type="control", object_id=control_id,
                        at=now, details={"owner_id": owner_id, "previous_owner_id": before})
        # An open attestation follows its control to the new owner.
        for item in self._open_for(control_id):
            self._items[item.id] = replace(item, owner_id=owner_id)

    def unowned_controls(self) -> list[str]:
        return [c.id for c in self.register.controls() if c.id not in self.owners]

    # ---- the schedule ---------------------------------------------------------------------------

    def cadence_of(self, control_id: str) -> str:
        control = control_of(self.register, control_id)
        return (control.cadence if control and control.cadence else None) or self.cfg.cadence

    def open_due(self, now: datetime) -> list[Attestation]:
        """Open the attestation for the period that has just ended, for every owned control that
        has none yet. Idempotent: running it twice opens nothing new."""
        opened: list[Attestation] = []
        for control in self.register.controls():
            owner = self.owners.get(control.id)
            if owner is None:
                continue
            period = schedule.attestable_period(now.date(), self.cadence_of(control.id))
            if any(a.control_id == control.id and a.period == period.label for a in self._items.values()):
                continue
            item = Attestation(
                id="att_" + uuid.uuid4().hex[:16], control_id=control.id, period=period.label,
                period_start=period.start, period_end=period.end,
                due=schedule.due_date(period, self.cfg), owner_id=owner,
                maker_checker=self.cfg.maker_checker_applies(high_risk=control.high_risk),
                opened_at=now.isoformat())
            self._items[item.id] = item
            self.audit.emit("attestation.opened", actor_id=SYSTEM_ACTOR, object_type="attestation",
                            object_id=item.id, at=now,
                            details={"control_id": control.id, "period": period.label,
                                     "due": item.due.isoformat(), "owner_id": owner,
                                     "maker_checker": item.maker_checker})
            opened.append(item)
        return opened

    # ---- signing and review ---------------------------------------------------------------------

    def submit(self, attestation_id: str, *, statement: str, evidence_links: Sequence[str],
               signer: Actor, now: datetime, outcome: str = "effective") -> Attestation:
        item = self._get(attestation_id, signer, now)
        if outcome not in OUTCOMES:
            self._refuse("bad_outcome", "the outcome is effective or exception", signer,
                         "attestation", item.id, now)
        if item.status not in ("open", "returned"):
            self._refuse("not_open", f"this attestation is {item.status}", signer, "attestation",
                         item.id, now)
        if signer.id != item.owner_id:
            self._refuse("not_owner", "only the control owner signs its attestation", signer,
                         "attestation", item.id, now)
        statement = (statement or "").strip()
        if not statement:
            self._refuse("no_statement", "write the attestation statement", signer, "attestation",
                         item.id, now)
        if len(statement) > 8000:
            self._refuse("statement_too_long", "keep the statement under 8000 characters", signer,
                         "attestation", item.id, now)
        links = tuple(dict.fromkeys(s.strip() for s in evidence_links if s and s.strip()))
        known = {e.id for e in self.register.evidence(item.control_id)}
        bad = [s for s in links if s not in known and not _LINK.match(s)]
        if bad:
            self._refuse("bad_evidence_link", "evidence must be an evidence id of this control, an "
                         f"https:// link or a boss:// reference: {bad[0][:80]}", signer,
                         "attestation", item.id, now)
        # An exception describes a failure: its statement is the record, evidence is optional.
        if outcome == "effective" and len(links) < self.cfg.min_evidence:
            self._refuse("needs_evidence", f"attach at least {self.cfg.min_evidence} evidence "
                         "link(s)", signer, "attestation", item.id, now)
        signed_at = now.isoformat()
        digest = payload_digest(control_id=item.control_id, period=item.period, statement=statement,
                                evidence_links=links, signer_id=signer.id, signed_at=signed_at,
                                outcome=outcome)
        if outcome == "exception":
            status = "exception"
        else:
            status = "pending_review" if item.maker_checker else "attested"
        item = replace(item, status=status, statement=statement, evidence_links=links,
                       signer_id=signer.id, signed_at=signed_at, payload_sha256=digest,
                       checker_id=None, reviewed_at=None, review_note="", outcome=outcome,
                       exception_raised_by=signer.id if outcome == "exception" else None)
        self._items[item.id] = item
        self.audit.emit("attestation.submitted", actor_id=signer.id, object_type="attestation",
                        object_id=item.id, at=now,
                        details={"control_id": item.control_id, "period": item.period,
                                 "status": status, "payload_sha256": digest,
                                 "evidence_links": list(links), "outcome": outcome})
        if outcome == "exception":
            self._exception_raised(item, now)
        return item

    def _exception_raised(self, item: Attestation, now: datetime) -> None:
        to = tuple(self.directory.users_with_role(self.cfg.compliance_lead_role)) or (SYSTEM_ACTOR,)
        for rid in to:
            self.notifier.send(Notification(
                rid, item.id, schedule.LEVEL_LEAD,
                f"Control exception: {item.control_id} {item.period}",
                f"{self.directory.display_name(item.owner_id)} attested that {item.control_id} did "
                f"not operate as designed in {item.period}."))
        self.audit.emit("attestation.exception_raised", actor_id=item.owner_id,
                        object_type="attestation", object_id=item.id, at=now,
                        details={"control_id": item.control_id, "period": item.period,
                                 "recipients": list(to)})

    def close_exception(self, attestation_id: str, *, closer: Actor, note: str,
                        evidence_links: Sequence[str], now: datetime) -> Attestation:
        """Close an exception once the control is fixed: a checker or the compliance lead who did
        not raise it, with a note and the evidence of the fix (the overlay's minimum)."""
        item = self._get(attestation_id, closer, now)
        if item.status != "exception":
            self._refuse("not_an_exception", f"this attestation is {item.status}", closer,
                         "attestation", item.id, now)
        if closer.id == item.exception_raised_by:
            self._refuse("self_closure", "the person who raised an exception cannot close it",
                         closer, "attestation", item.id, now)
        if not (closer.has(self.cfg.checker_role) or closer.has(self.cfg.compliance_lead_role)):
            self._refuse("not_checker", f"closing needs the {self.cfg.checker_role} or "
                         f"{self.cfg.compliance_lead_role} role", closer, "attestation", item.id, now)
        note = (note or "").strip()
        if not note:
            self._refuse("needs_reason", "say how the control was fixed", closer, "attestation",
                         item.id, now)
        links = tuple(dict.fromkeys(s.strip() for s in evidence_links if s and s.strip()))
        known = {e.id for e in self.register.evidence(item.control_id)}
        bad = [s for s in links if s not in known and not _LINK.match(s)]
        if bad:
            self._refuse("bad_evidence_link", "evidence must be an evidence id of this control, an "
                         f"https:// link or a boss:// reference: {bad[0][:80]}", closer,
                         "attestation", item.id, now)
        if len(links) < max(1, self.cfg.min_evidence):
            self._refuse("needs_evidence", "attach the evidence of the fix", closer, "attestation",
                         item.id, now)
        item = replace(item, status="attested", exception_closed_by=closer.id,
                       exception_closed_at=now.isoformat(), closure_note=note,
                       closure_evidence=links)
        self._items[item.id] = item
        self.audit.emit("attestation.exception_closed", actor_id=closer.id,
                        object_type="attestation", object_id=item.id, at=now,
                        details={"control_id": item.control_id, "period": item.period,
                                 "raised_by": item.exception_raised_by, "note": note,
                                 "evidence_links": list(links)})
        return item

    def review(self, attestation_id: str, *, checker: Actor, approve: bool, note: str,
               now: datetime) -> Attestation:
        item = self._get(attestation_id, checker, now)
        if item.status != "pending_review":
            self._refuse("not_pending", f"this attestation is {item.status}", checker,
                         "attestation", item.id, now)
        if checker.id == item.signer_id:
            self._refuse("four_eyes", "the signer cannot review their own attestation", checker,
                         "attestation", item.id, now)
        if not checker.has(self.cfg.checker_role):
            self._refuse("not_checker", f"reviewing needs the {self.cfg.checker_role} role", checker,
                         "attestation", item.id, now)
        note = (note or "").strip()
        if not approve and not note:
            self._refuse("needs_reason", "say why it goes back to the owner", checker,
                         "attestation", item.id, now)
        item = replace(item, status="attested" if approve else "returned", checker_id=checker.id,
                       reviewed_at=now.isoformat(), review_note=note)
        self._items[item.id] = item
        self.audit.emit("attestation.approved" if approve else "attestation.returned",
                        actor_id=checker.id, object_type="attestation", object_id=item.id, at=now,
                        details={"control_id": item.control_id, "period": item.period,
                                 "signer_id": item.signer_id, "note": note,
                                 "payload_sha256": item.payload_sha256})
        return item

    # ---- escalation -----------------------------------------------------------------------------

    def recipients(self, item: Attestation, level: int) -> tuple[str, ...]:
        lead = tuple(self.directory.users_with_role(self.cfg.compliance_lead_role))
        if level == schedule.LEVEL_OWNER:
            if item.status == "pending_review":
                found = tuple(u for u in self.directory.users_with_role(self.cfg.checker_role)
                              if u != item.signer_id)
            else:
                found = (item.owner_id,)
        elif level == schedule.LEVEL_MANAGER:
            manager = self.directory.manager_of(item.owner_id)
            found = (manager,) if manager else tuple(
                self.directory.users_with_role(self.cfg.owner_manager_fallback_role))
        else:
            found = lead
        # Nobody to tell at this step: the compliance lead hears instead; never dropped.
        return found or lead or (SYSTEM_ACTOR,)

    def run_escalations(self, now: datetime) -> list[Notification]:
        sent: list[Notification] = []
        today = now.date()
        for item in sorted(self._items.values(), key=lambda a: (a.due, a.id)):
            if item.status == "attested":
                continue
            target = schedule.escalation_level(item.due, today, self.cfg)
            level = item.escalation_level
            while level < target:
                level += 1
                to = self.recipients(item, level)
                late = schedule.days_overdue(item.due, today)
                subject = (f"Attestation due: {item.control_id} {item.period}" if level == 1 else
                           f"Escalated (step {level}): {item.control_id} {item.period} is {late} "
                           "day(s) overdue")
                body = (f"Control {item.control_id} owned by {self.directory.display_name(item.owner_id)} "
                        f"was due {item.due.isoformat()} and is {item.status.replace('_', ' ')}.")
                for rid in to:
                    note = Notification(rid, item.id, level, subject, body)
                    self.notifier.send(note)
                    sent.append(note)
                item = replace(item, escalation_level=level,
                               escalations=item.escalations + (Escalation(level, now.isoformat(), to),))
                self._items[item.id] = item
                self.audit.emit("attestation.escalated" if level > 1 else "attestation.notified",
                                actor_id=SYSTEM_ACTOR, object_type="attestation", object_id=item.id,
                                at=now, details={"level": level,
                                                 "level_name": schedule.LEVEL_NAMES[level],
                                                 "recipients": list(to), "days_overdue": late,
                                                 "status": item.status})
        return sent

    # ---- reads ----------------------------------------------------------------------------------

    def get(self, attestation_id: str) -> Optional[Attestation]:
        return self._items.get(attestation_id)

    def all(self) -> list[Attestation]:
        return sorted(self._items.values(), key=lambda a: (a.control_id, a.period_start))

    def history(self, control_id: str) -> list[Attestation]:
        return sorted((a for a in self._items.values() if a.control_id == control_id),
                      key=lambda a: a.period_start, reverse=True)

    def latest(self, control_id: str) -> Optional[Attestation]:
        items = self.history(control_id)
        return items[0] if items else None

    def inbox(self, actor: Actor) -> list[dict[str, Any]]:
        """What this person has to act on: attest (owner), review (checker), or chase (escalated to
        them). One row per attestation, with the reason."""
        rows: list[dict[str, Any]] = []
        for item in sorted(self._items.values(), key=lambda a: (a.due, a.control_id)):
            if item.status == "attested":
                continue
            why = None
            if item.owner_id == actor.id and item.status in ("open", "returned"):
                why = "attest"
            elif (item.status == "pending_review" and actor.has(self.cfg.checker_role)
                  and actor.id != item.signer_id):
                why = "review"
            elif (item.status == "exception" and actor.id != item.exception_raised_by
                  and (actor.has(self.cfg.checker_role) or actor.has(self.cfg.compliance_lead_role))):
                why = "close_exception"
            elif any(actor.id in e.recipients for e in item.escalations if e.level > 1):
                why = "escalated"
            if why:
                rows.append({"why": why, "attestation": item.as_dict()})
        return rows

    # ---- internals ------------------------------------------------------------------------------

    def _open_for(self, control_id: str) -> list[Attestation]:
        return [a for a in self._items.values() if a.control_id == control_id and a.status in OPEN_STATUSES]

    def _get(self, attestation_id: str, actor: Actor, now: datetime) -> Attestation:
        item = self._items.get(attestation_id)
        if item is None:
            self._refuse("not_found", f"no attestation {attestation_id}", actor, "attestation",
                         attestation_id, now)
        assert item is not None
        return item

    def _refuse(self, code: str, message: str, actor: Actor, object_type: str, object_id: str,
                now: datetime) -> None:
        self.audit.emit("attestation.refused", actor_id=actor.id or "anonymous",
                        object_type=object_type, object_id=object_id, at=now,
                        details={"code": code, "reason": message})
        raise AttestationRefused(code, message)
