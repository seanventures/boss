"""case-decisions wired into case-core's `CaseCore` (app/api/case_mgmt/service.py).

case-core's state machine is the ONE door for every transition and writes each transition's
audit event; this stream plugs into the extension points it offers (docs/case-core.md,
"Extending it") and never adds a second door:

  core.policy = LimitsPolicy            the approval routing over `limits.*` (required_chain,
                                        personal_limit), validated so no overlay weakens it
  core.on_transition(hook)              the immutable Decision record, the SAR draft and its
                                        lifecycle, and the evidence pack at every closure
  core.case_machine.add_guard(...)      mark_ready needs every required SAR field; record_filing
                                        needs the filing file exported; withdraw needs a second
                                        approver when `rules.sar_withdraw_requires_checker`
  core.store.append_audit (wrapped)     every sealed case event mirrored into the BOSS security
                                        log (Phase 1 audit export, #667), when a mirror is given

DEFENCE IN DEPTH: the hook re-checks the four-eyes invariants on the Decision record after every
approval (the approver is not a maker or narrative editor, not an admin or agent, and has not
approved another tier). The state machine already enforces them; a disagreement means a bug, and
the hook raises inside the transaction, so the approval does not commit.

Records this stream owns (Decision, SarReport, EvidencePack) are kept through the store's
`remember`/`recall` (tenant-scoped JSON) and the evidence zips in the store's content-addressed
blobs (shared by every worker); dedicated tables are a follow-up migration once the record shapes
settle.
"""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, Callable, Iterable, Mapping, Optional

from . import decisions as dec_mod
from . import evidence as ev_mod
from . import sar as sar_mod
from .audit import CaseAuditEvent, _norm, canonical, sha256_hex
from .limits import LimitsPolicy
from .model import (Actor, ActorKind, Attachment, Band, CaseFacts, DecisionKind, Narrative, Note,
                    ScreeningHit, StateChange, Transaction)

SCOPE_DECISION = "case_decisions.decision"
SCOPE_SAR = "case_decisions.sar"
SCOPE_PACKS = "case_decisions.evidence_packs"
SCOPE_WITHDRAW = "case_decisions.sar_withdraw"
#: KYC fields that go into the evidence pack's subject profile (classes C and I; never P).
KYC_FIELDS = ("customer_id", "type", "segment", "kyc_risk_rating", "pep_status",
              "last_kyc_review", "industry_code")


class FourEyesInvariantBroken(RuntimeError):
    """The state machine let through an approval the Decision record refuses: a bug. Raised in
    the transaction, so nothing commits."""


def to_actor(core_actor: Any) -> Actor:
    kind = {"user": ActorKind.USER, "agent": ActorKind.AGENT}.get(getattr(core_actor, "kind", ""),
                                                                 ActorKind.SYSTEM)
    return Actor(id=core_actor.id, kind=kind, roles=frozenset(core_actor.roles),
                 groups=frozenset(getattr(core_actor, "groups", ()) or ()))


class CoreSink:
    """An `AuditSink` that writes through case-core's one audit door (`CaseCore.record`)."""

    def __init__(self, core: Any):
        self.core = core

    def emit(self, event: CaseAuditEvent) -> CaseAuditEvent:
        actor = SimpleNamespace(id=event.actor, kind=event.actor_kind, roles=frozenset())
        # case-core keys the case's log by the case: a SAR, decision or evidence-pack event of a
        # case is filed under the case (its own id rides in `after`), so the case's audit log
        # and its evidence pack extract hold every step.
        case_id = event.after.get("case_id")
        object_type, object_id = (("case", case_id) if case_id else
                                  (event.object_type, event.object_id))
        self.core.record(event.action, actor=actor, object_type=object_type,
                         object_id=object_id, before=_norm(dict(event.before)),
                         after=_norm(dict(event.after)), reason=event.reason,
                         request_id=event.request_id, actor_role=event.actor_role or "-")
        return event


def _refusal(err: dec_mod.DecisionError) -> Exception:
    from case_mgmt.statemachine import TransitionRefused
    return TransitionRefused(err.message, status=err.status, code=err.code,
                             allowed=err.allowed)


