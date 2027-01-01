"""Maker-checker decisions (SPEC §4.2, §4.3, §5.3).

A `Decision` is an immutable record: `propose` makes one, and `approve` / `return_decision` /
`reject` each return a NEW record (the stored row is replaced only by its successor, never edited).
Once final (approved, returned, rejected) it never changes again; a new proposal is a new Decision.

THE FOUR-EYES RULES (SPEC §5.3, not configurable, enforced here rather than in a prompt or a UI):
  1. the maker never approves their own decision;
  2. anyone who edited the case narrative counts as a maker;
  3. one person cannot approve two tiers of the same decision;
  4. an admin cannot approve anything;
  plus SPEC §6.4: an agent identity cannot propose, approve, return or reject (403 + auth.denied).

Status codes follow the spec: a four-eyes violation is 409 (AT-10), an agent or a missing role is
403 (AT-05), a failed guard is 409 with the reason (AT-13).

Every function takes an `AuditSink` and writes its event(s) in the same call as the change: there
is no decision without its audit trail.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime
from decimal import Decimal
from typing import Any, Mapping, Optional

from .audit import AuditSink, canonical, make_event, sha256_hex
from .limits import TIER_RANK, LimitsPolicy, approver_tier, chain_tier
from .model import (OUTCOMES, SANCTION_BLOCKED_OUTCOMES, SAR_OUTCOMES, Actor, Band, CaseFacts,
                    DecisionKind)

#: SPEC §9 `forms.case_checklist[]` pack defaults: {id: outcomes it is required for ("*" = all)}.
DEFAULT_CHECKLIST: dict[str, tuple[str, ...]] = {
    "evidence_attached": ("*",),
    "screening_dispositioned": ("*",),
    "kyc_reviewed": ("*",),
    "sar_fields_reviewed": ("sar_filed", "str_filed"),
}


#: Decisions only the MLRO may approve (SPEC §5.3 "mlro (always)").
MLRO_ONLY = frozenset({DecisionKind.SAR_FILING, DecisionKind.SAR_WITHDRAW, DecisionKind.REOPEN})


class DecisionError(Exception):
    """A refused decision action. `code` is stable, `status` the HTTP answer, the message safe."""

    status = 409

    def __init__(self, code: str, message: str, *, allowed: tuple[str, ...] = ()):
        super().__init__(message)
        self.code = code
        self.message = message
        self.allowed = allowed


class Forbidden(DecisionError):
    status = 403


class FourEyesViolation(DecisionError):
    status = 409


class GuardFailed(DecisionError):
    status = 409


@dataclass(frozen=True)
class Approval:
    approver_id: str
    tier: str
    verdict: str                    # approve | return | reject
    comment: Optional[str]
    at: datetime
    within_limit: bool = True


@dataclass(frozen=True)
class Decision:
    decision_id: str
    kind: DecisionKind
    target_type: str                # case | alert
    target_id: str
    tenant_id: str
    proposed_outcome: Optional[str]
    reason_code: str
    maker_id: str
    makers: frozenset[str]          # the maker plus every narrative editor (rule 2)
    made_at: datetime
    chain: tuple[str, ...]          # the approver chain, tiers satisfied in order (limits.py)
    limit_rule: str
    band: Band
    exposure: Decimal
    snapshot_hash: str              # what the checker is shown; a changed case is a stale decision
    approvals: tuple[Approval, ...] = ()
    satisfied: tuple[str, ...] = ()  # the tiers of `chain` approved so far
    state: str = "proposed"         # proposed | approved | returned | rejected
    next_state: Optional[str] = None
    final_at: Optional[datetime] = None
    meta: Mapping[str, Any] = field(default_factory=dict)

    @property
    def is_final(self) -> bool:
        return self.state != "proposed"

    @property
    def approvers(self) -> frozenset[str]:
        return frozenset(a.approver_id for a in self.approvals)

    @property
    def required_tier(self) -> str:
        return chain_tier(self.chain)

    def pending_tier(self) -> str:
        """The tier the next approval must satisfy ('none' when nothing is due)."""
        if len(self.satisfied) >= len(self.chain):
            return "none"
        return self.chain[len(self.satisfied)]

    def as_record(self) -> dict[str, Any]:
        """The decision record as the evidence pack and the API show it."""
        return {
            "decision_id": self.decision_id, "kind": self.kind.value,
            "target": {"type": self.target_type, "id": self.target_id},
            "proposed_outcome": self.proposed_outcome, "reason_code": self.reason_code,
            "maker_id": self.maker_id, "makers": sorted(self.makers),
            "made_at": self.made_at.isoformat(), "required_tier": self.required_tier,
            "chain": list(self.chain), "satisfied": list(self.satisfied),
            "limit_rule": self.limit_rule, "band": self.band.value, "exposure": str(self.exposure),
            "snapshot_hash": self.snapshot_hash, "state": self.state,
            "next_state": self.next_state, "tenant_id": self.tenant_id,
            "final_at": self.final_at.isoformat() if self.final_at else None,
            "approvals": [{"approver_id": a.approver_id, "tier": a.tier, "verdict": a.verdict,
                           "comment": a.comment, "at": a.at.isoformat(),
                           "within_limit": a.within_limit} for a in self.approvals],
        }


    @classmethod
    def from_record(cls, rec: Mapping[str, Any]) -> "Decision":
        """The inverse of `as_record` (a stored record read back)."""
        ts = datetime.fromisoformat
        return cls(
            decision_id=rec["decision_id"], kind=DecisionKind(rec["kind"]),
            target_type=rec["target"]["type"], target_id=rec["target"]["id"],
            tenant_id=rec.get("tenant_id", ""), proposed_outcome=rec["proposed_outcome"],
            reason_code=rec["reason_code"], maker_id=rec["maker_id"],
            makers=frozenset(rec["makers"]), made_at=ts(rec["made_at"]),
            chain=tuple(rec["chain"]), limit_rule=rec["limit_rule"], band=Band(rec["band"]),
            exposure=Decimal(rec["exposure"]), snapshot_hash=rec["snapshot_hash"],
            approvals=tuple(Approval(a["approver_id"], a["tier"], a["verdict"], a["comment"],
                                     ts(a["at"]), a["within_limit"]) for a in rec["approvals"]),
            satisfied=tuple(rec["satisfied"]), state=rec["state"],
            next_state=rec.get("next_state"),
            final_at=ts(rec["final_at"]) if rec.get("final_at") else None)


# ---- refusals that write their own audit event ---------------------------------------------------

def _deny(sink: AuditSink, actor: Actor, *, tenant: str, action: str, object_type: str,
          object_id: str, at: datetime, code: str, message: str) -> Forbidden:
    sink.emit(make_event("auth.denied", actor=actor, role=None, tenant=tenant,
                         object_type=object_type, object_id=object_id, at=at,
                         after={"attempted": action, "code": code}))
    return Forbidden(code, message)


def _refuse_agent(sink: AuditSink, actor: Actor, *, tenant: str, action: str, object_type: str,
                  object_id: str, at: datetime) -> None:
    if actor.is_agent:
        raise _deny(sink, actor, tenant=tenant, action=action, object_type=object_type,
                    object_id=object_id, at=at, code="agent_cannot_decide",
                    message="An agent identity cannot make this transition: a person decides.")


def _role_of(actor: Actor, *candidates: str) -> Optional[str]:
    return next((r for r in candidates if actor.has(r)), None)


# ---- the snapshot the checker sees ---------------------------------------------------------------

def snapshot_hash(facts: CaseFacts, *, outcome: Optional[str], reason_code: str) -> str:
    """A hash over what the approver decides on: the outcome, the reason, the exposure and band,
    the narrative version and body, and every screening disposition. An approval against a
    different snapshot is refused (the case changed after it was proposed)."""
    narrative = facts.narrative
    return sha256_hex(canonical({
        "case_id": facts.case_id, "outcome": outcome, "reason_code": reason_code,
        "exposure": facts.exposure_amount, "band": facts.risk_band,
        "narrative": None if narrative is None else {
            "version": narrative.version, "body_sha256": sha256_hex(narrative.body.encode("utf-8"))},
        "hits": sorted((h.hit_id, h.disposition) for h in facts.screening_hits),
        "checklist": dict(facts.checklist),
    }))


def _alert_snapshot(alert_id: str, band: Band, exposure: Decimal, reason_code: str,
                    note_sha256: str) -> str:
    return sha256_hex(canonical({"alert_id": alert_id, "band": band, "exposure": exposure,
                                 "reason_code": reason_code, "note_sha256": note_sha256}))


# ---- propose (the maker) -------------------------------------------------------------------------

def _case_guards(facts: CaseFacts, outcome: str, reason_code: str,
                 checklist: Mapping[str, tuple[str, ...]]) -> None:
    if facts.state != "investigating":
        raise GuardFailed("invalid_state", f"A case in {facts.state!r} cannot be proposed; "
                          "it must be investigating.", allowed=("investigating",))
    if outcome not in OUTCOMES:
        raise GuardFailed("unknown_outcome", f"{outcome!r} is not a case outcome.", allowed=OUTCOMES)
    if not reason_code:
        raise GuardFailed("reason_required", "A reason code is required.")
    unreviewed = facts.unreviewed_hits
    if unreviewed:
        n = len(unreviewed)
        raise GuardFailed("hits_undispositioned",
                          f"{n} screening hit{'s' if n != 1 else ''} need{'s' if n == 1 else ''} "
                          "a disposition")
    if facts.sanctions_true_match and outcome in SANCTION_BLOCKED_OUTCOMES:
        raise GuardFailed("sanctions_true_match",
                          "A sanctions true match blocks this outcome: only escalate, SAR/STR or "
                          "exit relationship are allowed.",
                          allowed=("escalate", "sar_filed", "str_filed", "exit_relationship"))
    narrative = facts.narrative
    if narrative is None or not narrative.body.strip():
        raise GuardFailed("narrative_required", "A narrative is required to propose a decision.")
    if narrative.unsupported_sentences:
        raise GuardFailed("narrative_unsupported",
                          f"The narrative has {narrative.unsupported_sentences} unsupported "
                          "sentence(s): rewrite or delete them first.")
    if narrative.produced_by.startswith("agent:") and not narrative.editors \
            and not narrative.accepted_by:
        raise GuardFailed("narrative_not_reviewed",
                          "The narrative is an AI draft, not reviewed: edit or accept it first.")
    missing = [item for item, outcomes in checklist.items()
               if ("*" in outcomes or outcome in outcomes) and not facts.checklist.get(item)]
    if missing:
        raise GuardFailed("checklist_incomplete", "Checklist items are not complete: "
                          + ", ".join(sorted(missing)))


def propose_case_outcome(facts: CaseFacts, *, maker: Actor, outcome: str, reason_code: str,
                         at: datetime, policy: LimitsPolicy, sink: AuditSink,
                         checklist: Optional[Mapping[str, tuple[str, ...]]] = None,
                         decision_id: Optional[str] = None) -> Decision:
    """The investigator proposes an outcome: the case goes to `pending_approval` (★m)."""
    _refuse_agent(sink, maker, tenant=facts.tenant_id, action="propose", object_type="case",
                  object_id=facts.case_id, at=at)
    role = _role_of(maker, "investigator", "mlro")
    if role is None or maker.has("admin"):
        raise _deny(sink, maker, tenant=facts.tenant_id, action="propose", object_type="case",
                    object_id=facts.case_id, at=at, code="not_a_maker",
                    message="Only an investigator (or the MLRO) can propose a case decision.")
    _case_guards(facts, outcome, reason_code, DEFAULT_CHECKLIST if checklist is None else checklist)
    chain, rule = policy.chain_for(DecisionKind.CASE_OUTCOME, facts.risk_band,
                                   exposure=facts.exposure_amount, outcome=outcome)
    tier = chain_tier(chain)
    editors = facts.narrative.editors if facts.narrative else frozenset()
    decision = Decision(
        decision_id=decision_id or f"DEC-{uuid.uuid4().hex[:12]}", kind=DecisionKind.CASE_OUTCOME,
        target_type="case", target_id=facts.case_id, tenant_id=facts.tenant_id,
        proposed_outcome=outcome, reason_code=reason_code, maker_id=maker.id,
        makers=frozenset({maker.id}) | editors, made_at=at, chain=chain, limit_rule=rule,
        band=facts.risk_band, exposure=facts.exposure_amount,
        snapshot_hash=snapshot_hash(facts, outcome=outcome, reason_code=reason_code))
    sink.emit(make_event("decision.proposed", actor=maker, role=role, tenant=facts.tenant_id,
                         object_type="decision", object_id=decision.decision_id, at=at,
                         after={"case_id": facts.case_id, "kind": decision.kind.value,
                                "required_tier": tier, "state": "proposed",
                                "outcome": outcome, "reason_code": reason_code, "rule": rule}))
    sink.emit(make_event("case.state_changed", actor=maker, role=role, tenant=facts.tenant_id,
                         object_type="case", object_id=facts.case_id, at=at,
                         before={"state": facts.state},
                         after={"case_id": facts.case_id, "state": "pending_approval",
                                "decision_id": decision.decision_id}))
    return decision


def propose_fp_close(*, alert_id: str, tenant_id: str, band: Band, exposure: Decimal,
                     reason_code: str, note: str, maker: Actor, at: datetime,
                     policy: LimitsPolicy, sink: AuditSink,
                     decision_id: Optional[str] = None) -> Decision:
    """An analyst closes an alert as false positive. With no checker required (by band) the
    decision is final at once (`closed_fp`, ★: agents refused); else `pending_fp_approval`."""
    _refuse_agent(sink, maker, tenant=tenant_id, action="close_fp", object_type="alert",
                  object_id=alert_id, at=at)
    allowed = policy.fp_maker_roles.get(band.value, ["analyst", "investigator"])
    role = _role_of(maker, *allowed)
    if role is None or maker.has("admin"):
        raise _deny(sink, maker, tenant=tenant_id, action="close_fp", object_type="alert",
                    object_id=alert_id, at=at, code="not_a_maker",
                    message=f"A {band.value}-band FP close must be made by: {', '.join(allowed)}.")
    if not reason_code or not (note or "").strip():
        raise GuardFailed("reason_required", "A reason code and a note are required.")
    chain, rule = policy.chain_for(DecisionKind.FP_CLOSE, band)
    tier = chain_tier(chain)
    decision = Decision(
        decision_id=decision_id or f"DEC-{uuid.uuid4().hex[:12]}", kind=DecisionKind.FP_CLOSE,
        target_type="alert", target_id=alert_id, tenant_id=tenant_id,
        proposed_outcome="false_positive", reason_code=reason_code, maker_id=maker.id,
        makers=frozenset({maker.id}), made_at=at, chain=chain, limit_rule=rule, band=band,
        exposure=exposure,
        snapshot_hash=_alert_snapshot(alert_id, band, exposure, reason_code,
                                      sha256_hex(note.encode("utf-8"))))
    after = {"alert_id": alert_id, "decision_id": decision.decision_id, "required_tier": tier,
             "reason_code": reason_code, "rule": rule}
    if tier == "none":
        decision = replace(decision, state="approved", next_state="closed_fp", final_at=at)
        sink.emit(make_event("alert.closed", actor=maker, role=role, tenant=tenant_id,
                             object_type="alert", object_id=alert_id, at=at,
                             before={"state": "in_triage"},
                             after={**after, "state": "closed_fp", "checker": "not required"}))
        return decision
    sink.emit(make_event("alert.fp_proposed", actor=maker, role=role, tenant=tenant_id,
                         object_type="alert", object_id=alert_id, at=at,
                         before={"state": "in_triage"},
                         after={**after, "state": "pending_fp_approval"}))
    return decision


def propose(kind: DecisionKind, *, target_type: str, target_id: str, tenant_id: str, band: Band,
            exposure: Decimal, reason_code: str, reason: str, maker: Actor, at: datetime,
            policy: LimitsPolicy, sink: AuditSink, outcome: Optional[str] = None,
            maker_roles: tuple[str, ...] = ("investigator", "mlro", "checker"),
            snapshot: Optional[Mapping[str, Any]] = None,
            decision_id: Optional[str] = None) -> Decision:
    """The other maker-checker'd actions: a risk-rating change, a SAR withdrawal, a reopen.
    Reopen and withdraw are MLRO actions that still need a SECOND approver (another MLRO) by
    the matrix; the maker is never the checker."""
    _refuse_agent(sink, maker, tenant=tenant_id, action=kind.value, object_type=target_type,
                  object_id=target_id, at=at)
    role = _role_of(maker, *maker_roles)
    if role is None or maker.has("admin"):
        raise _deny(sink, maker, tenant=tenant_id, action=kind.value, object_type=target_type,
                    object_id=target_id, at=at, code="not_a_maker",
                    message=f"Only {', '.join(maker_roles)} can propose {kind.value}.")
    if not reason_code or not (reason or "").strip():
        raise GuardFailed("reason_required", "A reason is required.")
    chain, rule = policy.chain_for(kind, band, exposure=exposure, outcome=outcome)
    tier = chain_tier(chain)
    decision = Decision(
        decision_id=decision_id or f"DEC-{uuid.uuid4().hex[:12]}", kind=kind,
        target_type=target_type, target_id=target_id, tenant_id=tenant_id,
        proposed_outcome=outcome, reason_code=reason_code, maker_id=maker.id,
        makers=frozenset({maker.id}), made_at=at, chain=chain, limit_rule=rule, band=band,
        exposure=exposure, snapshot_hash=sha256_hex(canonical(
            {"target": target_id, "kind": kind, "reason_code": reason_code,
             "outcome": outcome, "snapshot": snapshot or {}})))
    sink.emit(make_event("decision.proposed", actor=maker, role=role, tenant=tenant_id,
                         object_type="decision", object_id=decision.decision_id, at=at,
                         after={f"{target_type}_id": target_id, "kind": kind.value,
                                "required_tier": tier, "state": "proposed", "rule": rule},
                         reason=reason))
    return decision


# ---- the checker ---------------------------------------------------------------------------------

def _next_state(decision: Decision) -> str:
    if decision.kind is DecisionKind.FP_CLOSE:
        return "closed_fp"
    if decision.kind is DecisionKind.CASE_OUTCOME:
        return "sar_drafting" if decision.proposed_outcome in SAR_OUTCOMES else "closed"
    if decision.kind is DecisionKind.REOPEN:
        return "in_triage" if decision.target_type == "alert" else "investigating"
    if decision.kind is DecisionKind.SAR_WITHDRAW:
        return "closed"
    return "applied"   # risk_rating_change: case-core writes the rating back (core-banking mock)


def _check_approver(decision: Decision, approver: Actor, *, action: str, at: datetime,
                    sink: AuditSink, facts: Optional[CaseFacts]) -> str:
    """The four-eyes rules, in order. Returns the approver's tier."""
    tenant = decision.tenant_id
    _refuse_agent(sink, approver, tenant=tenant, action=action, object_type="decision",
                  object_id=decision.decision_id, at=at)
    if approver.has("admin"):
        raise _deny(sink, approver, tenant=tenant, action=action, object_type="decision",
                    object_id=decision.decision_id, at=at, code="admin_cannot_approve",
                    message="An admin cannot approve, return or reject a decision "
                            "(segregation of duties).")
    if decision.is_final:
        raise DecisionError("decision_final", f"This decision is already {decision.state}; "
                            "a new proposal is a new decision.")
    makers = set(decision.makers)
    if facts is not None and facts.narrative is not None:
        makers |= set(facts.narrative.editors)
    if approver.id == decision.maker_id:
        raise FourEyesViolation("maker_cannot_approve", "You are the maker: a maker can never "
                                "approve, return or reject their own decision.")
    if approver.id in makers:
        raise FourEyesViolation("narrative_editor_is_maker", "You edited the case narrative, so "
                                "you count as a maker and cannot approve this decision.")
    if approver.id in decision.approvers:
        raise FourEyesViolation("one_tier_per_person", "You already approved a tier of this "
                                "decision: one person cannot approve two tiers.")
    mlro_only = decision.kind in MLRO_ONLY
    held = approver_tier(approver)
    if held == "none" or (mlro_only and held != "mlro"):
        raise _deny(sink, approver, tenant=tenant, action=action, object_type="decision",
                    object_id=decision.decision_id, at=at, code="not_an_approver",
                    message="Only the MLRO can act on this decision." if mlro_only
                    else "Only a checker or the MLRO can act on this decision.")
    if facts is not None and decision.target_type == "case":
        current = snapshot_hash(facts, outcome=decision.proposed_outcome,
                                reason_code=decision.reason_code)
        if current != decision.snapshot_hash:
            raise GuardFailed("stale_decision", "The case changed after this decision was "
                              "proposed: return it so the maker can propose again.")
    return held


