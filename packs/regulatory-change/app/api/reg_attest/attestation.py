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
  * every action is one audit event in the same transaction as the change (a refusal is audited
    in its own transaction, after the refused one rolls back).

No state lives in the process: everything goes through a `Store` (store.py) and each operation is
one transaction, so N API workers and restarts see one truth, and escalation is computed from the
stored due date and level on every sweep (no timers).

Time is always passed in (`now`), so schedules and escalation are tested without a clock.
"""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, timezone
from typing import Any, Callable, Optional, Protocol, Sequence

from . import schedule
from .audit import AuditEvent, export_events
from .config import AttestationConfig
from .interface import Directory, RegisterSource, control_of
from .store import MemoryStore, Store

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

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Attestation":
        kw = dict(d)
        for k in ("period_start", "period_end", "due"):
            kw[k] = date.fromisoformat(kw[k])
        kw["evidence_links"] = tuple(kw.get("evidence_links") or ())
        kw["closure_evidence"] = tuple(kw.get("closure_evidence") or ())
        kw["escalations"] = tuple(Escalation(int(e["level"]), e["at"], tuple(e["recipients"]))
                                  for e in kw.get("escalations") or ())
        known = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in kw.items() if k in known})


class AttestationRefused(Exception):
    def __init__(self, code: str, message: str, *, actor_id: str = "anonymous",
                 object_type: str = "attestation", object_id: str = "",
                 at: Optional[datetime] = None):
        super().__init__(message)
        self.at = at
        self.code = code
        self.message = message
        self.actor_id = actor_id
        self.object_type = object_type
        self.object_id = object_id


class AuditView:
    """Read the store's audit chain (and emit one event in its own transaction)."""

    def __init__(self, store: Store):
        self._store = store

    def events(self, *, object_id: Optional[str] = None) -> list[AuditEvent]:
        with self._store.tx() as tx:
            return tx.audit_events(object_id=object_id)

    def as_dicts(self) -> list[dict[str, Any]]:
        return [asdict(e) for e in self.events()]

    def export(self) -> dict[str, Any]:
        return export_events(self.as_dicts())

    def emit(self, action: str, *, actor_id: str, object_type: str, object_id: str, at: datetime,
             details: Optional[dict[str, Any]] = None) -> AuditEvent:
        with self._store.tx() as tx:
            return tx.append_audit(action, actor_id=actor_id, object_type=object_type,
                                   object_id=object_id, at=at, details=details)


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
    store: Store = field(default_factory=MemoryStore)
    notifier: Notifier = field(default_factory=MemoryNotifier)

    @property
    def audit(self) -> AuditView:
        return AuditView(self.store)

    @property
    def owners(self) -> dict[str, str]:
        with self.store.tx() as tx:
            return tx.owners()

    # ---- the one write path ---------------------------------------------------------------------

    def _write(self, fn: Callable[[Any, list[Notification]], Any]) -> Any:
        """Run `fn(tx, notes)` in one transaction, then deliver the notes it queued (they are in
        the outbox already, committed with the change). A refusal rolls the transaction back and
        is then audited on its own, so the refused attempt is always on record."""
        notes: list[Notification] = []
        try:
            with self.store.tx() as tx:
                result = fn(tx, notes)
        except AttestationRefused as exc:
            with self.store.tx() as tx:
                tx.append_audit("attestation.refused", actor_id=exc.actor_id or "anonymous",
                                object_type=exc.object_type, object_id=exc.object_id,
                                at=exc.at or datetime.now(timezone.utc), details={"code": exc.code, "reason": exc.message})
            raise
        for note in notes:
            self.notifier.send(note)
        return result

    def _refuse(self, code: str, message: str, actor: Actor, object_type: str, object_id: str,
                now: datetime) -> None:
        raise AttestationRefused(code, message, actor_id=actor.id or "anonymous",
                                 object_type=object_type, object_id=object_id, at=now)

    @staticmethod
    def _queue(tx: Any, notes: list[Notification], note: Notification, now: datetime) -> None:
        tx.outbox(note, at=now)
        notes.append(note)

    # ---- owners ---------------------------------------------------------------------------------

    def assign_owner(self, control_id: str, owner_id: str, *, by: Actor, now: datetime) -> None:
        if not (by.has(self.cfg.admin_role) or by.has(self.cfg.compliance_lead_role)):
            self._write(lambda tx, n: self._refuse(
                "not_allowed", f"only {self.cfg.admin_role} or {self.cfg.compliance_lead_role} "
                "assigns control owners", by, "control", control_id, now))
        if control_of(self.register, control_id) is None:
            self._write(lambda tx, n: self._refuse("unknown_control", f"no control {control_id}", by,
                                                   "control", control_id, now))
        if not owner_id.strip():
            self._write(lambda tx, n: self._refuse("no_owner", "name the owner", by, "control",
                                                   control_id, now))

        def go(tx: Any, notes: list[Notification]) -> None:
            before = tx.owner(control_id)
            tx.set_owner(control_id, owner_id, by=by.id, at=now)
            tx.append_audit("owner.assigned", actor_id=by.id, object_type="control",
                            object_id=control_id, at=now,
                            details={"owner_id": owner_id, "previous_owner_id": before})
            # An open attestation follows its control to the new owner.
            for item in tx.all():
                if item.control_id == control_id and item.status in OPEN_STATUSES:
                    tx.save(replace(item, owner_id=owner_id), at=now)
        self._write(go)

    def unowned_controls(self) -> list[str]:
        owners = self.owners
        return [c.id for c in self.register.controls() if c.id not in owners]

    # ---- the schedule ---------------------------------------------------------------------------

    def cadence_of(self, control_id: str) -> str:
        control = control_of(self.register, control_id)
        return (control.cadence if control and control.cadence else None) or self.cfg.cadence

    def open_due(self, now: datetime) -> list[Attestation]:
        """Open the attestation for the period that has just ended, for every owned control that
        has none yet. Idempotent across workers: the (control, period) key decides who opens it."""
        def go(tx: Any, notes: list[Notification]) -> list[Attestation]:
            owners = tx.owners()
            opened: list[Attestation] = []
            for control in self.register.controls():
                owner = owners.get(control.id)
                if owner is None:
                    continue
                cadence = self.cadence_of(control.id)
                period = schedule.attestable_period(now.date(), cadence)
                if tx.find(control.id, period.label) is not None:
                    continue
                item = Attestation(
                    id="att_" + uuid.uuid4().hex[:16], control_id=control.id, period=period.label,
                    period_start=period.start, period_end=period.end,
                    due=schedule.due_date(period, self.cfg), owner_id=owner,
                    maker_checker=self.cfg.maker_checker_applies(high_risk=control.high_risk),
                    opened_at=now.isoformat())
                if not tx.insert_attestation(item, at=now):
                    continue  # another worker opened it first
                tx.touch_schedule(control.id, cadence=cadence, period=period.label, due=item.due, at=now)
                tx.append_audit("attestation.opened", actor_id=SYSTEM_ACTOR, object_type="attestation",
                                object_id=item.id, at=now,
                                details={"control_id": control.id, "period": period.label,
                                         "due": item.due.isoformat(), "owner_id": owner,
                                         "maker_checker": item.maker_checker})
                opened.append(item)
            return opened
        return self._write(go)

    # ---- signing and review ---------------------------------------------------------------------

    def _locked(self, tx: Any, attestation_id: str, actor: Actor, now: datetime) -> Attestation:
        item = tx.get(attestation_id, for_update=True)
        if item is None:
            self._refuse("not_found", f"no attestation {attestation_id}", actor, "attestation",
                         attestation_id, now)
        return item

    def _links(self, item: Attestation, evidence_links: Sequence[str], actor: Actor,
               now: datetime) -> tuple[str, ...]:
        links = tuple(dict.fromkeys(s.strip() for s in evidence_links if s and s.strip()))
        known = {e.id for e in self.register.evidence(item.control_id)}
        bad = [s for s in links if s not in known and not _LINK.match(s)]
        if bad:
            self._refuse("bad_evidence_link", "evidence must be an evidence id of this control, an "
                         f"https:// link or a boss:// reference: {bad[0][:80]}", actor,
                         "attestation", item.id, now)
        return links

    def submit(self, attestation_id: str, *, statement: str, evidence_links: Sequence[str],
               signer: Actor, now: datetime, outcome: str = "effective") -> Attestation:
        def go(tx: Any, notes: list[Notification]) -> Attestation:
            item = self._locked(tx, attestation_id, signer, now)
            if outcome not in OUTCOMES:
                self._refuse("bad_outcome", "the outcome is effective or exception", signer,
                             "attestation", item.id, now)
            if item.status not in ("open", "returned"):
                self._refuse("not_open", f"this attestation is {item.status}", signer, "attestation",
                             item.id, now)
            if signer.id != item.owner_id:
                self._refuse("not_owner", "only the control owner signs its attestation", signer,
                             "attestation", item.id, now)
            text = (statement or "").strip()
            if not text:
                self._refuse("no_statement", "write the attestation statement", signer,
                             "attestation", item.id, now)
            if len(text) > 8000:
                self._refuse("statement_too_long", "keep the statement under 8000 characters",
                             signer, "attestation", item.id, now)
            links = self._links(item, evidence_links, signer, now)
            # An exception describes a failure: its statement is the record, evidence is optional.
            if outcome == "effective" and len(links) < self.cfg.min_evidence:
                self._refuse("needs_evidence", f"attach at least {self.cfg.min_evidence} evidence "
                             "link(s)", signer, "attestation", item.id, now)
            signed_at = now.isoformat()
            digest = payload_digest(control_id=item.control_id, period=item.period, statement=text,
                                    evidence_links=links, signer_id=signer.id, signed_at=signed_at,
                                    outcome=outcome)
            status = ("exception" if outcome == "exception"
                      else "pending_review" if item.maker_checker else "attested")
            item = replace(item, status=status, statement=text, evidence_links=links,
                           signer_id=signer.id, signed_at=signed_at, payload_sha256=digest,
                           checker_id=None, reviewed_at=None, review_note="", outcome=outcome,
                           exception_raised_by=signer.id if outcome == "exception" else None)
            tx.save(item, at=now)
            tx.append_audit("attestation.submitted", actor_id=signer.id, object_type="attestation",
                            object_id=item.id, at=now,
                            details={"control_id": item.control_id, "period": item.period,
                                     "status": status, "payload_sha256": digest,
                                     "evidence_links": list(links), "outcome": outcome})
            if outcome == "exception":
                to = tuple(self.directory.users_with_role(self.cfg.compliance_lead_role)) or (SYSTEM_ACTOR,)
                for rid in to:
                    self._queue(tx, notes, Notification(
                        rid, item.id, schedule.LEVEL_LEAD,
                        f"Control exception: {item.control_id} {item.period}",
                        f"{self.directory.display_name(item.owner_id)} attested that {item.control_id} "
                        f"did not operate as designed in {item.period}."), now)
                tx.append_audit("attestation.exception_raised", actor_id=item.owner_id,
                                object_type="attestation", object_id=item.id, at=now,
                                details={"control_id": item.control_id, "period": item.period,
                                         "recipients": list(to)})
            return item
        return self._write(go)

    def close_exception(self, attestation_id: str, *, closer: Actor, note: str,
                        evidence_links: Sequence[str], now: datetime) -> Attestation:
        """Close an exception once the control is fixed: a checker or the compliance lead who did
        not raise it, with a note and the evidence of the fix."""
        def go(tx: Any, notes: list[Notification]) -> Attestation:
            item = self._locked(tx, attestation_id, closer, now)
            if item.status != "exception":
                self._refuse("not_an_exception", f"this attestation is {item.status}", closer,
                             "attestation", item.id, now)
            if closer.id == item.exception_raised_by:
                self._refuse("self_closure", "the person who raised an exception cannot close it",
                             closer, "attestation", item.id, now)
            if not (closer.has(self.cfg.checker_role) or closer.has(self.cfg.compliance_lead_role)):
                self._refuse("not_checker", f"closing needs the {self.cfg.checker_role} or "
                             f"{self.cfg.compliance_lead_role} role", closer, "attestation", item.id, now)
            text = (note or "").strip()
            if not text:
                self._refuse("needs_reason", "say how the control was fixed", closer, "attestation",
                             item.id, now)
            links = self._links(item, evidence_links, closer, now)
            if len(links) < max(1, self.cfg.min_evidence):
                self._refuse("needs_evidence", "attach the evidence of the fix", closer,
                             "attestation", item.id, now)
            item = replace(item, status="attested", exception_closed_by=closer.id,
                           exception_closed_at=now.isoformat(), closure_note=text,
                           closure_evidence=links)
            tx.save(item, at=now)
            tx.append_audit("attestation.exception_closed", actor_id=closer.id,
                            object_type="attestation", object_id=item.id, at=now,
                            details={"control_id": item.control_id, "period": item.period,
                                     "raised_by": item.exception_raised_by, "note": text,
                                     "evidence_links": list(links)})
            return item
        return self._write(go)

    def review(self, attestation_id: str, *, checker: Actor, approve: bool, note: str,
               now: datetime) -> Attestation:
        def go(tx: Any, notes: list[Notification]) -> Attestation:
            item = self._locked(tx, attestation_id, checker, now)
            if item.status != "pending_review":
                self._refuse("not_pending", f"this attestation is {item.status}", checker,
                             "attestation", item.id, now)
            if checker.id == item.signer_id:
                self._refuse("four_eyes", "the signer cannot review their own attestation", checker,
                             "attestation", item.id, now)
            if not checker.has(self.cfg.checker_role):
                self._refuse("not_checker", f"reviewing needs the {self.cfg.checker_role} role",
                             checker, "attestation", item.id, now)
            text = (note or "").strip()
            if not approve and not text:
                self._refuse("needs_reason", "say why it goes back to the owner", checker,
                             "attestation", item.id, now)
            item = replace(item, status="attested" if approve else "returned", checker_id=checker.id,
                           reviewed_at=now.isoformat(), review_note=text)
            tx.save(item, at=now)
            tx.append_audit("attestation.approved" if approve else "attestation.returned",
                            actor_id=checker.id, object_type="attestation", object_id=item.id, at=now,
                            details={"control_id": item.control_id, "period": item.period,
                                     "signer_id": item.signer_id, "note": text,
                                     "payload_sha256": item.payload_sha256})
            return item
        return self._write(go)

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
        """One sweep. Which steps are due comes from the stored due date and stored level only,
        so any worker, after any restart, fires exactly the steps not yet taken. Each attestation
        is its own transaction: row-locked, re-read, each step claimed by its (id, level) key."""
        today = now.date()
        with self.store.tx() as tx:
            candidates = sorted(((a.due, a.id) for a in tx.all() if a.status != "attested"))
        sent: list[Notification] = []
        for _, attestation_id in candidates:
            sent.extend(self._write(lambda tx, notes, aid=attestation_id:
                                    self._escalate_one(tx, notes, aid, now, today)))
        return sent

    def _escalate_one(self, tx: Any, notes: list[Notification], attestation_id: str,
                      now: datetime, today: date) -> list[Notification]:
        item = tx.get(attestation_id, for_update=True)
        if item is None or item.status == "attested":
            return []
        target = schedule.escalation_level(item.due, today, self.cfg)
        level = item.escalation_level
        while level < target:
            level += 1
            to = self.recipients(item, level)
            if not tx.claim_escalation(item.id, level, at=now, recipients=to):
                continue  # already taken (by another worker, before a restart): never twice
            late = schedule.days_overdue(item.due, today)
            subject = (f"Attestation due: {item.control_id} {item.period}" if level == 1 else
                       f"Escalated (step {level}): {item.control_id} {item.period} is {late} "
                       "day(s) overdue")
            body = (f"Control {item.control_id} owned by {self.directory.display_name(item.owner_id)} "
                    f"was due {item.due.isoformat()} and is {item.status.replace('_', ' ')}.")
            for rid in to:
                self._queue(tx, notes, Notification(rid, item.id, level, subject, body), now)
            item = replace(item, escalation_level=level,
                           escalations=item.escalations + (Escalation(level, now.isoformat(), to),))
            event = tx.append_audit("attestation.escalated" if level > 1 else "attestation.notified",
                                    actor_id=SYSTEM_ACTOR, object_type="attestation", object_id=item.id,
                                    at=now, details={"level": level,
                                                     "level_name": schedule.LEVEL_NAMES[level],
                                                     "recipients": list(to), "days_overdue": late,
                                                     "status": item.status})
            tx.link_escalation_audit(item.id, level, event.seq)
        if level != item.escalation_level:
            item = replace(item, escalation_level=level)
        tx.save(item, at=now)
        return list(notes)

    # ---- reads ----------------------------------------------------------------------------------

    def _items(self) -> list[Attestation]:
        with self.store.tx() as tx:
            return tx.all()

    def get(self, attestation_id: str) -> Optional[Attestation]:
        with self.store.tx() as tx:
            return tx.get(attestation_id)

    def all(self) -> list[Attestation]:
        return sorted(self._items(), key=lambda a: (a.control_id, a.period_start))

    def history(self, control_id: str) -> list[Attestation]:
        return sorted((a for a in self._items() if a.control_id == control_id),
                      key=lambda a: a.period_start, reverse=True)

    def latest(self, control_id: str) -> Optional[Attestation]:
        items = self.history(control_id)
        return items[0] if items else None

    def inbox(self, actor: Actor) -> list[dict[str, Any]]:
        """What this person has to act on: attest (owner), review (checker), close an exception,
        or chase (escalated to them). One row per attestation, with the reason."""
        rows: list[dict[str, Any]] = []
        for item in sorted(self._items(), key=lambda a: (a.due, a.control_id)):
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