class DecisionsStream:
    def __init__(self, core: Any, *, signer: ev_mod.Ed25519Signer,
                 narrative_for: Optional[Callable[[Any], Optional[Narrative]]] = None,
                 screening_for: Optional[Callable[[Any], Iterable[ScreeningHit]]] = None):
        self.core = core
        self.signer = signer
        self.narrative_for = narrative_for or (lambda case: None)
        self.screening_for = screening_for or (lambda case: ())
        self.sink = CoreSink(core)

    # ---- wiring --------------------------------------------------------------------------------

    @classmethod
    def install(cls, core: Any, *, signer: ev_mod.Ed25519Signer,
                mirror: Optional[Callable[[Mapping[str, Any]], Any]] = None,
                **kw: Any) -> "DecisionsStream":
        stream = cls(core, signer=signer, **kw)
        core.policy = stream.policy()
        core.on_transition(stream._on_transition)
        core.case_machine.add_guard("mark_ready", stream._guard_sar_fields)
        core.case_machine.add_guard("record_filing", stream._guard_sar_exported)
        core.case_machine.add_guard("withdraw", stream._guard_withdraw_approved)
        if mirror is not None:
            original = core.store.append_audit

            def _append_and_mirror(event: dict[str, Any]) -> dict[str, Any]:
                sealed = original(event)
                mirror(sealed)
                return sealed

            core.store.append_audit = _append_and_mirror
        return stream

    def policy(self) -> LimitsPolicy:
        cfg = self.core.config
        return LimitsPolicy.from_overlay({k: cfg.get("limits", k) for k in
                                          ("matrix", "users_max_exposure",
                                           "fp_close_requires_checker")})

    # ---- the snapshot ----------------------------------------------------------------------------

    def facts(self, case_id: str) -> CaseFacts:
        from case_mgmt.model import Alert, Attachment as CoreAttachment, Customer, Note as CoreNote
        from case_mgmt.model import Transaction as CoreTxn

        core, t = self.core, self.core.tenant
        case = core.case(case_id)
        alerts = [core.store.get(Alert, a, t) for a in case.linked_alert_ids]
        flagged = {x for a in alerts if a for x in a.flagged_txn_ids}
        typologies = sorted({x for a in alerts if a for x in a.typology_ids})
        txns = tuple(Transaction(x.txn_id, x.account_id, x.booked_at, Decimal(str(x.amount)),
                                 x.currency, x.direction, x.channel, x.counterparty_id,
                                 x.country or None, flagged=x.txn_id in flagged)
                     for x in core.store.list(CoreTxn, t, order_by=("booked_at",))
                     if x.txn_id in flagged)
        subject = case.subject_customer_ids[0] if case.subject_customer_ids else None
        cust = core.store.get(Customer, subject, t) if subject else None
        kyc = {k: _norm(getattr(cust, k)) for k in KYC_FIELDS} if cust else {}
        notes = tuple(Note(n.note_id, n.author, n.body, n.created_at, n.visibility)
                      for n in core.store.list(CoreNote, t, case_id=case_id,
                                               order_by=("created_at",)))
        atts = tuple(Attachment(a.attachment_id, a.filename, a.mime, a.sha256, a.size,
                                a.data_class, a.uploaded_by, core.store.get_blob(a.storage_uri, core.tenant))
                     for a in core.store.list(CoreAttachment, t, case_id=case_id,
                                              order_by=("created_at",)))
        timeline = []
        for e in core.store.audit_events(t, object_id=case_id):
            after, before = e.get("after") or {}, e.get("before") or {}
            if e.get("object_type") == "case" and "state" in after:
                timeline.append(StateChange(datetime.fromisoformat(e["at"]), before.get("state"),
                                            after["state"], e["actor"], e["action"]))
        narrative = self.narrative_for(case)
        if narrative is not None and case.narrative_editor_ids:
            narrative = replace(narrative,
                                editors=narrative.editors | frozenset(case.narrative_editor_ids))
        return CaseFacts(
            case_id=case.case_id, tenant_id=t, case_type=case.case_type, state=case.state,
            risk_band=Band(case.risk_band), exposure_amount=Decimal(str(case.exposure_amount)),
            currency=core.config.get("rules", "org_base_currency")
            if _has(core.config, "rules", "org_base_currency") else "USD",
            owner_id=case.owner_id, subject_customer_ids=tuple(case.subject_customer_ids),
            linked_alert_ids=tuple(case.linked_alert_ids), typology_ids=tuple(typologies),
            priority=case.priority, opened_at=case.opened_at, detected_at=case.detected_at,
            kyc_snapshot=kyc, transactions=txns, screening_hits=tuple(self.screening_for(case)),
            narrative=narrative, notes=notes, attachments=atts, timeline=tuple(timeline),
            legal_hold=case.legal_hold, config_version=core.config.version,
            config_hash="sha256:" + sha256_hex(canonical(core.config.values)))

    # ---- the records -------------------------------------------------------------------------

    def decision(self, case_id: str) -> Optional[dec_mod.Decision]:
        rec = self.core.store.recall(SCOPE_DECISION, case_id, self.core.tenant)
        return dec_mod.Decision.from_record(rec) if rec else None

    def decisions(self, case_id: str) -> list[dec_mod.Decision]:
        rec = self.core.store.recall(SCOPE_DECISION + ".history", case_id, self.core.tenant)
        return [dec_mod.Decision.from_record(r) for r in (rec or {}).get("items", [])]

    def _keep_decision(self, d: dec_mod.Decision) -> None:
        t = self.core.tenant
        self.core.store.remember(SCOPE_DECISION, d.target_id, d.as_record(), t)
        hist = (self.core.store.recall(SCOPE_DECISION + ".history", d.target_id, t) or {"items": []})
        items = [r for r in hist["items"] if r["decision_id"] != d.decision_id] + [d.as_record()]
        self.core.store.remember(SCOPE_DECISION + ".history", d.target_id, {"items": items}, t)

    def sar(self, case_id: str) -> Optional[sar_mod.SarReport]:
        rec = self.core.store.recall(SCOPE_SAR, case_id, self.core.tenant)
        return _sar_from(rec) if rec else None

    def _keep_sar(self, sar: sar_mod.SarReport) -> None:
        self.core.store.remember(SCOPE_SAR, sar.case_id, _sar_to(sar), self.core.tenant)

    def evidence_packs(self, case_id: str) -> list[dict[str, Any]]:
        rec = self.core.store.recall(SCOPE_PACKS, case_id, self.core.tenant)
        return list((rec or {}).get("items", []))

    def evidence_pack_zip(self, case_id: str, version: Optional[int] = None) -> bytes:
        packs = self.evidence_packs(case_id)
        if not packs:
            raise KeyError(f"no evidence pack for {case_id}")
        pick = packs[-1] if version is None else next(p for p in packs if p["version"] == version)
        return self.core.store.get_blob(pick["blob_uri"], self.core.tenant)

    # ---- the hook -----------------------------------------------------------------------------

    def _last_event(self, case_id: str, *actions: str) -> Mapping[str, Any]:
        for e in reversed(self.core.store.audit_events(self.core.tenant, object_id=case_id)):
            if e["action"] in actions:
                return e
        raise FourEyesInvariantBroken(f"no {actions} event for {case_id}")

    def _on_transition(self, kind: str, record: Any, frm: str, to: str,
                       effects: Mapping[str, Any]) -> None:
        if kind != "case":
            return
        action = effects.get("action")
        case_id = record.case_id
        now = self.core.now()
        if action == "propose":
            self._on_propose(record, now)
        elif action == "approve":
            self._on_approve(record, effects, now)
        elif action in ("return", "reject"):
            self._on_verdict(record, action, now)
        elif action == "complete" and to == "sar_drafting":
            self._on_sar_drafting(record, now)
        elif action == "mark_ready":
            self._sar_state(case_id, "ready")
        elif action == "record_filing":
            sar = self.sar(case_id)
            if sar is not None:
                self._keep_sar(replace(sar, state="filed", external_ref=effects.get("external_ref"),
                                       filed_at=_parse_ts(effects.get("filed_at")),
                                       filed_by=self._last_event(case_id, "sar.filing_recorded")["actor"]))
        elif action == "withdraw":
            self._sar_state(case_id, "withdrawn")
        if to == "closed" and frm != "closed":
            self._build_pack(record, now)

    def _on_propose(self, case: Any, now: datetime) -> None:
        facts = self.facts(case.case_id)
        chain_, rule = self.policy().chain_for(DecisionKind.CASE_OUTCOME, facts.risk_band,
                                               exposure=facts.exposure_amount,
                                               outcome=case.proposed_outcome)
        editors = facts.narrative.editors if facts.narrative else frozenset()
        d = dec_mod.Decision(
            decision_id=f"DEC-{case.case_id}-{len(self.decisions(case.case_id)) + 1}",
            kind=DecisionKind.CASE_OUTCOME, target_type="case", target_id=case.case_id,
            tenant_id=self.core.tenant, proposed_outcome=case.proposed_outcome,
            reason_code=case.reason_code or "", maker_id=case.maker_id,
            makers=frozenset({case.maker_id}) | editors | frozenset(case.narrative_editor_ids),
            made_at=now, chain=tuple(case.approval_chain or chain_), limit_rule=rule,
            band=facts.risk_band, exposure=facts.exposure_amount,
            snapshot_hash=dec_mod.snapshot_hash(facts, outcome=case.proposed_outcome,
                                                reason_code=case.reason_code or ""))
        case.decision_id = d.decision_id
        self._keep_decision(d)
        self._save(case)

    def _on_approve(self, case: Any, effects: Mapping[str, Any], now: datetime) -> None:
        d = self.decision(case.case_id)
        if d is None or d.is_final:
            raise FourEyesInvariantBroken(f"{case.case_id}: an approval with no open decision")
        approver_id = case.approver_ids[-1]
        roles = self.core.roles_of(approver_id)
        makers = set(d.makers) | set(case.narrative_editor_ids)
        broken = [why for cond, why in (
            (approver_id in makers, "the approver is a maker or narrative editor"),
            (approver_id in d.approvers, "the approver already approved a tier"),
            ("admin" in roles, "the approver is an admin"),
            (approver_id.startswith("agent:") or not roles & {"checker", "mlro"},
             "the approver holds no approver role"),
        ) if cond]
        if broken:
            raise FourEyesInvariantBroken(f"{case.case_id}: " + "; ".join(broken))
        limit = self.core.policy.personal_limit(self.core.actor(approver_id))
        tier = "mlro" if "mlro" in roles else "checker"
        approval = dec_mod.Approval(approver_id, tier, "approve", None, now,
                                    limit is None or d.exposure <= limit)
        updated = replace(d, approvals=d.approvals + (approval,),
                          chain=tuple(case.approval_chain), satisfied=tuple(case.tiers_satisfied))
        if case.state == "approved":
            updated = replace(updated, state="approved", final_at=now,
                              next_state="sar_drafting" if case.outcome in ("sar_filed", "str_filed")
                              else "closed")
        self._keep_decision(updated)

    def _on_verdict(self, case: Any, action: str, now: datetime) -> None:
        d = self.decision(case.case_id)
        if d is None or d.is_final:
            return
        ev = self._last_event(case.case_id, f"decision.{'returned' if action == 'return' else 'rejected'}")
        approval = dec_mod.Approval(ev["actor"], "mlro" if "mlro" in self.core.roles_of(ev["actor"])
                                    else "checker", action, ev.get("reason"), now)
        self._keep_decision(replace(d, approvals=d.approvals + (approval,),
                                    state="returned" if action == "return" else "rejected",
                                    final_at=now, next_state="investigating"))

    def _on_sar_drafting(self, case: Any, now: datetime) -> None:
        d = self.decision(case.case_id)
        if d is None or d.state != "approved":
            raise FourEyesInvariantBroken(f"{case.case_id}: a SAR draft with no approved decision")
        mlro = next((a.approver_id for a in reversed(d.approvals) if a.tier == "mlro"), "")
        sar = sar_mod.draft_sar(self.facts(case.case_id), d,
                                org={"name": self.core.config.get("branding", "org_name")},
                                mlro_id=mlro, at=now, sink=self.sink,
                                actor=Actor(id="system", kind=ActorKind.SYSTEM))
        case.sar_id = sar.sar_id
        self._keep_sar(sar)
        self._save(case)

    def _sar_state(self, case_id: str, state: str) -> None:
        sar = self.sar(case_id)
        if sar is not None:
            self._keep_sar(replace(sar, state=state))

    def _build_pack(self, case: Any, now: datetime) -> None:
        facts = self.facts(case.case_id)
        previous = [SimpleNamespace(version=p["version"]) for p in self.evidence_packs(case.case_id)]
        pack = ev_mod.build_evidence_pack(
            replace(facts, state="closed"), decisions=self.decisions(case.case_id),
            sar=self.sar(case.case_id),
            audit_events=[_as_event(e) for e in
                          self.core.store.audit_events(self.core.tenant, object_id=case.case_id)],
            org={"name": self.core.config.get("branding", "org_name")}, signer=self.signer,
            built_at=now, actor=Actor(id="system", kind=ActorKind.SYSTEM), sink=self.sink,
            outcome=case.outcome, previous=previous,  # type: ignore[arg-type]
            footer=self.core.config.get("branding", "evidence_footer"))
        uri = self.core.store.put_blob(pack.zip_bytes, self.core.tenant)
        items = self.evidence_packs(case.case_id)
        if items:
            items[-1]["superseded_by"] = pack.pack_id
        items.append({**pack.record(), "blob_uri": uri})
        self.core.store.remember(SCOPE_PACKS, case.case_id, {"items": items}, self.core.tenant)
        case.evidence_pack_ids = [*case.evidence_pack_ids, pack.pack_id]
        self._save(case)

    def _save(self, case: Any) -> None:
        """Keep a reference this stream fills (decision_id, sar_id, evidence_pack_ids) on the
        case row, in the transition's transaction (its event is the transition's own)."""
        self.core._save(case, self.core.actor("system"))

    # ---- guards (fn(case, ctx) -> a refusal reason or None) -----------------------------------

    def _guard_sar_fields(self, case: Any, ctx: Any) -> Optional[str]:
        sar = self.sar(case.case_id)
        if sar is None:
            return "no SAR draft exists for this case"
        missing = sar_mod.missing_fields(sar)
        return ("Required SAR fields are empty: " + ", ".join(missing)) if missing else None

    def _guard_sar_exported(self, case: Any, ctx: Any) -> Optional[str]:
        sar = self.sar(case.case_id)
        return None if sar is not None and sar.exports else \
            "Export the filing file before recording the filing."

    def _guard_withdraw_approved(self, case: Any, ctx: Any) -> Optional[str]:
        if not self.core.config.get("rules", "sar_withdraw_requires_checker"):
            return None
        rec = self.core.store.recall(SCOPE_WITHDRAW, case.case_id, self.core.tenant)
        if rec and rec.get("state") == "approved" and rec.get("maker_id") == ctx.actor.id:
            return None
        return ("Withdrawing a SAR needs a second approver: propose the withdrawal and have "
                "another MLRO approve it first.")

    # ---- actions that are not transitions ----------------------------------------------------

    def _in_tx(self, fn: Callable[[], Any]) -> Any:
        try:
            with self.core.store.transaction():
                return fn()
        except dec_mod.DecisionError as err:
            raise _refusal(err) from None

    def _sar_or_404(self, case_id: str, core_actor: Any) -> sar_mod.SarReport:
        case = self.core.case(case_id)
        sar = self.sar(case_id)
        if sar is None or not self.core.sar_visible(case, core_actor) or core_actor.is_agent:
            from case_mgmt.service import NotFound
            raise NotFound(f"SAR for {case_id}")
        return sar

    def sar_for(self, case_id: str, core_actor: Any) -> sar_mod.SarReport:
        """The SAR read door: hidden and missing are the same 404 (AT-16)."""
        return self._sar_or_404(case_id, core_actor)

    def edit_sar(self, case_id: str, core_actor: Any, changes: Mapping[str, Any]
                 ) -> sar_mod.SarReport:
        sar = self._sar_or_404(case_id, core_actor)
        owner = self.core.case(case_id).owner_id

        def _do() -> sar_mod.SarReport:
            out = sar_mod.edit_sar(sar, actor=to_actor(core_actor), changes=changes,
                                   at=self.core.now(), sink=self.sink, assigned_investigator=owner)
            self._keep_sar(out)
            return out
        return self._in_tx(_do)

    def export_sar(self, case_id: str, core_actor: Any) -> tuple[bytes, bytes]:
        """The filing file (generic-sar-v1 JSON + PDF); the SAR must be ready."""
        sar = self._sar_or_404(case_id, core_actor)

        def _do() -> tuple[bytes, bytes]:
            out, body, pdf = sar_mod.export_sar(sar, actor=to_actor(core_actor),
                                                at=self.core.now(), sink=self.sink)
            self._keep_sar(out)
            return body, pdf
        return self._in_tx(_do)

    def propose_withdrawal(self, case_id: str, core_actor: Any, *, reason: str
                           ) -> dec_mod.Decision:
        sar = self._sar_or_404(case_id, core_actor)
        facts = self.facts(case_id)

        def _do() -> dec_mod.Decision:
            d = dec_mod.propose(DecisionKind.SAR_WITHDRAW, target_type="sar",
                                target_id=sar.sar_id, tenant_id=self.core.tenant,
                                band=facts.risk_band, exposure=facts.exposure_amount,
                                reason_code="SAR-WITHDRAW", reason=reason,
                                maker=to_actor(core_actor), at=self.core.now(),
                                policy=self.policy(), sink=self.sink, maker_roles=("mlro",))
            self.core.store.remember(SCOPE_WITHDRAW, case_id, d.as_record(), self.core.tenant)
            return d
        return self._in_tx(_do)

    def approve_withdrawal(self, case_id: str, core_actor: Any) -> dec_mod.Decision:
        rec = self.core.store.recall(SCOPE_WITHDRAW, case_id, self.core.tenant)
        if rec is None:
            from case_mgmt.service import NotFound
            raise NotFound(f"withdrawal for {case_id}")

        def _do() -> dec_mod.Decision:
            d = dec_mod.approve(dec_mod.Decision.from_record(rec), approver=to_actor(core_actor),
                                at=self.core.now(), policy=self.policy(), sink=self.sink)
            self.core.store.remember(SCOPE_WITHDRAW, case_id, d.as_record(), self.core.tenant)
            return d
        return self._in_tx(_do)