def approve(decision: Decision, *, approver: Actor, at: datetime, policy: LimitsPolicy,
            sink: AuditSink, comment: Optional[str] = None,
            facts: Optional[CaseFacts] = None) -> Decision:
    """One approval against the chain (the same routing as case-core's state machine).

    The due tier is the next unsatisfied tier of the chain. An approver at or above it AND within
    their personal limit satisfies it. An approver at or above it but over their limit "approves
    and routes": the due tier is raised to the next one (checker → mlro; an over-limit MLRO needs
    another MLRO). An approver below it is recorded as a review and the decision routes on.
    Every approval is recorded, so that person can never approve another tier (rule 3). Final
    when every tier of the chain is satisfied; until then `decision.routed_next_tier`."""
    tier = _check_approver(decision, approver, action="approve", at=at, sink=sink, facts=facts)
    if not decision.chain:
        raise DecisionError("no_approval_needed", "This decision needs no checker.")
    chain, done = list(decision.chain), list(decision.satisfied)
    due = chain[len(done)]
    limit = policy.personal_limit(approver)
    within = limit is None or decision.exposure <= limit
    if TIER_RANK[tier] >= TIER_RANK[due] and within:
        done.append(due)
        satisfied = due
    elif TIER_RANK[tier] >= TIER_RANK[due]:
        chain[len(done)] = "mlro"
        satisfied = None
    else:
        satisfied = None
    record = Approval(approver_id=approver.id, tier=tier, verdict="approve", comment=comment,
                      at=at, within_limit=within)
    updated = replace(decision, approvals=decision.approvals + (record,), chain=tuple(chain),
                      satisfied=tuple(done))
    event_after = {"decision_id": decision.decision_id, "kind": decision.kind.value, "tier": tier,
                   "required_tier": updated.required_tier, "verdict": "approve",
                   f"{decision.target_type}_id": decision.target_id}
    if len(done) < len(chain):
        why = ("above your personal limit" if not within
               else f"you satisfied the {satisfied} tier" if satisfied
               else f"needs the {due} tier")
        sink.emit(make_event("decision.routed_next_tier", actor=approver, role=tier,
                             tenant=decision.tenant_id, object_type="decision",
                             object_id=decision.decision_id, at=at,
                             after={**event_after, "state": "proposed",
                                    "next_tier": chain[len(done)], "why": why}))
        return updated
    updated = replace(updated, state="approved", final_at=at, next_state=_next_state(decision))
    sink.emit(make_event("decision.approved", actor=approver, role=tier, tenant=decision.tenant_id,
                         object_type="decision", object_id=decision.decision_id, at=at,
                         after={**event_after, "state": "approved",
                                "to_state": updated.next_state}, reason=comment))
    if decision.kind is DecisionKind.FP_CLOSE:
        sink.emit(make_event("alert.fp_approved", actor=approver, role=tier,
                             tenant=decision.tenant_id, object_type="alert",
                             object_id=decision.target_id, at=at,
                             before={"state": "pending_fp_approval"},
                             after={"alert_id": decision.target_id, "state": "closed_fp",
                                    "decision_id": decision.decision_id}))
    elif decision.target_type == "case":
        sink.emit(make_event("case.state_changed", actor=approver, role=tier,
                             tenant=decision.tenant_id, object_type="case",
                             object_id=decision.target_id, at=at,
                             before={"state": "pending_approval"},
                             after={"case_id": decision.target_id, "state": updated.next_state,
                                    "decision_id": decision.decision_id}))
    return updated


