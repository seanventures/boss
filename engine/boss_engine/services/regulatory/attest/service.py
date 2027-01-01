"""The attestation service: record, due/overdue computation, escalation sweep."""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any, Callable, Iterable, Optional

from .models import (
    Attestation, AttestationError, ControlRef, Escalation, EscalationPolicy, Outcome,
    SelfClosureRefused,
)
from .ports import ApprovalSink, AuditSink, Notifier, TaskSink
from .schedule import due_at, period_for, periods_between

EVENT_RECORDED = "regulatory.attestation.recorded"
EVENT_EXCEPTION = "regulatory.attestation.exception"
EVENT_CLOSED = "regulatory.attestation.exception_closed"
EVENT_ESCALATED = "regulatory.attestation.escalated"
SYSTEM_ACTOR = "system:regulatory-attestation"


@dataclass(frozen=True)
class DueItem:
    control_id: str
    period: str
    due: date
    days_overdue: int     # <= 0 means not yet due
    status: str           # "pending" | "overdue"
    owner: str


class AttestationService:
    def __init__(self, *, store: Any, controls: Callable[[], Iterable[ControlRef]],
                 notifier: Notifier, audit: AuditSink, tasks: Optional[TaskSink] = None,
                 approvals: Optional[ApprovalSink] = None,
                 policy: EscalationPolicy = EscalationPolicy(),
                 clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                 first_period_start: Optional[date] = None) -> None:
        self.store, self._controls, self.notifier, self.audit = store, controls, notifier, audit
        self.tasks, self.approvals, self.policy, self.clock = tasks, approvals, policy, clock
        self.first_period_start = first_period_start

    # ---- recording -------------------------------------------------------------------------
    def attest(self, *, control_id: str, period: str, attester: str, statement: str,
               outcome: Outcome | str, evidence_refs: Iterable[str] = (),
               closes: Optional[str] = None) -> Attestation:
        outcome = Outcome(outcome)
        control = self._control(control_id)
        if not statement.strip():
            raise AttestationError("statement_required", "a statement is required")
        if outcome is Outcome.ATTESTED and not list(evidence_refs):
            raise AttestationError("evidence_required", "an attestation cites at least one evidence ref")
        if closes is not None:
            original = self.store.get(closes)
            if original is None or original.control_id != control_id:
                raise AttestationError("unknown_exception", "no such exception for this control")
            if original.outcome is not Outcome.EXCEPTION:
                raise AttestationError("not_an_exception", "only an exception can be closed")
            if original.attester == attester:
                raise SelfClosureRefused()
            if outcome is not Outcome.ATTESTED:
                raise AttestationError("closure_must_attest", "a closure is an attested outcome")
            if any(a.closes == closes for a in self.store.for_control(control_id)):
                raise AttestationError("already_closed", "this exception is already closed")
        if (outcome is Outcome.ATTESTED and closes is None
                and self._satisfied(control_id, period)):
            raise AttestationError("duplicate", "this period is already attested")
        rec = Attestation(id="att-" + uuid.uuid4().hex[:12], control_id=control_id, period=period,
                          attester=attester, statement=statement.strip(), outcome=outcome,
                          evidence_refs=tuple(evidence_refs), attested_at=self.clock(),
                          closes=closes)
        self.store.add(rec)
        event = (EVENT_CLOSED if closes else EVENT_EXCEPTION if outcome is Outcome.EXCEPTION
                 else EVENT_RECORDED)
        self.audit.record(event, actor=attester, target_type="control", target_id=control_id,
                          details={"attestation_id": rec.id, "period": period,
                                   "outcome": str(outcome), "evidence_count": len(rec.evidence_refs),
                                   "closes": closes})
        if outcome is Outcome.EXCEPTION:
            self._raise_exception(rec, control)
        return rec

    def _raise_exception(self, rec: Attestation, control: ControlRef) -> None:
        key = f"attest-exception:{rec.id}"
        if self.tasks is not None:
            self.tasks.open_task(key=key, title=f"Resolve attestation exception on {control.control_id}",
                                 assignee=control.owner,
                                 details={"control_id": control.control_id, "period": rec.period,
                                          "attestation_id": rec.id})
        if control.head_role:
            self.notifier.notify(recipient=control.head_role, dedupe_key=key, urgency="high",
                                 subject=f"Attestation exception: {control.control_id} {rec.period}",
                                 body=f"{rec.attester} attested an exception: {rec.statement}")

    # ---- due and overdue ---------------------------------------------------------------------
    def _control(self, control_id: str) -> ControlRef:
        for c in self._controls():
            if c.control_id == control_id:
                return c
        raise AttestationError("unknown_control", f"unknown control {control_id}")

    def _satisfied(self, control_id: str, period: str) -> bool:
        """Satisfied = an attested outcome and no exception left open for the period."""
        rows = [a for a in self.store.for_control(control_id) if a.period == period]
        closed = {a.closes for a in rows if a.closes}
        open_exc = any(r.outcome is Outcome.EXCEPTION and r.id not in closed for r in rows)
        return not open_exc and any(r.outcome is Outcome.ATTESTED for r in rows)

    def due_items(self, now: Optional[datetime] = None, *, include_pending: bool = True
                  ) -> list[DueItem]:
        today = (now or self.clock()).date()
        out: list[DueItem] = []
        for c in self._controls():
            start = self.first_period_start or period_for(c.frequency, today).start
            for p in periods_between(c.frequency, start, today):
                if p.end >= today:     # an unfinished period is not yet attestable
                    continue
                if self._satisfied(c.control_id, p.key):
                    continue
                due = due_at(p, self.policy.grace_days)
                overdue = (today - due).days
                status = "overdue" if overdue > 0 else "pending"
                if status == "pending" and not include_pending:
                    continue
                out.append(DueItem(c.control_id, p.key, due, overdue, status, c.owner))
        return sorted(out, key=lambda d: (d.due, d.control_id))

    def overdue(self, now: Optional[datetime] = None) -> list[DueItem]:
        return self.due_items(now, include_pending=False)

    # ---- escalation -----------------------------------------------------------------------
    def sweep(self, now: Optional[datetime] = None) -> list[Escalation]:
        """Tell owner, then manager role, then compliance head, by days overdue.

        Each (control, period, level) is told once; a higher level also keeps the lower ones
        on record, so a late sweep cannot skip the chain."""
        fired: list[Escalation] = []
        controls = {c.control_id: c for c in self._controls()}
        for item in self.overdue(now):
            control = controls[item.control_id]
            top = self.policy.level_for(item.days_overdue)
            if top is None:
                continue
            for level in range(top + 1):
                recipient = (control.owner, control.manager_role, control.head_role)[level]
                if not recipient:
                    continue
                esc = Escalation(item.control_id, item.period, level, recipient,
                                 item.days_overdue, item.due)
                if not self.store.mark_escalated(esc.dedupe_key):
                    continue
                self.notifier.notify(
                    recipient=recipient, dedupe_key=esc.dedupe_key,
                    urgency="high" if level else "normal",
                    subject=f"Attestation overdue ({item.days_overdue}d): {item.control_id} {item.period}",
                    body=f"Control {item.control_id} owned by {control.owner} was due {item.due}; "
                         f"escalation level {level}.")
                self.audit.record(EVENT_ESCALATED, actor=SYSTEM_ACTOR, target_type="control",
                                  target_id=item.control_id,
                                  details={"period": item.period, "level": level,
                                           "recipient": recipient, "days_overdue": item.days_overdue})
                if level == 2 and self.tasks is not None:
                    self.tasks.open_task(key=esc.dedupe_key, assignee=recipient,
                                         title=f"Overdue attestation: {item.control_id} {item.period}",
                                         details={"control_id": item.control_id, "period": item.period})
                fired.append(esc)
        return fired