# ---- helpers -----------------------------------------------------------------------------------

def _has(config: Any, section: str, key: str) -> bool:
    try:
        config.get(section, key)
        return True
    except KeyError:
        return False


def _parse_ts(value: Any) -> Optional[datetime]:
    if value is None or isinstance(value, datetime):
        return value
    text = str(value)
    return datetime.fromisoformat(text if "T" in text else text + "T00:00:00+00:00")


def _as_event(e: Mapping[str, Any]) -> CaseAuditEvent:
    """A sealed case-core event in this package's shape (for the evidence pack's extract)."""
    return CaseAuditEvent(action=e["action"], object_type=e["object_type"],
                          object_id=e["object_id"], actor=e["actor"],
                          actor_kind=e.get("actor_kind", ""), actor_role=e.get("actor_role"),
                          tenant=e.get("tenant", ""), at=datetime.fromisoformat(e["at"]),
                          before=e.get("before") or {}, after=e.get("after") or {},
                          reason=e.get("reason"), prev_hash=e.get("prev_hash", ""),
                          hash=e.get("hash", ""))


def _sar_to(sar: sar_mod.SarReport) -> dict[str, Any]:
    return _norm({"sar_id": sar.sar_id, "case_id": sar.case_id, "tenant_id": sar.tenant_id,
                  "template": sar.template, "fields": json.loads(json.dumps(sar.fields, default=str)),
                  "sources": dict(sar.sources), "state": sar.state, "drafted_at": sar.drafted_at,
                  "edited_by": sorted(sar.edited_by), "external_ref": sar.external_ref,
                  "filed_at": sar.filed_at, "filed_by": sar.filed_by,
                  "withdrawn_reason": sar.withdrawn_reason,
                  "exports": [dict(e) for e in sar.exports]})


def _sar_from(rec: Mapping[str, Any]) -> sar_mod.SarReport:
    return sar_mod.SarReport(
        sar_id=rec["sar_id"], case_id=rec["case_id"], tenant_id=rec["tenant_id"],
        template=rec["template"], fields=rec["fields"], sources=rec["sources"],
        state=rec["state"], drafted_at=_parse_ts(rec.get("drafted_at")),
        edited_by=frozenset(rec.get("edited_by") or ()), external_ref=rec.get("external_ref"),
        filed_at=_parse_ts(rec.get("filed_at")), filed_by=rec.get("filed_by"),
        withdrawn_reason=rec.get("withdrawn_reason"), exports=tuple(rec.get("exports") or ()))


__all__ = ["DecisionsStream", "CoreSink", "FourEyesInvariantBroken", "to_actor"]