def _finish_against(decision: Decision, verdict: str, *, approver: Actor, at: datetime,
                    comment: str, sink: AuditSink, facts: Optional[CaseFacts]) -> Decision:
    if not (comment or "").strip():
        raise GuardFailed("comment_required", f"A comment is required to {verdict} a decision.")
    tier = _check_approver(decision, approver, action=verdict, at=at, sink=sink, facts=None)
    state = "returned" if verdict == "return" else "rejected"
    back = "in_triage" if decision.kind is DecisionKind.FP_CLOSE else "investigating"
    record = Approval(approver_id=approver.id, tier=tier, verdict=verdict, comment=comment, at=at)
    updated = replace(decision, approvals=decision.approvals + (record,), state=state,
                      final_at=at, next_state=back)
    sink.emit(make_event(f"decision.{state}", actor=approver, role=tier, tenant=decision.tenant_id,
                         object_type="decision", object_id=decision.decision_id, at=at,
                         after={"decision_id": decision.decision_id, "kind": decision.kind.value,
                                "tier": tier, "verdict": verdict, "state": state,
                                f"{decision.target_type}_id": decision.target_id,
                                "outcome_cleared": verdict == "reject"}, reason=comment))
    if decision.kind is DecisionKind.FP_CLOSE:
        sink.emit(make_event("alert.fp_returned", actor=approver, role=tier,
                             tenant=decision.tenant_id, object_type="alert",
                             object_id=decision.target_id, at=at,
                             before={"state": "pending_fp_approval"},
                             after={"alert_id": decision.target_id, "state": back}, reason=comment))
    elif decision.target_type == "case":
        sink.emit(make_event("case.state_changed", actor=approver, role=tier,
                             tenant=decision.tenant_id, object_type="case",
                             object_id=decision.target_id, at=at,
                             before={"state": "pending_approval"},
                             after={"case_id": decision.target_id, "state": back,
                                    "decision_id": decision.decision_id}))
    return updated


