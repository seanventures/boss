"""CaseCore: the one place a state changes. Every write goes through here, inside one store
transaction with its audit event, so a transition and its evidence land together or not at all.

The HTTP layer (`api.py`) is a thin client; the other streams (decisions, investigator, ui)
call the same methods or register guards and hooks:

    core.alert_machine.add_guard("promote", fn)      # refuse a move with a reason
    core.case_machine.add_guard("propose", fn)       # e.g. "2 screening hits need a disposition"
    core.on_transition(fn)                           # fn(kind, record, before, after, event)
"""
from __future__ import annotations

import copy
import hashlib
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Callable, Mapping, Optional

from . import audit, pii
from .config import ROLES, PackConfig
from .model import Alert, Attachment, Case, Customer, Note, Notification, Record, User
from .queues import case_clocks, case_sla_due, sla_status
from .statemachine import (
    ALERT_MACHINE, CASE_MACHINE, SYSTEM, Actor, ApprovalPolicy, Context,
    MatrixApprovalPolicy, StateMachine, TransitionRefused,
)
from .store import MemoryStore, Store, new_id


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


CASE_TYPE_FOR_ALERT = {"aml_tm": "aml", "fraud_card": "fraud", "fraud_payment": "fraud",
                       "kyc_review": "kyc", "screening": "kyc"}
BAND_ORDER = ("low", "medium", "high", "critical")
#: Actions that would reveal a SAR exists: a user outside the SAR circle gets a 404.
SAR_ACTIONS = ("mark_ready", "record_filing", "withdraw")


class NotFound(TransitionRefused):
    def __init__(self, what: str):
        super().__init__(f"no {what}", status=404, code="not_found")


Hook = Callable[[str, Record, str, str, dict], None]


class BlobStore:
    """Attachment bytes, content-addressed and immutable. In memory by default; the app can
    hand a directory-backed one (object storage in a real install)."""

    def __init__(self) -> None:
        self._blobs: dict[str, bytes] = {}

    def put(self, data: bytes) -> str:
        digest = hashlib.sha256(data).hexdigest()
        self._blobs.setdefault(digest, bytes(data))
        return f"blob:sha256:{digest}"

    def get(self, uri: str) -> bytes:
        return self._blobs[uri.rsplit(":", 1)[-1]]


