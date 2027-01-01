"""The claims service: every rule of the pack, enforced in code (never only in a prompt or a
screen). The HTTP layer (api.py) is a thin translation of these calls.

Claim states:

    triaged --assign--> assigned --record_contact--> in_progress --request_payout+approve--> payment_pending
       |                                               |   ^                                   |
       |                                               |   | clear_siu                 settle (final)
       |                                               v   |                                   v
       |                                          referred_siu                              settled
       +---------------- decline (with a reason) / withdraw, from any open state ---------> declined | withdrawn

Guards, each with a test:
  * A PERSON DECIDES. An agent identity (the AI assessor) may read and write an assessment,
    nothing else: dispositioning a flag, referring or clearing SIU, confirming coverage, setting
    a reserve, requesting or approving a payout, declining or withdrawing are refused (403,
    audited as auth.denied).
  * Authority by role. A reserve within the actor's `limits.<role>_reserve_limit` applies at
    once; above it, it waits for someone whose limit covers it. Every payout needs a SECOND
    person (never the requester) whose `limits.<role>_payout_limit` covers the amount.
  * Money follows the file. A payout needs clean or confirmed coverage, no undispositioned or
    confirmed fraud flag, no open SIU referral, and fits inside the outstanding reserve.
  * Payouts go through the payments connector (the sandbox rail by default), idempotent on the
    payout id, so a retry never pays twice.
  * Every change is audited in the hash-chained trail; customer-visible changes also land in
    the outbox the status portal and notifications read."""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from boss_engine.connectors.packs import OperationFailed, create_connector

from . import fraud as fraud_rules
from .config import AUTHORITY_ROLES, ClaimsConfig
from .coverage import CAUSES, COVERED_CAUSES, PolicyAdmin, PolicyNotFound, assess_coverage
from .documents import DOCUMENT_KINDS, DocumentRefused, check_document
from .portal import STAGES, claim_status, customer_stage
from .store import Store, verify_chain
from .triage import iso, sla_due, sla_status, triage

OPEN_STATES = ("triaged", "assigned", "in_progress", "referred_siu", "payment_pending")
DECLINE_REASONS = ("not_covered", "policy_not_in_force", "excluded_cause", "below_excess",
                   "misrepresentation", "fraud_confirmed", "duplicate_claim", "other")
CHANNELS = ("agent", "phone", "portal", "broker")

HUMAN = ("user", "customer")
STAFF_ALL = ("intake_agent",) + AUTHORITY_ROLES + ("siu_investigator", "auditor", "ai_assessor")
ADJUSTING = AUTHORITY_ROLES
ADJUSTING_SIU = AUTHORITY_ROLES + ("siu_investigator",)

#: action -> (roles allowed, human only?). Roles marked by an overlay key are resolved at call
#: time (roles.assigner_roles, roles.decline_roles, roles.coverage_roles).
PERMISSIONS: dict[str, tuple[Any, bool]] = {
    "claim.read": (STAFF_ALL, False),
    "fnol.submit": (("intake_agent",) + AUTHORITY_ROLES + ("customer",), True),
    "document.add": (("intake_agent",) + ADJUSTING_SIU + ("customer",), True),
    "document.read": (ADJUSTING_SIU + ("intake_agent", "auditor"), False),
    "claim.assign": ("assigner_roles", True),
    "claim.contact": (ADJUSTING_SIU, True),
    "claim.request_documents": (ADJUSTING_SIU, True),
    "claim.note": (ADJUSTING_SIU + ("intake_agent",), True),
    "flag.disposition": (ADJUSTING_SIU, True),
    "claim.refer_siu": (ADJUSTING, True),
    "siu.clear": (("siu_investigator",), True),
    "coverage.confirm": ("coverage_roles", True),
    "reserve.set": (ADJUSTING, True),
    "payout.request": (ADJUSTING, True),
    "approval.decide": (ADJUSTING, True),
    "claim.decline": ("decline_roles", True),
    "claim.withdraw": (ADJUSTING, True),
    "ai.assess": (("ai_assessor",) + ADJUSTING_SIU, False),
    "audit.read": (("auditor", "claims_manager", "claims_director"), False),
    "payout.settle": (("payments_rail",), False),
}


class ClaimsError(Exception):
    status = 400
    code = "bad_request"

    def __init__(self, message: str, code: Optional[str] = None):
        super().__init__(message)
        if code:
            self.code = code


class Forbidden(ClaimsError):
    status, code = 403, "forbidden"


class NotFound(ClaimsError):
    status, code = 404, "not_found"


class Conflict(ClaimsError):
    status, code = 409, "conflict"


class Invalid(ClaimsError):
    status, code = 422, "invalid"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def money(minor: int, currency: str) -> str:
    return f"{currency} {minor / 100:,.2f}"