def return_decision(decision: Decision, *, approver: Actor, at: datetime, comment: str,
                    sink: AuditSink, facts: Optional[CaseFacts] = None) -> Decision:
    return _finish_against(decision, "return", approver=approver, at=at, comment=comment,
                           sink=sink, facts=facts)


def reject(decision: Decision, *, approver: Actor, at: datetime, comment: str,
           sink: AuditSink, facts: Optional[CaseFacts] = None) -> Decision:
    """Rejected: the case goes back to investigating with the outcome cleared."""
    return _finish_against(decision, "reject", approver=approver, at=at, comment=comment,
                           sink=sink, facts=facts)


def can_approve(decision: Decision, approver: Actor, *,
                facts: Optional[CaseFacts] = None) -> tuple[bool, Optional[str]]:
    """For the UI: (enabled, why not). The Approve button is disabled with this text (AT-10)."""
    if approver.is_agent:
        return False, "Agents cannot approve"
    if approver.has("admin"):
        return False, "Admins cannot approve"
    if decision.is_final:
        return False, f"Decision is {decision.state}"
    editors = set(decision.makers) | (set(facts.narrative.editors)
                                      if facts is not None and facts.narrative else set())
    if approver.id == decision.maker_id:
        return False, "You are the maker"
    if approver.id in editors:
        return False, "You edited the narrative (you count as a maker)"
    if approver.id in decision.approvers:
        return False, "You already approved a tier of this decision"
    if approver_tier(approver) == "none":
        return False, "You are not an approver"
    return True, None