class CaseCore:
    def __init__(self, store: Optional[Store] = None, config: Optional[PackConfig] = None, *,
                 clock: Callable[[], datetime] = utcnow, tenant: str = "default",
                 policy: Optional[ApprovalPolicy] = None, blobs: Optional[BlobStore] = None):
        self.store = store or MemoryStore()
        self.config = config or PackConfig()
        self.clock = clock
        self.tenant = tenant
        self.policy = policy or MatrixApprovalPolicy(self.config)
        self.blobs = blobs or BlobStore()
        # Each core gets its own copy of the machines, so a guard added by one install (or one
        # test) never leaks into another.
        self.alert_machine = _copy_machine(ALERT_MACHINE)
        self.case_machine = _copy_machine(CASE_MACHINE)
        self._hooks: list[Hook] = []

    # ---- plumbing ----------------------------------------------------------------------------

    def now(self) -> datetime:
        return self.clock()

    def on_transition(self, hook: Hook) -> None:
        self._hooks.append(hook)

    def set_config(self, config: PackConfig) -> None:
        self.config = config
        if isinstance(self.policy, MatrixApprovalPolicy):
            self.policy = MatrixApprovalPolicy(config)

    def record(self, action: str, *, actor: Actor, object_type: str, object_id: str,
               before: Optional[dict] = None, after: Optional[dict] = None,
               reason: Optional[str] = None, request_id: Optional[str] = None,
               ip: Optional[str] = None, actor_role: Optional[str] = None) -> dict[str, Any]:
        if action not in audit.EVENTS:
            raise ValueError(f"{action} is not a declared audit event")
        return self.store.append_audit({
            "event_id": new_id("evt"), "at": self.now().isoformat(), "actor": actor.id,
            "actor_kind": actor.kind,
            "actor_role": actor_role or ",".join(sorted(actor.roles)),
            "tenant": self.tenant, "object_type": object_type, "object_id": object_id,
            "action": action, "before": before or {}, "after": after or {}, "reason": reason,
            "ip": ip, "request_id": request_id,
        })

    def notify(self, recipients: list[str], kind: str, object_type: str, object_id: str,
               message: str) -> None:
        for r in dict.fromkeys(x for x in recipients if x):
            self.store.put(Notification(
                tenant_id=self.tenant, notification_id=new_id("ntf"), recipient=r, kind=kind,
                object_type=object_type, object_id=object_id, message=message,
                created_at=self.now(), updated_at=self.now()))

    def notifications(self, recipient: str) -> list[Notification]:
        return self.store.list(Notification, self.tenant, recipient=recipient,
                               order_by=("created_at",))

    def _save(self, rec: Record, actor: Actor) -> Record:
        now = self.now()
        rec.tenant_id = self.tenant
        rec.created_at = rec.created_at or now
        rec.updated_at = now
        if rec.version == 0 and rec.created_by == "system":
            rec.created_by = actor.id
        return self.store.put(rec)

    # ---- identities --------------------------------------------------------------------------

    def upsert_user(self, user_id: str, *, display_name: str = "", roles: tuple = (),
                    groups: tuple = (), kind: str = "user", actor: Actor = SYSTEM) -> User:
        """Roles are the given ones plus what the SSO groups map to (roles.<role>_sso_groups).
        An admin never also holds a case role (segregation of duties)."""
        mapped = set(roles) | set(self.config.roles_for_groups(list(groups)))
        if "admin" in mapped and mapped - {"admin", "auditor"}:
            raise TransitionRefused("admin and the case roles are exclusive (segregation of "
                                    "duties)", status=409, code="segregation_of_duties")
        if kind == "agent" and mapped:
            raise TransitionRefused("an agent identity holds no case role", status=409,
                                    code="agent_cannot_decide")
        with self.store.transaction():
            user = self.store.get(User, user_id, self.tenant) or User(user_id=user_id)
            before = {"roles": list(user.roles)}
            user.display_name = display_name or user.display_name or user_id
            user.kind, user.roles, user.sso_groups = kind, sorted(mapped), sorted(groups)
            self._save(user, actor)
            if before["roles"] != user.roles:
                self.record("user.role_mapped", actor=actor, object_type="user",
                            object_id=user_id, before=before, after={"roles": user.roles})
        return user

    def actor(self, user_id: str) -> Actor:
        if user_id == "system":
            return SYSTEM
        user = self.store.get(User, user_id, self.tenant)
        if user is None or not user.active:
            raise TransitionRefused("unknown user", status=401, code="unauthenticated")
        return Actor(id=user.user_id, roles=frozenset(user.roles), kind=user.kind,
                     groups=frozenset(user.sso_groups), display_name=user.display_name)

    def roles_of(self, user_id: str) -> frozenset:
        user = self.store.get(User, user_id, self.tenant)
        return frozenset(user.roles) if user else frozenset()

    # ---- reads -------------------------------------------------------------------------------

    def alert(self, alert_id: str) -> Alert:
        a = self.store.get(Alert, alert_id, self.tenant)
        if a is None:
            raise NotFound(f"alert {alert_id}")
        return a

    def case(self, case_id: str) -> Case:
        c = self.store.get(Case, case_id, self.tenant)
        if c is None:
            raise NotFound(f"case {case_id}")
        return c

    def customer(self, customer_id: str) -> Optional[Customer]:
        return self.store.get(Customer, customer_id, self.tenant)

    def alert_view(self, alert_id: str, actor: Actor, *, unmask: bool = False
                   ) -> dict[str, Any]:
        alert = self.alert(alert_id)
        queue = self.config.queue(alert.queue_id) or {}
        view = pii.alert_dict(alert)
        view["sla"] = sla_status(alert, self.now(), self.config.get("rules", "sla_warn_at_pct"))
        view["allowed_actions"] = self.alert_machine.allowed(alert, self._ctx(actor, {}, queue))
        cust = self.customer(alert.subject_customer_id)
        view["subject"] = pii.customer_view(cust, actor, self.config, unmask=unmask)
        if unmask and view["subject"] and not view["subject"].get("masked"):
            self.record("pii.unmask", actor=actor, object_type="alert", object_id=alert_id)
        return view

    def case_view(self, case_id: str, actor: Actor) -> dict[str, Any]:
        case = self.case(case_id)
        view = pii.case_dict(case, sar_visible=self.sar_visible(case, actor))
        clocks = pii.plain(case_clocks(self.config, case, self.now()))
        allowed = self.case_machine.allowed(case, self._ctx(actor, {}))
        if view["sar_restricted"]:
            clocks.pop("sar_deadline", None)
            allowed = [a for a in allowed if a not in SAR_ACTIONS]
        view["clocks"], view["allowed_actions"] = clocks, allowed
        return view

    def sar_visible(self, case: Case, actor: Actor) -> bool:
        """Tipping-off protection (SPEC §7.3, RP-02, AT-16): the MLRO, the assigned
        investigator, approvers on the decision, and auditors."""
        return bool(actor.has("mlro", "auditor") or actor.id == case.owner_id
                    or actor.id in case.approver_ids or actor.id == case.maker_id)

    def list_alerts(self, *, queue_id: Optional[str] = None, state: Any = None,
                    assignee_id: Optional[str] = None, limit: Optional[int] = None
                    ) -> list[Alert]:
        eq: dict[str, Any] = {}
        if queue_id:
            eq["queue_id"] = queue_id
        if state:
            eq["state"] = state
        if assignee_id:
            eq["assignee_id"] = assignee_id
        return self.store.list(Alert, self.tenant, order_by=("sla_due_at", "-risk_score"),
                               limit=limit, **eq)

    def list_cases(self, **eq: Any) -> list[Case]:
        return self.store.list(Case, self.tenant, order_by=("sla_due_at",), **eq)

    # ---- transitions -------------------------------------------------------------------------

    def _ctx(self, actor: Actor, payload: Mapping[str, Any],
             queue: Optional[Mapping[str, Any]] = None) -> Context:
        return Context(actor=actor, now=self.now(), config=self.config, payload=dict(payload),
                       policy=self.policy, queue=queue, roles_of=self.roles_of)

    def _refused(self, err: TransitionRefused, actor: Actor, object_type: str,
                 object_id: str, action: str, request_id: Optional[str]) -> None:
        if err.status == 403:
            self.record("auth.denied", actor=actor, object_type=object_type,
                        object_id=object_id, reason=f"{action}: {err.reason}",
                        after={"action": action, "code": err.code}, request_id=request_id)

    def transition_alert(self, alert_id: str, action: str, actor: Actor,
                         payload: Optional[Mapping[str, Any]] = None, *,
                         request_id: Optional[str] = None) -> Alert:
        payload = dict(payload or {})
        try:
            with self.store.transaction():
                alert = self.alert(alert_id)
                before = alert.to_dict()
                queue = self.config.queue(alert.queue_id)
                ctx = self._ctx(actor, payload, queue)
                if action in ("promote", "link_case"):
                    self.alert_machine.resolve(alert, action, _with(ctx, case_id="pending"))
                    case = (self._link_case(alert, payload, actor) if action == "link_case"
                            else self._create_case(alert, actor))
                    ctx = _with(ctx, case_id=case.case_id)
                frm, to, t = self.alert_machine.fire(alert, action, ctx)
                self._save(alert, actor)
                b, a = audit.diff(before, alert.to_dict())
                self.record(t.event, actor=actor, object_type="alert", object_id=alert_id,
                            before=b, after={**a, **_plain_effects(ctx.effects)},
                            reason=payload.get("reason") or payload.get("comment"),
                            request_id=request_id)
                if payload.get("note"):
                    self._note(actor, payload["note"], alert_id=alert_id)
                self._after_alert(alert, action, to, actor)
                for hook in self._hooks:
                    hook("alert", alert, frm, to, {"action": action, **ctx.effects})
                return alert
        except TransitionRefused as err:
            self._refused(err, actor, "alert", alert_id, action, request_id)
            raise

    def _after_alert(self, alert: Alert, action: str, to: str, actor: Actor) -> None:
        if to == "pending_fp_approval":
            self.notify(["role:checker"], "fp_approval_requested", "alert", alert.alert_id,
                        f"Alert {alert.alert_id} needs an FP-close approval")
        if action == "assign":
            self.notify([alert.assignee_id or ""], "alert_assigned", "alert", alert.alert_id,
                        f"Alert {alert.alert_id} was assigned to you")

    def _create_case(self, alert: Alert, actor: Actor) -> Case:
        now = self.now()
        n = self.store.next_seq(f"case-{now.year}", self.tenant)
        priority = self.config.get("rules", "case_priority_rule").get(alert.risk_band, "P3")
        case = Case(case_id=f"CASE-{now.year}-{n:04d}",
                    case_type=CASE_TYPE_FOR_ALERT.get(alert.type, "aml"),
                    subject_customer_ids=[alert.subject_customer_id] if alert.subject_customer_id
                    else [], linked_alert_ids=[alert.alert_id], priority=priority,
                    risk_band=alert.risk_band, exposure_amount=alert.amount_total,
                    state="open", opened_at=now, sla_due_at=case_sla_due(self.config, priority,
                                                                         now))
        if actor.has("investigator"):
            case.owner_id = actor.id
        self._save(case, actor)
        self.record("case.created", actor=actor, object_type="case", object_id=case.case_id,
                    after={"from_alert": alert.alert_id, "priority": priority,
                           "exposure_amount": str(case.exposure_amount),
                           "risk_band": case.risk_band})
        self.record("case.alert_linked", actor=actor, object_type="case",
                    object_id=case.case_id, after={"alert_id": alert.alert_id})
        for hook in self._hooks:
            hook("case", case, "", "open", {"action": "create", "from_alert": alert.alert_id})
        return case

    def _link_case(self, alert: Alert, payload: Mapping[str, Any], actor: Actor) -> Case:
        case = self.case(str(payload.get("case_id") or ""))
        if case.state == "closed":
            raise TransitionRefused(f"{case.case_id} is closed: reopen it first", status=409,
                                    code="guard_failed", action="link_case", state=alert.state)
        before = case.to_dict()
        if alert.alert_id not in case.linked_alert_ids:
            case.linked_alert_ids = [*case.linked_alert_ids, alert.alert_id]
        if alert.subject_customer_id and alert.subject_customer_id not in \
                case.subject_customer_ids:
            case.subject_customer_ids = [*case.subject_customer_ids, alert.subject_customer_id]
        case.exposure_amount = self._exposure(case)
        if BAND_ORDER.index(alert.risk_band) > BAND_ORDER.index(case.risk_band):
            case.risk_band = alert.risk_band
        self._save(case, actor)
        b, a = audit.diff(before, case.to_dict())
        self.record("case.alert_linked", actor=actor, object_type="case",
                    object_id=case.case_id, before=b, after={**a, "alert_id": alert.alert_id})
        return case

    def _exposure(self, case: Case) -> Decimal:
        """The sum of the distinct flagged amounts across the linked alerts (SPEC §3.1)."""
        seen: set[tuple] = set()
        total = Decimal("0")
        for aid in case.linked_alert_ids:
            a = self.store.get(Alert, aid, self.tenant)
            if a is None:
                continue
            k = tuple(sorted(a.flagged_txn_ids)) or (a.alert_id,)
            if k not in seen:
                seen.add(k)
                total += Decimal(str(a.amount_total))
        return total

    def suggested_links(self, case_id: str) -> list[str]:
        """Other open alerts on the same subject, offered for linking (J1 step 4)."""
        case = self.case(case_id)
        out = []
        for cid in case.subject_customer_ids:
            for a in self.store.list(Alert, self.tenant, subject_customer_id=cid,
                                     state=["queued", "in_triage"]):
                if a.alert_id not in case.linked_alert_ids:
                    out.append(a.alert_id)
        return sorted(set(out))

    def transition_case(self, case_id: str, action: str, actor: Actor,
                        payload: Optional[Mapping[str, Any]] = None, *,
                        request_id: Optional[str] = None) -> Case:
        payload = dict(payload or {})
        try:
            with self.store.transaction():
                case = self.case(case_id)
                if action in SAR_ACTIONS \
                        and not self.sar_visible(case, actor) and not actor.is_agent:
                    raise NotFound(f"case {case_id}")      # never confirm a SAR exists
                before = case.to_dict()
                ctx = self._ctx(actor, payload)
                frm, to, t = self.case_machine.fire(case, action, ctx)
                if to == "closed" and frm != "closed":
                    case.closed_at = case.closed_at or self.now()
                self._save(case, actor)
                b, a = audit.diff(before, case.to_dict())
                self.record(t.event, actor=actor, object_type="case", object_id=case_id,
                            before=b, after={**a, **_plain_effects(ctx.effects)},
                            reason=payload.get("reason") or payload.get("comment"),
                            request_id=request_id)
                if ctx.effects.get("routed_to"):
                    self.record("decision.routed_next_tier", actor=actor, object_type="case",
                                object_id=case_id, after={"to": ctx.effects["routed_to"]})
                    self.notify([f"role:{ctx.effects['routed_to']}"], "approval_requested",
                                "case", case_id, f"{case_id} needs your approval")
                if action == "escalate":
                    self.notify(["role:mlro"], "case_escalated", "case", case_id,
                                f"{case_id} was escalated to the MLRO queue")
                for hook in self._hooks:
                    hook("case", case, frm, to, {"action": action, **ctx.effects})
                if to == "approved":
                    case = self._complete(case)
                return case
        except TransitionRefused as err:
            self._refused(err, actor, "case", case_id, action, request_id)
            raise

    def _complete(self, case: Case) -> Case:
        """approved -> sar_drafting | closed: the system's automatic step."""
        before = case.to_dict()
        frm, to, t = self.case_machine.fire(case, "complete", self._ctx(SYSTEM, {}))
        if to == "closed":
            case.closed_at = self.now()
        self._save(case, SYSTEM)
        b, a = audit.diff(before, case.to_dict())
        self.record(t.event, actor=SYSTEM, object_type="case", object_id=case.case_id,
                    before=b, after=a)
        for hook in self._hooks:
            hook("case", case, frm, to, {"action": "complete"})
        return case

    def update_case_fields(self, case_id: str, actor: Actor, changes: Mapping[str, Any], *,
                           reason: str) -> Case:
        """Editable fields (priority, exposure with a reason, custom fields, owner)."""
        allowed = {"priority", "exposure_amount", "custom_fields", "owner_id"}
        bad = set(changes) - allowed
        if bad:
            raise TransitionRefused(f"not editable: {', '.join(sorted(bad))}", status=409,
                                    code="not_editable")
        if not actor.has("investigator", "mlro") or actor.is_agent:
            raise TransitionRefused("editing a case needs the investigator or mlro role",
                                    status=403, code="role_not_permitted")
        if not (reason or "").strip():
            raise TransitionRefused("a reason is required", status=409, code="guard_failed")
        with self.store.transaction():
            case = self.case(case_id)
            if case.state in ("pending_approval", "approved", "closed"):
                raise TransitionRefused(f"a case in {case.state} cannot be edited",
                                        status=409, code="guard_failed", state=case.state)
            before = case.to_dict()
            for k, v in changes.items():
                if k == "exposure_amount":
                    v = Decimal(str(v))
                if k == "custom_fields":
                    v = pii.validate_custom(self.config, "case", {**case.custom_fields, **v})
                setattr(case, k, v)
            if "priority" in changes and case.opened_at:
                case.sla_due_at = case_sla_due(self.config, case.priority, case.opened_at)
            self._save(case, actor)
            b, a = audit.diff(before, case.to_dict())
            action = "case.reassigned" if set(changes) == {"owner_id"} else "case.field_changed"
            self.record(action, actor=actor, object_type="case", object_id=case_id, before=b,
                        after=a, reason=reason)
            return case

    # ---- notes and attachments ---------------------------------------------------------------

    def _note(self, actor: Actor, body: str, *, case_id: Optional[str] = None,
              alert_id: Optional[str] = None, visibility: str = "team") -> Note:
        note = Note(note_id=new_id("note"), case_id=case_id, alert_id=alert_id, body=body,
                    author=actor.id, visibility=visibility)
        self._save(note, actor)
        self.record("note.added", actor=actor, object_type="case" if case_id else "alert",
                    object_id=case_id or alert_id or "",
                    after={"note_id": note.note_id, "visibility": visibility})
        return note

    def add_note(self, actor: Actor, body: str, *, case_id: Optional[str] = None,
                 alert_id: Optional[str] = None, visibility: str = "team") -> Note:
        if visibility not in ("team", "mlro_only"):
            raise TransitionRefused("visibility is team or mlro_only", status=409,
                                    code="bad_request")
        if not (actor.has("analyst", "investigator", "checker", "mlro") or actor.is_agent):
            raise TransitionRefused("adding a note needs a case role", status=403,
                                    code="role_not_permitted")
        if not (body or "").strip():
            raise TransitionRefused("a note needs a body", status=409, code="bad_request")
        with self.store.transaction():
            if case_id:
                self.case(case_id)
            if alert_id:
                self.alert(alert_id)
            return self._note(actor, body, case_id=case_id, alert_id=alert_id,
                              visibility=visibility)

    def notes(self, actor: Actor, *, case_id: Optional[str] = None,
              alert_id: Optional[str] = None) -> list[Note]:
        eq = {"case_id": case_id} if case_id else {"alert_id": alert_id}
        rows = self.store.list(Note, self.tenant, order_by=("created_at",), **eq)
        return [n for n in rows if n.visibility == "team" or actor.has("mlro", "auditor")]

    def add_attachment(self, actor: Actor, *, filename: str, content: bytes,
                       mime: str = "application/octet-stream", data_class: str = "C",
                       case_id: Optional[str] = None, alert_id: Optional[str] = None
                       ) -> Attachment:
        if data_class not in ("P", "C", "I"):
            raise TransitionRefused("data_class is P, C or I", status=409, code="bad_request")
        if not actor.has("analyst", "investigator", "mlro") or actor.is_agent:
            raise TransitionRefused("attaching evidence needs a case role", status=403,
                                    code="role_not_permitted")
        with self.store.transaction():
            if case_id:
                self.case(case_id)
            if alert_id:
                self.alert(alert_id)
            uri = self.blobs.put(content)
            att = Attachment(attachment_id=new_id("att"), case_id=case_id, alert_id=alert_id,
                             filename=filename, mime=mime, size=len(content),
                             sha256=hashlib.sha256(content).hexdigest(), data_class=data_class,
                             uploaded_by=actor.id, malware_scan="pending", storage_uri=uri)
            self._save(att, actor)
            self.record("attachment.uploaded", actor=actor,
                        object_type="case" if case_id else "alert",
                        object_id=case_id or alert_id or "",
                        after={"attachment_id": att.attachment_id, "sha256": att.sha256,
                               "size": att.size, "data_class": data_class})
            return att

    # ---- SLA timers --------------------------------------------------------------------------

    def sla_tick(self) -> dict[str, int]:
        """Evaluate every open alert's SLA against the clock: amber notifies the assignee and
        the queue owner once; red sets `breached` (never cleared) with alert.sla_breached and
        notifies the queue owner and the MLRO. Case SLA breaches are flagged the same way."""
        now = self.now()
        warn_pct = self.config.get("rules", "sla_warn_at_pct")
        counts = {"warned": 0, "breached": 0}
        for alert in self.store.list(Alert, self.tenant,
                                     state=["queued", "in_triage", "pending_fp_approval"]):
            status = sla_status(alert, now, warn_pct)
            queue = self.config.queue(alert.queue_id) or {}
            owner = queue.get("owner") or ""
            owner_ref = f"role:{owner}" if owner in ROLES else owner
            if status in ("amber", "red") and not alert.sla_warned:
                with self.store.transaction():
                    fresh = self.alert(alert.alert_id)
                    fresh.sla_warned = True
                    self._save(fresh, SYSTEM)
                    self.record("alert.sla_warned", actor=SYSTEM, object_type="alert",
                                object_id=alert.alert_id,
                                after={"sla_due_at": fresh.sla_due_at})
                    self.notify([fresh.assignee_id or "", owner_ref], "sla_warning", "alert",
                                alert.alert_id, f"Alert {alert.alert_id} is at "
                                                f"{warn_pct}% of its SLA")
                    alert = fresh
                    counts["warned"] += 1
            if status == "red" and not alert.breached:
                with self.store.transaction():
                    fresh = self.alert(alert.alert_id)
                    fresh.breached = True
                    self._save(fresh, SYSTEM)
                    self.record("alert.sla_breached", actor=SYSTEM, object_type="alert",
                                object_id=alert.alert_id,
                                after={"sla_due_at": fresh.sla_due_at, "breached": True})
                    self.notify([owner_ref, "role:mlro"], "sla_breached", "alert",
                                alert.alert_id, f"Alert {alert.alert_id} breached its SLA")
                    counts["breached"] += 1
        return counts

    def breach_count(self) -> int:
        return len(self.store.list(Alert, self.tenant, breached=True))

    # ---- audit -------------------------------------------------------------------------------

    def audit_log(self, object_id: Optional[str] = None) -> list[dict[str, Any]]:
        return self.store.audit_events(self.tenant, object_id=object_id)

    def verify_audit_chain(self) -> dict[str, Any]:
        return audit.verify_chain(self.store.audit_events(self.tenant))


def _with(ctx: Context, **payload: Any) -> Context:
    return replace(ctx, payload={**ctx.payload, **payload}, effects=ctx.effects)


def _plain_effects(effects: dict[str, Any]) -> dict[str, Any]:
    return {f"_{k}": audit._plain(v) for k, v in effects.items()}


def _copy_machine(machine: StateMachine) -> StateMachine:
    m = StateMachine(machine.name, list(machine.transitions))
    m._extra = copy.deepcopy(machine._extra)
    return m


__all__ = ["BlobStore", "CASE_TYPE_FOR_ALERT", "CaseCore", "NotFound", "utcnow"]