class ClaimsService:
    def __init__(self, store: Store, config: ClaimsConfig, *,
                 policy_admin: Optional[PolicyAdmin] = None,
                 payments=None,
                 assessor: Optional[fraud_rules.Assessor] = None,
                 clock: Callable[[], datetime] = _utcnow):
        self.store = store
        self.config = config
        integrations = config.sections["integrations"]
        self.policy_admin = policy_admin or PolicyAdmin(
            integrations["policy_admin_connector"], seed=int(integrations["connector_seed"]))
        self.payments = payments or create_connector(
            integrations["payments_connector"], seed=int(integrations["connector_seed"]))
        self.assessor = assessor
        self.clock = clock

    # ------------------------------------------------------------------------------------
    # identity, permission, audit
    # ------------------------------------------------------------------------------------

    def _roles_for(self, action: str) -> tuple[str, ...]:
        roles, _ = PERMISSIONS[action]
        if isinstance(roles, str):
            return tuple(self.config.get("roles", roles))
        return roles

    def can(self, actor: dict[str, Any], action: str) -> bool:
        _, human_only = PERMISSIONS[action]
        if human_only and actor.get("kind") not in HUMAN:
            return False
        return actor.get("role") in self._roles_for(action)

    def require(self, actor: dict[str, Any], action: str, claim_id: Optional[str] = None
                ) -> None:
        if self.can(actor, action):
            return
        _, human_only = PERMISSIONS[action]
        agent = human_only and actor.get("kind") not in HUMAN
        reason = ("agents_cannot_decide" if agent else "role_not_permitted")
        # The denial is audited on its own, outside the refused call's transaction.
        self.store.append_audit(self._event(actor, "auth.denied", "claim", claim_id, claim_id,
                                            after={"attempted": action, "reason": reason}))
        if agent:
            raise Forbidden(f"{action} is a human decision: an agent identity may not do it",
                            "agents_cannot_decide")
        raise Forbidden(f"the {actor.get('role')} role may not {action}", "role_not_permitted")

    def _event(self, actor: dict[str, Any], action: str, object_type: str,
               object_id: Optional[str], claim_id: Optional[str], *,
               before: Any = None, after: Any = None, reason: Optional[str] = None
               ) -> dict[str, Any]:
        return {"event_id": _id("evt"), "at": iso(self.clock()), "action": action,
                "actor_id": actor.get("id"), "actor_kind": actor.get("kind"),
                "actor_role": actor.get("role"), "object_type": object_type,
                "object_id": object_id, "claim_id": claim_id, "before": before,
                "after": after, "reason": reason, "request_id": actor.get("request_id")}

    def _audit(self, actor, action, object_type, object_id, claim_id, **kw) -> None:
        self.store.append_audit(self._event(actor, action, object_type, object_id, claim_id,
                                            **kw))

    def _notify(self, claim: dict[str, Any], event: str, detail: Optional[dict] = None
                ) -> None:
        stage = customer_stage(claim)
        self.store.put("outbox", {
            "id": _id("out"), "claim_id": claim["id"], "claim_number": claim["number"],
            "policy_id": claim["policy_id"], "event": event, "stage": stage,
            "stage_label": STAGES[stage][0], "detail": detail or {},
            "created_at": iso(self.clock()), "seq": self.store.next_value("outbox")})

    # ------------------------------------------------------------------------------------
    # reads
    # ------------------------------------------------------------------------------------

    def _claim(self, claim_id: str) -> dict[str, Any]:
        claim = self.store.get("claim", claim_id)
        if claim is None:
            raise NotFound(f"no claim {claim_id}")
        return claim

    def _save(self, claim: dict[str, Any]) -> dict[str, Any]:
        claim["updated_at"] = iso(self.clock())
        return self.store.put("claim", claim)

    def staff(self) -> list[dict[str, Any]]:
        return self.store.list("staff")

    def lookup_policy(self, actor: dict[str, Any], policy_id: str) -> dict[str, Any]:
        self.require(actor, "claim.read")
        try:
            policy = self.policy_admin.policy(policy_id)
        except PolicyNotFound:
            raise NotFound(f"no policy {policy_id}") from None
        return {"policy": policy,
                "covered_causes": list(COVERED_CAUSES.get(policy["product"], ()))}

    def search_policies(self, actor: dict[str, Any], query: str) -> list[dict[str, Any]]:
        self.require(actor, "claim.read")
        query = str(query or "").strip()
        if len(query) < 2:
            return []
        rows = self.policy_admin.search(query)
        if not rows:
            try:
                rows = [self.policy_admin.policy(query)]
            except PolicyNotFound:
                rows = []
        return [{k: p[k] for k in ("id", "holder_name", "product", "status", "start_at",
                                   "end_at")} for p in rows[:20]]

    def queue(self, actor: dict[str, Any], *, queue: Optional[str] = None,
              state: Optional[str] = None, assignee: Optional[str] = None,
              include_closed: bool = False) -> list[dict[str, Any]]:
        self.require(actor, "claim.read")
        now = self.clock()
        filters = {k: v for k, v in (("queue", queue), ("state", state),
                                     ("assignee_id", assignee)) if v}
        rows = []
        for claim in self.store.list("claim", **filters):
            if not include_closed and claim["state"] not in OPEN_STATES:
                continue
            sla = sla_status(claim, now, self.config)
            rows.append({
                "id": claim["id"], "number": claim["number"], "state": claim["state"],
                "queue": claim["queue"], "severity": claim["triage"]["severity"],
                "holder_name": claim["holder_name"], "product": claim["coverage"]["product"],
                "cause": claim["loss"]["cause"], "loss_date": claim["loss"]["date"],
                "amount_claimed_minor": claim["loss"]["amount_claimed_minor"],
                "currency": claim["currency"], "fraud": fraud_rules.score(
                    claim["fraud"]["flags"]),
                "assignee_id": claim.get("assignee_id"),
                "assignee_name": claim.get("assignee_name"),
                "reported_at": claim["reported_at"], "sla": sla,
            })
        rows.sort(key=lambda r: r["sla"]["decision"]["due_at"])
        return rows

    def workspace(self, actor: dict[str, Any], claim_id: str) -> dict[str, Any]:
        self.require(actor, "claim.read", claim_id)
        claim = self._claim(claim_id)
        now = self.clock()
        documents = self.store.list("document", claim_id)
        payouts = [self._payout_view(p) for p in self.store.list("payout", claim_id)]
        approvals = self.store.list("approval", claim_id)
        notes = self.store.list("note", claim_id)
        actions = {a: self.can(actor, a) for a in PERMISSIONS}
        view = {
            "claim": claim,
            "sla": sla_status(claim, now, self.config),
            "fraud_score": fraud_rules.score(claim["fraud"]["flags"]),
            "documents": documents,
            "reserves": self.store.list("reserve", claim_id),
            "payouts": payouts,
            "approvals": [self._approval_view(a, actor) for a in approvals],
            "notes": [n for n in notes if n["kind"] != "ai_assessment"],
            "ai_assessments": [n for n in notes if n["kind"] == "ai_assessment"],
            "financials": self._financials(claim),
            "suggested_assignee": self.suggest_assignee(claim),
            "payout_blockers": self._payout_blockers(claim),
            "allowed": actions,
            "customer_view": self._portal_view(claim),
        }
        if self.can(actor, "audit.read"):
            view["audit"] = self.store.audit(claim_id)
        return view

    def approvals(self, actor: dict[str, Any], status: str = "pending"
                  ) -> list[dict[str, Any]]:
        self.require(actor, "claim.read")
        rows = []
        for approval in self.store.list("approval", status=status):
            claim = self._claim(approval["claim_id"])
            rows.append({**self._approval_view(approval, actor),
                         "claim_number": claim["number"], "holder_name": claim["holder_name"],
                         "currency": claim["currency"]})
        return rows

    def _approval_view(self, approval: dict[str, Any], actor: dict[str, Any]
                       ) -> dict[str, Any]:
        can, why = self._can_approve(actor, approval)
        return {**approval, "can_decide": can, "why_not": why}

    def _payout_view(self, payout: dict[str, Any]) -> dict[str, Any]:
        shown = dict(payout)
        account = str(shown.pop("payee_account", ""))
        shown["payee_account_masked"] = f"•••• {account[-4:]}" if account else ""
        return shown

    def _financials(self, claim: dict[str, Any]) -> dict[str, Any]:
        payouts = self.store.list("payout", claim["id"])
        committed = sum(p["amount_minor"] for p in payouts
                        if p["status"] in ("pending_approval", "submitted", "settled"))
        paid = sum(p["amount_minor"] for p in payouts if p["status"] == "settled")
        reserve = int(claim.get("reserve_minor") or 0)
        return {"currency": claim["currency"], "reserve_minor": reserve,
                "paid_minor": paid, "committed_minor": committed,
                "available_minor": max(0, reserve - committed),
                "excess_minor": claim["coverage"]["excess_minor"]}

    # ------------------------------------------------------------------------------------
    # FNOL
    # ------------------------------------------------------------------------------------

    def submit_fnol(self, actor: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
        self.require(actor, "fnol.submit")
        data = self._validate_fnol(payload)
        try:
            policy = self.policy_admin.policy(data["policy_id"])
        except PolicyNotFound:
            raise Invalid(f"no policy {data['policy_id']}: check the policy number",
                          "policy_not_found") from None
        if actor.get("kind") == "customer" and actor.get("policy_id") != policy["id"]:
            raise Forbidden("a customer reports a claim on their own policy only")
        now = self.clock()
        reported_at = data.get("reported_at") or iso(now)
        if data["loss"]["date"] > reported_at[:10]:
            raise Invalid("the loss date cannot be after the report date", "loss_in_future")
        with self.store.transaction():
            n = self.store.next_value("claim_number")
            claim_id = f"claim_{n:06d}"
            coverage = assess_coverage(policy, loss_date=data["loss"]["date"],
                                       cause=data["loss"]["cause"],
                                       excess_by_product=self.config.rule("excess_by_product"))
            claim: dict[str, Any] = {
                "id": claim_id, "claim_id": claim_id,
                "number": f"CLM-{reported_at[:4]}-{n:06d}",
                "policy_id": policy["id"], "customer_id": policy["customer_id"],
                "holder_name": policy["holder_name"], "currency": self.config.rule("currency"),
                "channel": data["channel"], "reported_at": reported_at,
                "reporter": data["reporter"], "loss": data["loss"],
                "payee": data.get("payee") or {},
                "extra_fields": data.get("extra_fields") or {},
                "coverage": coverage, "state": "triaged", "queue": None,
                "assignee_id": None, "assignee_name": None, "assignee_first_name": None,
                "reserve_minor": 0, "documents_requested": [],
                "fraud": {"flags": []}, "siu": None, "decision": None,
                "created_at": iso(now), "updated_at": iso(now), "synthetic": True,
            }
            prior = self._prior_claims(policy["id"], claim_id)
            flags = fraud_rules.run_rules(claim, policy, prior, self.config.sections["rules"])
            claim["fraud"]["flags"] = [{**f, "id": f"{claim_id}-F{i + 1}"}
                                       for i, f in enumerate(flags)]
            score = fraud_rules.score(claim["fraud"]["flags"])
            routed = triage(claim, coverage, score, self.config)
            claim["queue"] = routed["queue"]
            claim["triage"] = routed
            claim["sla"] = {**sla_due(reported_at, routed["queue"], self.config),
                            "first_contact_at": None, "decided_at": None, "alerts": []}
            self.store.put("claim", claim)
            self._audit(actor, "claim.fnol_received", "claim", claim_id, claim_id,
                        after={"number": claim["number"], "policy_id": policy["id"],
                               "channel": claim["channel"], "cause": data["loss"]["cause"],
                               "amount_claimed_minor": data["loss"]["amount_claimed_minor"]})
            self._audit(actor, "coverage.checked", "claim", claim_id, claim_id,
                        after={k: coverage[k] for k in ("in_force", "cause_covered", "clean",
                                                        "notes")})
            for flag in claim["fraud"]["flags"]:
                self._audit(actor, "fraud.flag_raised", "flag", flag["id"], claim_id,
                            after={"code": flag["code"], "weight": flag["weight"],
                                   "evidence": [e["ref"] for e in flag["evidence"]]})
            self._audit(actor, "claim.triaged", "claim", claim_id, claim_id,
                        after={"queue": routed["queue"], "severity": routed["severity"],
                               "reasons": routed["reasons"], "fraud_score": score["score"]})
            self._notify(claim, "claim.received")
            if self.config.rule("auto_assign"):
                suggestion = self.suggest_assignee(claim)
                if suggestion:
                    system = {"id": "system:auto-assign", "kind": "system", "role": "system"}
                    claim = self._assign(system, claim, suggestion["id"],
                                         reason="auto-assigned by queue and workload")
        return claim

    def _validate_fnol(self, payload: dict[str, Any]) -> dict[str, Any]:
        errors = []
        policy_id = str(payload.get("policy_id") or "").strip()
        if not policy_id:
            errors.append("policy_id: the policy number is required")
        loss = payload.get("loss") or {}
        cause = loss.get("cause")
        if cause not in CAUSES:
            errors.append(f"loss.cause: one of {', '.join(CAUSES)}")
        loss_date = str(loss.get("date") or "")
        try:
            datetime.strptime(loss_date, "%Y-%m-%d")
        except ValueError:
            errors.append("loss.date: a date (YYYY-MM-DD)")
        description = str(loss.get("description") or "").strip()
        if len(description) < 10:
            errors.append("loss.description: say what happened (10 characters or more)")
        amount = loss.get("amount_claimed_minor")
        if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0:
            errors.append("loss.amount_claimed_minor: a positive whole number of minor units")
        reporter = payload.get("reporter") or {}
        if not str(reporter.get("name") or "").strip():
            errors.append("reporter.name: who is reporting the loss")
        if not (str(reporter.get("email") or "").strip() or
                str(reporter.get("phone") or "").strip()):
            errors.append("reporter: an email or a phone number to reach them")
        channel = payload.get("channel") or "agent"
        if channel not in CHANNELS:
            errors.append(f"channel: one of {', '.join(CHANNELS)}")
        extra = payload.get("extra_fields") or {}
        for field in self.config.get("fields", "fnol_extra_fields"):
            if field.get("required") and not str(extra.get(field["key"]) or "").strip():
                errors.append(f"extra_fields.{field['key']}: {field['label']} is required")
        if errors:
            raise Invalid("; ".join(errors), "fnol_invalid")
        payee = payload.get("payee") or {}
        return {
            "policy_id": policy_id, "channel": channel,
            "reported_at": payload.get("reported_at"),
            "loss": {"date": loss_date, "cause": cause, "description": description[:4000],
                     "location": str(loss.get("location") or "")[:300],
                     "injury": bool(loss.get("injury")),
                     "police_reference": str(loss.get("police_reference") or "")[:60],
                     "amount_claimed_minor": amount},
            "reporter": {"name": str(reporter["name"]).strip()[:120],
                         "email": str(reporter.get("email") or "").strip()[:200],
                         "phone": str(reporter.get("phone") or "").strip()[:40],
                         "relationship": str(reporter.get("relationship") or "policyholder")},
            "payee": ({"name": str(payee.get("name") or "")[:120],
                       "account": str(payee.get("account") or "")[:34]}
                      if payee.get("account") else {}),
            "extra_fields": {str(k)[:64]: str(v)[:500] for k, v in extra.items()},
        }

    def _prior_claims(self, policy_id: str, claim_id: str) -> list[dict[str, Any]]:
        prior = list(self.policy_admin.prior_claims(policy_id))
        for other in self.store.list("claim", policy_id=policy_id):
            if other["id"] != claim_id:
                prior.append({"id": other["id"], "opened_at": other["reported_at"],
                              "cause": other["loss"]["cause"], "status": other["state"]})
        return prior

    # ------------------------------------------------------------------------------------
    # documents
    # ------------------------------------------------------------------------------------

    def add_document(self, actor: dict[str, Any], claim_id: str, *, kind: str,
                     filename: str, content: bytes,
                     declared_type: Optional[str] = None) -> dict[str, Any]:
        self.require(actor, "document.add", claim_id)
        claim = self._claim(claim_id)
        if actor.get("kind") == "customer" and actor.get("policy_id") != claim["policy_id"]:
            raise NotFound(f"no claim {claim_id}")
        if claim["state"] not in OPEN_STATES:
            raise Conflict(f"claim {claim['number']} is {claim['state']}: it takes no more "
                           "documents", "claim_closed")
        existing = self.store.list("document", claim_id)
        try:
            checked = check_document(
                kind=kind, filename=filename, content=content, declared_type=declared_type,
                allowed_types=list(self.config.rule("allowed_document_types")),
                max_bytes=self.config.max_document_bytes, existing_count=len(existing),
                max_per_claim=int(self.config.rule("max_documents_per_claim")))
        except DocumentRefused as refused:
            self._audit(actor, "document.refused", "claim", claim_id, claim_id,
                        after={"code": refused.code, "kind": kind, "size": len(content)})
            raise Invalid(str(refused), f"document_{refused.code}") from None
        with self.store.transaction():
            doc_id = _id("doc")
            document = {"id": doc_id, "claim_id": claim_id, "kind": checked.kind,
                        "filename": checked.filename, "media_type": checked.media_type,
                        "size": checked.size, "sha256": checked.sha256,
                        "uploaded_by": actor.get("id"), "uploaded_by_kind": actor.get("kind"),
                        "created_at": iso(self.clock())}
            self.store.put_blob(doc_id, content)
            self.store.put("document", document)
            self._audit(actor, "document.added", "document", doc_id, claim_id,
                        after={k: document[k] for k in ("kind", "filename", "media_type",
                                                        "size", "sha256")})
            for other in self.store.list("document", sha256=checked.sha256):
                if other["claim_id"] == claim_id or other["id"] == doc_id:
                    continue
                other_claim = self._claim(other["claim_id"])
                flag = fraud_rules.duplicate_document_flag(claim_id, {
                    "kind": checked.kind, "document_id": doc_id, "sha256": checked.sha256,
                    "other_document_id": other["id"],
                    "other_claim_number": other_claim["number"]})
                flag["id"] = f"{claim_id}-F{len(claim['fraud']['flags']) + 1}"
                claim["fraud"]["flags"].append(flag)
                self._audit(actor, "fraud.flag_raised", "flag", flag["id"], claim_id,
                            after={"code": flag["code"], "weight": flag["weight"],
                                   "evidence": [e["ref"] for e in flag["evidence"]]})
                break
            requested = list(claim.get("documents_requested") or [])
            if checked.kind in requested:
                requested.remove(checked.kind)
                claim["documents_requested"] = requested
                if not requested:
                    self._notify(claim, "claim.documents_received")
            self._save(claim)
        return document

    def document_content(self, actor: dict[str, Any], document_id: str
                         ) -> tuple[dict[str, Any], bytes]:
        document = self.store.get("document", document_id)
        if document is None:
            raise NotFound(f"no document {document_id}")
        self.require(actor, "document.read", document["claim_id"])
        self._audit(actor, "document.viewed", "document", document_id, document["claim_id"])
        return document, self.store.get_blob(document_id) or b""

    # ------------------------------------------------------------------------------------
    # assignment, contact, requests, notes
    # ------------------------------------------------------------------------------------

    def suggest_assignee(self, claim: dict[str, Any]) -> Optional[dict[str, Any]]:
        """The adjuster with the authority the claim's amount needs and the fewest open
        claims (ties by id): deterministic, explainable, never a black box."""
        amount = int(claim["loss"]["amount_claimed_minor"])
        queue = claim["queue"]
        if queue == "siu_review":
            wanted = ("siu_investigator",)
        else:
            wanted = tuple(r for r in AUTHORITY_ROLES
                           if self.config.payout_limit_minor(r) >= amount) or \
                (AUTHORITY_ROLES[-1],)
            if queue in ("complex", "coverage_review"):
                wanted = tuple(r for r in wanted if r != "adjuster") or wanted
        candidates = [s for s in self.store.list("staff")
                      if s["role"] in wanted and s.get("active", True) and s["kind"] == "user"]
        if not candidates:
            return None
        load = {s["id"]: 0 for s in candidates}
        for other in self.store.list("claim"):
            if other["state"] in OPEN_STATES and other.get("assignee_id") in load:
                load[other["assignee_id"]] += 1
        best = min(candidates, key=lambda s: (wanted.index(s["role"]), load[s["id"]], s["id"]))
        return {"id": best["id"], "name": best["name"], "role": best["role"],
                "open_claims": load[best["id"]],
                "why": f"{best['role'].replace('_', ' ')} with authority for this amount and "
                       f"the lightest open workload ({load[best['id']]} open)"}

    def assign(self, actor: dict[str, Any], claim_id: str, assignee_id: str,
               reason: str = "") -> dict[str, Any]:
        self.require(actor, "claim.assign", claim_id)
        with self.store.transaction():
            return self._assign(actor, self._claim(claim_id), assignee_id, reason=reason)

    def _assign(self, actor, claim, assignee_id, *, reason) -> dict[str, Any]:
        if claim["state"] not in OPEN_STATES:
            raise Conflict(f"claim {claim['number']} is {claim['state']}", "claim_closed")
        person = self.store.get("staff", assignee_id)
        if person is None or person["kind"] != "user" or \
                person["role"] not in ADJUSTING_SIU:
            raise Invalid("a claim is assigned to an adjuster or an SIU investigator",
                          "bad_assignee")
        before = claim.get("assignee_id")
        claim["assignee_id"] = person["id"]
        claim["assignee_name"] = person["name"]
        claim["assignee_first_name"] = person["name"].split(" ")[0]
        was = claim["state"]
        if was == "triaged":
            claim["state"] = "assigned"
        self._save(claim)
        self._audit(actor, "claim.assigned", "claim", claim["id"], claim["id"],
                    before={"assignee_id": before}, after={"assignee_id": person["id"]},
                    reason=reason or None)
        if was != claim["state"]:
            self._notify(claim, "claim.assigned")
        return claim

    def record_contact(self, actor: dict[str, Any], claim_id: str, summary: str
                       ) -> dict[str, Any]:
        self.require(actor, "claim.contact", claim_id)
        with self.store.transaction():
            claim = self._claim(claim_id)
            if claim["state"] not in OPEN_STATES:
                raise Conflict(f"claim {claim['number']} is {claim['state']}", "claim_closed")
            if not str(summary or "").strip():
                raise Invalid("say what was discussed", "summary_required")
            if not claim["sla"].get("first_contact_at"):
                claim["sla"]["first_contact_at"] = iso(self.clock())
            if claim["state"] in ("triaged", "assigned"):
                claim["state"] = "in_progress"
                self._notify(claim, "claim.in_review")
            self._save(claim)
            self._note(actor, claim_id, "contact", summary)
            self._audit(actor, "claim.contacted", "claim", claim_id, claim_id,
                        after={"first_contact_at": claim["sla"]["first_contact_at"]})
            return claim

    def request_documents(self, actor: dict[str, Any], claim_id: str, kinds: list[str],
                          message: str = "") -> dict[str, Any]:
        self.require(actor, "claim.request_documents", claim_id)
        bad = [k for k in kinds if k not in DOCUMENT_KINDS]
        if not kinds or bad:
            raise Invalid(f"ask for one or more of {', '.join(DOCUMENT_KINDS)}",
                          "bad_document_kind")
        with self.store.transaction():
            claim = self._claim(claim_id)
            if claim["state"] not in ("assigned", "in_progress", "referred_siu"):
                raise Conflict("documents are requested once the claim is being handled",
                               "invalid_transition")
            claim["documents_requested"] = sorted(set(claim.get("documents_requested") or [])
                                                  | set(kinds))
            if claim["state"] == "assigned":
                claim["state"] = "in_progress"
            self._save(claim)
            if message:
                self._note(actor, claim_id, "customer_message", message)
            self._audit(actor, "claim.documents_requested", "claim", claim_id, claim_id,
                        after={"kinds": claim["documents_requested"]})
            self._notify(claim, "claim.documents_requested",
                         {"kinds": claim["documents_requested"], "message": message[:500]})
            return claim

    def add_note(self, actor: dict[str, Any], claim_id: str, text: str) -> dict[str, Any]:
        self.require(actor, "claim.note", claim_id)
        self._claim(claim_id)
        if not str(text or "").strip():
            raise Invalid("a note needs text", "note_required")
        with self.store.transaction():
            note = self._note(actor, claim_id, "note", text)
            self._audit(actor, "claim.note_added", "note", note["id"], claim_id)
            return note

    def _note(self, actor, claim_id, kind, text) -> dict[str, Any]:
        return self.store.put("note", {
            "id": _id("note"), "claim_id": claim_id, "kind": kind,
            "text": str(text).strip()[:4000], "author_id": actor.get("id"),
            "author_kind": actor.get("kind"), "created_at": iso(self.clock())})

    # ------------------------------------------------------------------------------------
    # fraud: dispositions, SIU, AI assessment
    # ------------------------------------------------------------------------------------

    def disposition_flag(self, actor: dict[str, Any], claim_id: str, flag_id: str,
                         disposition: str, note: str) -> dict[str, Any]:
        self.require(actor, "flag.disposition", claim_id)
        if disposition not in fraud_rules.FLAG_DISPOSITIONS:
            raise Invalid("a flag is cleared or confirmed", "bad_disposition")
        if len(str(note or "").strip()) < 5:
            raise Invalid("say why (a short note)", "note_required")
        with self.store.transaction():
            claim = self._claim(claim_id)
            flag = next((f for f in claim["fraud"]["flags"] if f["id"] == flag_id), None)
            if flag is None:
                raise NotFound(f"no flag {flag_id} on this claim")
            before = flag["disposition"]
            flag.update(disposition=disposition, disposed_by=actor["id"],
                        disposed_at=iso(self.clock()), disposition_note=str(note).strip())
            self._save(claim)
            self._audit(actor, "fraud.flag_dispositioned", "flag", flag_id, claim_id,
                        before={"disposition": before}, after={"disposition": disposition},
                        reason=str(note).strip())
            return claim

    def refer_siu(self, actor: dict[str, Any], claim_id: str, reason: str) -> dict[str, Any]:
        self.require(actor, "claim.refer_siu", claim_id)
        if len(str(reason or "").strip()) < 5:
            raise Invalid("say why the claim goes to special investigations", "reason_required")
        with self.store.transaction():
            claim = self._claim(claim_id)
            if claim["state"] not in ("assigned", "in_progress"):
                raise Conflict(f"a {claim['state']} claim cannot be referred",
                               "invalid_transition")
            claim["state"] = "referred_siu"
            claim["siu"] = {"referred_by": actor["id"], "referred_at": iso(self.clock()),
                            "reason": str(reason).strip(), "outcome": None}
            self._save(claim)
            self._audit(actor, "claim.referred_siu", "claim", claim_id, claim_id,
                        reason=str(reason).strip())
            return claim

    def clear_siu(self, actor: dict[str, Any], claim_id: str, finding: str) -> dict[str, Any]:
        self.require(actor, "siu.clear", claim_id)
        if len(str(finding or "").strip()) < 5:
            raise Invalid("record the investigation's finding", "finding_required")
        with self.store.transaction():
            claim = self._claim(claim_id)
            if claim["state"] != "referred_siu":
                raise Conflict("only a referred claim is cleared", "invalid_transition")
            claim["state"] = "in_progress"
            claim["siu"] = {**(claim.get("siu") or {}), "outcome": "cleared",
                            "cleared_by": actor["id"], "cleared_at": iso(self.clock()),
                            "finding": str(finding).strip()}
            self._save(claim)
            self._audit(actor, "siu.cleared", "claim", claim_id, claim_id,
                        reason=str(finding).strip())
            return claim

    def assess_with_ai(self, actor: dict[str, Any], claim_id: str) -> dict[str, Any]:
        self.require(actor, "ai.assess", claim_id)
        if not self.config.rule("ai_assessment_enabled") or self.assessor is None:
            raise Conflict("the AI assessment is off for this install (rules."
                           "ai_assessment_enabled); the rule flags still apply",
                           "ai_assessment_off")
        claim = self._claim(claim_id)
        policy = self.policy_admin.policy(claim["policy_id"])
        evidence = fraud_rules.evidence_set(claim, policy, self.store.list("document", claim_id),
                                            self._prior_claims(policy["id"], claim_id))
        result = fraud_rules.run_assessment(self.assessor, evidence)
        with self.store.transaction():
            note = self.store.put("note", {
                "id": _id("ai"), "claim_id": claim_id, "kind": "ai_assessment",
                "assessment": result, "author_id": actor.get("id"),
                "author_kind": actor.get("kind"), "created_at": iso(self.clock()),
                "text": result.get("label", "")})
            self._audit(actor, "ai.assessment_recorded", "note", note["id"], claim_id,
                        after={"model": result.get("model"),
                               "prompt_hash": result.get("prompt_hash"),
                               "available": result.get("available"),
                               "recommendation": result.get("recommendation"),
                               "supported": result.get("supported"),
                               "total": result.get("total")})
        return note

    # ------------------------------------------------------------------------------------
    # coverage, reserves, payouts, approvals
    # ------------------------------------------------------------------------------------

    def confirm_coverage(self, actor: dict[str, Any], claim_id: str, note: str
                         ) -> dict[str, Any]:
        self.require(actor, "coverage.confirm", claim_id)
        if len(str(note or "").strip()) < 5:
            raise Invalid("say why the claim is covered", "note_required")
        with self.store.transaction():
            claim = self._claim(claim_id)
            claim["coverage"]["confirmed_by"] = actor["id"]
            claim["coverage"]["confirmed_note"] = str(note).strip()
            claim["coverage"]["confirmed_at"] = iso(self.clock())
            self._save(claim)
            self._audit(actor, "coverage.confirmed", "claim", claim_id, claim_id,
                        reason=str(note).strip())
            return claim

    def _required_role(self, kind: str, amount: int) -> Optional[str]:
        limit = (self.config.reserve_limit_minor if kind == "reserve"
                 else self.config.payout_limit_minor)
        return next((r for r in AUTHORITY_ROLES if limit(r) >= amount), None)

    def set_reserve(self, actor: dict[str, Any], claim_id: str, amount_minor: int,
                    reason: str) -> dict[str, Any]:
        self.require(actor, "reserve.set", claim_id)
        if isinstance(amount_minor, bool) or not isinstance(amount_minor, int) or \
                amount_minor < 0:
            raise Invalid("a reserve is a whole number of minor units, zero or more",
                          "bad_amount")
        if len(str(reason or "").strip()) < 5:
            raise Invalid("say why the reserve changes", "reason_required")
        with self.store.transaction():
            claim = self._claim(claim_id)
            if claim["state"] not in OPEN_STATES:
                raise Conflict(f"claim {claim['number']} is {claim['state']}", "claim_closed")
            committed = self._financials(claim)["committed_minor"]
            if amount_minor < committed:
                raise Invalid(f"the reserve cannot go below what is already paid or approved "
                              f"({money(committed, claim['currency'])})", "below_committed")
            if any(r["status"] == "pending_approval"
                   for r in self.store.list("reserve", claim_id)):
                raise Conflict("a reserve change is already waiting for approval",
                               "reserve_pending")
            own = self.config.reserve_limit_minor(actor["role"])
            record = {"id": _id("res"), "claim_id": claim_id, "amount_minor": amount_minor,
                      "previous_minor": int(claim.get("reserve_minor") or 0),
                      "reason": str(reason).strip(), "requested_by": actor["id"],
                      "created_at": iso(self.clock()), "approval_id": None}
            if amount_minor <= own:
                record["status"] = "applied"
                self.store.put("reserve", record)
                self._apply_reserve(actor, claim, record)
            else:
                needed = self._required_role("reserve", amount_minor)
                if needed is None:
                    raise Invalid("this reserve is above every configured authority limit",
                                  "above_all_authority")
                record["status"] = "pending_approval"
                approval = self._open_approval(actor, claim, "reserve", record, needed)
                record["approval_id"] = approval["id"]
                self.store.put("reserve", record)
                self._audit(actor, "reserve.requested", "reserve", record["id"], claim_id,
                            after={"amount_minor": amount_minor, "needs": needed},
                            reason=record["reason"])
            return record

    def _apply_reserve(self, actor, claim, record) -> None:
        before = claim.get("reserve_minor") or 0
        claim["reserve_minor"] = record["amount_minor"]
        self._save(claim)
        self._audit(actor, "reserve.set", "reserve", record["id"], claim["id"],
                    before={"reserve_minor": before},
                    after={"reserve_minor": record["amount_minor"]}, reason=record["reason"])

    def _payout_blockers(self, claim: dict[str, Any]) -> list[str]:
        blockers = []
        if claim["state"] != "in_progress":
            blockers.append(f"the claim is {claim['state'].replace('_', ' ')}; a payout is "
                            "requested while it is in progress")
        cov = claim["coverage"]
        if not cov["clean"] and not cov.get("confirmed_by"):
            blockers.append("coverage is not confirmed: " + "; ".join(cov["notes"]))
        for flag in claim["fraud"]["flags"]:
            if flag["disposition"] is None:
                blockers.append(f"fraud flag {flag['code']} waits for a disposition")
            elif flag["disposition"] == "confirmed":
                blockers.append(f"fraud flag {flag['code']} is confirmed")
        if not claim["sla"].get("first_contact_at"):
            blockers.append("no contact with the customer is recorded yet")
        return blockers

    def request_payout(self, actor: dict[str, Any], claim_id: str, *, amount_minor: int,
                       payee_name: str, payee_account: str, final: bool,
                       reason: str) -> dict[str, Any]:
        self.require(actor, "payout.request", claim_id)
        if isinstance(amount_minor, bool) or not isinstance(amount_minor, int) or \
                amount_minor <= 0:
            raise Invalid("a payout is a positive whole number of minor units", "bad_amount")
        if not str(payee_name or "").strip() or len(str(payee_account or "").strip()) < 8:
            raise Invalid("name the payee and their account (8 characters or more)",
                          "payee_required")
        if len(str(reason or "").strip()) < 5:
            raise Invalid("say what the payment is for", "reason_required")
        with self.store.transaction():
            claim = self._claim(claim_id)
            blockers = self._payout_blockers(claim)
            if blockers:
                raise Conflict("a payout cannot be requested yet: " + "; ".join(blockers),
                               "payout_blocked")
            fin = self._financials(claim)
            if amount_minor > fin["available_minor"]:
                raise Invalid(f"the payout is above the outstanding reserve "
                              f"({money(fin['available_minor'], claim['currency'])}); raise "
                              "the reserve first", "above_reserve")
            needed = self._required_role("payout", amount_minor)
            if needed is None:
                raise Invalid("this payout is above every configured authority limit",
                              "above_all_authority")
            payout = {"id": _id("pay"), "claim_id": claim_id, "amount_minor": amount_minor,
                      "currency": claim["currency"], "payee_name": str(payee_name).strip(),
                      "payee_account": str(payee_account).strip(), "final": bool(final),
                      "reason": str(reason).strip(), "status": "pending_approval",
                      "requested_by": actor["id"], "created_at": iso(self.clock()),
                      "approval_id": None, "rail_payout_id": None, "decline_reason": None,
                      "settled_at": None}
            approval = self._open_approval(actor, claim, "payout", payout, needed)
            payout["approval_id"] = approval["id"]
            self.store.put("payout", payout)
            self._audit(actor, "payout.requested", "payout", payout["id"], claim_id,
                        after={"amount_minor": amount_minor, "final": bool(final),
                               "needs": needed}, reason=payout["reason"])
            return self._payout_view(payout)

    def _open_approval(self, actor, claim, kind, subject, needed) -> dict[str, Any]:
        approval = {"id": _id("apv"), "claim_id": claim["id"], "kind": kind,
                    "subject_id": subject["id"], "amount_minor": subject["amount_minor"],
                    "currency": claim["currency"], "reason": subject["reason"],
                    "requested_by": actor["id"], "requested_at": iso(self.clock()),
                    "required_role": needed, "status": "pending", "decided_by": None,
                    "decided_at": None, "note": None, "created_at": iso(self.clock())}
        return self.store.put("approval", approval)

    def _can_approve(self, actor: dict[str, Any], approval: dict[str, Any]
                     ) -> tuple[bool, Optional[str]]:
        if approval["status"] != "pending":
            return False, f"already {approval['status']}"
        if actor.get("kind") not in HUMAN:
            return False, "an agent identity never approves"
        if actor.get("role") not in ADJUSTING:
            return False, "your role holds no approval authority"
        if actor.get("id") == approval["requested_by"]:
            return False, "the requester cannot approve their own request (four eyes)"
        limit = (self.config.reserve_limit_minor if approval["kind"] == "reserve"
                 else self.config.payout_limit_minor)(actor["role"])
        if approval["amount_minor"] > limit:
            return False, (f"above your {approval['kind']} authority "
                           f"({money(limit, approval['currency'])}); needs a "
                           f"{approval['required_role'].replace('_', ' ')}")
        return True, None

    def decide_approval(self, actor: dict[str, Any], approval_id: str, decision: str,
                        note: str = "") -> dict[str, Any]:
        approval = self.store.get("approval", approval_id)
        if approval is None:
            raise NotFound(f"no approval {approval_id}")
        self.require(actor, "approval.decide", approval["claim_id"])
        if decision not in ("approve", "reject"):
            raise Invalid("decide approve or reject", "bad_decision")
        can, why = self._can_approve(actor, approval)
        if not can:
            self._audit(actor, "approval.refused", "approval", approval_id,
                        approval["claim_id"], after={"why": why})
            if approval["status"] != "pending":
                raise Conflict(why, "already_decided")
            raise Forbidden(why, "not_your_authority")
        if decision == "reject" and len(str(note or "").strip()) < 5:
            raise Invalid("say why it is rejected", "note_required")
        with self.store.transaction():
            claim = self._claim(approval["claim_id"])
            approval.update(status="approved" if decision == "approve" else "rejected",
                            decided_by=actor["id"], decided_at=iso(self.clock()),
                            note=str(note or "").strip() or None)
            self.store.put("approval", approval)
            self._audit(actor, f"approval.{approval['status']}", "approval", approval_id,
                        claim["id"], after={"kind": approval["kind"],
                                            "amount_minor": approval["amount_minor"]},
                        reason=approval["note"])
            if approval["kind"] == "reserve":
                record = self.store.get("reserve", approval["subject_id"])
                record["status"] = "applied" if decision == "approve" else "rejected"
                self.store.put("reserve", record)
                if decision == "approve":
                    self._apply_reserve(actor, claim, record)
            else:
                payout = self.store.get("payout", approval["subject_id"])
                if decision == "reject":
                    payout["status"] = "rejected"
                    self.store.put("payout", payout)
                else:
                    if self._payout_blockers(claim):
                        raise Conflict("the claim changed since the request: "
                                       + "; ".join(self._payout_blockers(claim)),
                                       "payout_blocked")
                    self._submit_payout(actor, claim, payout)
            return approval

    def _submit_payout(self, actor, claim, payout) -> None:
        try:
            sent = self.payments.call(
                "create_payout", idempotency_key=payout["id"],
                payee_name=payout["payee_name"], payee_account=payout["payee_account"],
                amount_minor=payout["amount_minor"], currency=payout["currency"],
                reference=claim["number"], requested_at=iso(self.clock())[:10])
        except OperationFailed as error:
            payout.update(status="declined", decline_reason=f"rail_{error.code}")
            sent = None
        if sent is not None:
            payout["rail_payout_id"] = sent["id"]
            payout["status"] = sent["status"]
            payout["decline_reason"] = sent.get("decline_reason")
        self.store.put("payout", payout)
        if payout["status"] == "submitted":
            self._audit(actor, "payout.submitted", "payout", payout["id"], claim["id"],
                        after={"rail_payout_id": payout["rail_payout_id"],
                               "amount_minor": payout["amount_minor"]})
            if payout["final"]:
                claim["state"] = "payment_pending"
                claim["sla"]["decided_at"] = iso(self.clock())
                claim["decision"] = {"outcome": "pay", "by": actor["id"],
                                     "at": iso(self.clock())}
            self._save(claim)
            self._notify(claim, "claim.payment_sent",
                         {"amount_minor": payout["amount_minor"],
                          "currency": payout["currency"]})
        else:
            self._audit(actor, "payout.declined", "payout", payout["id"], claim["id"],
                        after={"decline_reason": payout["decline_reason"]})

    def settle_payout(self, actor: dict[str, Any], payout_id: str) -> dict[str, Any]:
        """The rail's confirmation (a webhook in production; the sandbox's settle here)."""
        self.require(actor, "payout.settle")
        with self.store.transaction():
            payout = self.store.get("payout", payout_id)
            if payout is None:
                raise NotFound(f"no payout {payout_id}")
            if payout["status"] != "submitted":
                raise Conflict(f"payout is {payout['status']}", "invalid_transition")
            settled = self.payments.call("settle_payout", payout_id=payout["rail_payout_id"],
                                         settled_at=iso(self.clock())[:10])
            payout.update(status="settled", settled_at=iso(self.clock()))
            self.store.put("payout", payout)
            claim = self._claim(payout["claim_id"])
            self._audit(actor, "payout.settled", "payout", payout_id, claim["id"],
                        after={"rail_status": settled["status"]})
            if payout["final"] and claim["state"] == "payment_pending":
                claim["state"] = "settled"
                claim["reserve_minor"] = self._financials(claim)["paid_minor"]
                self._audit(actor, "claim.settled", "claim", claim["id"], claim["id"],
                            after={"paid_minor": claim["reserve_minor"]})
            self._save(claim)
            self._notify(claim, "claim.payment_settled",
                         {"amount_minor": payout["amount_minor"],
                          "currency": payout["currency"]})
            return self._payout_view(payout)

    # ------------------------------------------------------------------------------------
    # closing without payment
    # ------------------------------------------------------------------------------------

    def decline(self, actor: dict[str, Any], claim_id: str, reason_code: str, note: str
                ) -> dict[str, Any]:
        self.require(actor, "claim.decline", claim_id)
        if reason_code not in DECLINE_REASONS:
            raise Invalid(f"a decline reason is one of {', '.join(DECLINE_REASONS)}",
                          "bad_reason")
        if len(str(note or "").strip()) < 10:
            raise Invalid("explain the decision (it is written to the customer)",
                          "note_required")
        return self._close(actor, claim_id, "declined", reason_code, note)

    def withdraw(self, actor: dict[str, Any], claim_id: str, note: str) -> dict[str, Any]:
        self.require(actor, "claim.withdraw", claim_id)
        if len(str(note or "").strip()) < 5:
            raise Invalid("record who asked to withdraw and when", "note_required")
        return self._close(actor, claim_id, "withdrawn", "customer_withdrew", note)

    def _close(self, actor, claim_id, state, reason_code, note) -> dict[str, Any]:
        with self.store.transaction():
            claim = self._claim(claim_id)
            if claim["state"] not in ("triaged", "assigned", "in_progress", "referred_siu"):
                raise Conflict(f"a {claim['state']} claim cannot be {state}",
                               "invalid_transition")
            if any(p["status"] in ("pending_approval", "submitted")
                   for p in self.store.list("payout", claim_id)):
                raise Conflict("a payout is in flight; resolve it first", "payout_in_flight")
            before = claim["state"]
            claim["state"] = state
            claim["decision"] = {"outcome": state, "reason_code": reason_code,
                                 "note": str(note).strip(), "by": actor["id"],
                                 "at": iso(self.clock())}
            claim["sla"]["decided_at"] = iso(self.clock())
            released = claim.get("reserve_minor") or 0
            claim["reserve_minor"] = self._financials(claim)["paid_minor"]
            self._save(claim)
            self._audit(actor, f"claim.{state}", "claim", claim_id, claim_id,
                        before={"state": before, "reserve_minor": released},
                        after={"state": state, "reserve_minor": claim["reserve_minor"],
                               "reason_code": reason_code}, reason=str(note).strip())
            self._notify(claim, f"claim.{state}")
            return claim

    # ------------------------------------------------------------------------------------
    # SLA sweep, audit, portal
    # ------------------------------------------------------------------------------------

    def sla_sweep(self) -> list[dict[str, Any]]:
        """Run by the scheduler (and Vigil). Idempotent: each timer alerts once per status."""
        system = {"id": "system:sla", "kind": "system", "role": "system"}
        now = self.clock()
        raised = []
        for claim in self.store.list("claim"):
            if claim["state"] not in OPEN_STATES:
                continue
            status = sla_status(claim, now, self.config)
            for timer in ("first_contact", "decision"):
                state = status[timer]["status"]
                tag = f"{timer}:{state}"
                if state in ("at_risk", "breached") and tag not in claim["sla"]["alerts"]:
                    with self.store.transaction():
                        claim["sla"]["alerts"].append(tag)
                        self._save(claim)
                        self._audit(system, f"sla.{state}", "claim", claim["id"], claim["id"],
                                    after={"timer": timer, "due_at": status[timer]["due_at"]})
                    raised.append({"claim_id": claim["id"], "number": claim["number"],
                                   "timer": timer, "status": state,
                                   "assignee_id": claim.get("assignee_id")})
        return raised

    def audit_trail(self, actor: dict[str, Any], claim_id: Optional[str] = None
                    ) -> dict[str, Any]:
        self.require(actor, "audit.read", claim_id)
        events = self.store.audit(claim_id)
        full = self.store.audit()
        ok, bad = verify_chain(full)
        return {"events": events, "chain_ok": ok, "first_bad_seq": bad,
                "total_events": len(full)}

    def _portal_view(self, claim: dict[str, Any]) -> dict[str, Any]:
        timeline = [{"at": o["created_at"], "stage": o["stage"], "label": o["stage_label"],
                     "event": o["event"]}
                    for o in sorted(self.store.list("outbox", claim["id"]),
                                    key=lambda o: o["seq"])]
        return claim_status(claim, self.store.list("payout", claim["id"]),
                            self.store.list("document", claim["id"]), timeline)

    def portal_status(self, claim_number: str, policy_number: str) -> dict[str, Any]:
        """The customer-facing status, verified by claim number AND policy number. A wrong
        pair answers exactly like a missing claim (no enumeration)."""
        rows = self.store.list("claim", number=str(claim_number).strip().upper())
        claim = rows[0] if rows else None
        if claim is None or claim["policy_id"] != str(policy_number).strip():
            raise NotFound("no claim matches that claim number and policy number")
        return self._portal_view(claim)

    def portal_claims_for_policy(self, policy_number: str) -> list[dict[str, Any]]:
        return [self._portal_view(c)
                for c in self.store.list("claim", policy_id=str(policy_number).strip())]

    def portal_events(self, after_seq: int = 0, limit: int = 100) -> list[dict[str, Any]]:
        rows = sorted((o for o in self.store.list("outbox") if o["seq"] > after_seq),
                      key=lambda o: o["seq"])
        return rows[:max(1, min(500, limit))]