# ---- escalate (not maker-checker'd, but audited) -------------------------------------------------

def escalate(facts: CaseFacts, *, actor: Actor, reason: str, at: datetime,
             sink: AuditSink) -> str:
    """investigating → escalated (owner = the MLRO queue). Starts the SAR deadline clock
    (detection = the decision to escalate). Returns the new state; case-core applies it."""
    _refuse_agent(sink, actor, tenant=facts.tenant_id, action="escalate", object_type="case",
                  object_id=facts.case_id, at=at)
    if not actor.has("investigator") or actor.has("admin"):
        raise _deny(sink, actor, tenant=facts.tenant_id, action="escalate", object_type="case",
                    object_id=facts.case_id, at=at, code="not_an_investigator",
                    message="Only an investigator can escalate a case.")
    if facts.state != "investigating":
        raise GuardFailed("invalid_state", f"A case in {facts.state!r} cannot be escalated.",
                          allowed=("investigating",))
    if not (reason or "").strip():
        raise GuardFailed("reason_required", "A reason is required to escalate.")
    sink.emit(make_event("case.escalated", actor=actor, role="investigator",
                         tenant=facts.tenant_id, object_type="case", object_id=facts.case_id,
                         at=at, before={"state": facts.state},
                         after={"case_id": facts.case_id, "state": "escalated",
                                "owner": "queue:mlro", "detected_at": at}, reason=reason))
    return "escalated"
