"""Ambient AI SRE Incident Squad Orchestrator & Diagram-First Projection (BOSSAPP-910).

Extends BOSS's existing incident response & incident squad architecture
(`incident_response.py`, `incident_squad.py`, `incident_squad_demo.py`,
`sre_postmortem.py`, `change_correlation.py`) with:

1. Five-seat governed squad formation (SRE Lead, Investigator, App Engineer,
   Reviewer/Critic, Scribe) with explicit worker lease (TTL + heartbeat) and
   BudgetReservation (quote → reserve → consume → release).
2. KG-backed root-cause analysis (`failing route → endpoint → symbols & tables
   ∩ serving release diff commits`) plus past-incident error-signature recall
   where recalled learnings are explicitly treated as *hypotheses* until
   corroborated against live evidence.
3. Mitigate-first execution behind environment policy & tier-1 rate guard:
   * Staging rollback/restart is automatic (A3, reported).
   * Production rollback/restart raises an explicit amber ``Needs you`` approval
     card carrying the rollback plan and recorded critic dissent (unless policy
     explicitly permits production auto-mitigation).
   * Enforces ``≤ 1`` tier-1 mitigation action per service per 15 minutes.
   * Failed post-mitigation verification automatically **undoes** the mitigation
     (with its own ChangeSet & ResourceReceipt) and **escalates** visibly.
4. Diagram-first projection (`build_incident_flow_diagram`):
   Visibility is a DIAGRAM, not text — every node label is strictly ``≤ 4 words``,
   dissent is projected as a split arrow (`dissent=True`), human decisions are
   amber ``needs_you`` nodes with one action button, and rich details (evidence,
   rationale, thread, receipts, postmortem, hardening items) sit one click away
   in each node/edge's `detail` payload.
5. Deterministic Order API D2 rehearsal runner (`run_order_api_incident_rehearsal`)
   integrating the 5 policy-guarded SRE adapters (`sre_adapters.py`).
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Mapping, Optional
from uuid import uuid4

from ..connectors.sre_adapters import (
    AdapterPolicy,
    NormalizedAlert,
    ReceiptLedger,
    SREActionReceipt,
    SREAdapterRegistry,
)

# Canonical Order API D2 constants (aligned with incident_squad_demo.py)
ORDER_API_SERVICE = "order-api"
ORDER_API_REPO = "boss-demo/order-api"
ORDER_API_ROUTE = "POST /orders"
ORDER_API_SERVING_SHA = "6bf2672e41c0a9d35b7f18c2e6d4a0b9c3f1e852"
ORDER_API_PREVIOUS_SHA = "2c41a9e07d5b3f8e1a6c9d2b4e7f0a3c5d8b1e96"
ORDER_API_COUPON_SHA = "9d1e7b3a52c84f06e9b1d7a3c5f2e8b0d4a6c193"

STAGING_ENVIRONMENTS = frozenset({"staging", "stage", "preview", "dev", "development", "qa", "sandbox", "test"})
TIER1_MITIGATION_ACTIONS = frozenset({"rollback", "restart"})
TIER1_COOLDOWN_SECONDS = 15 * 60  # ≤ 1 tier-1 mitigation per service per 15 minutes
MAX_NODE_WORDS = 4
MAX_EDGE_WORDS = 3


def _utc_now(now: Optional[datetime] = None) -> datetime:
    ts = now or datetime.now(timezone.utc)
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts


def clamp_words(label: str, max_words: int = MAX_NODE_WORDS) -> str:
    """Enforce strict word-count budget for flow-diagram node/edge labels."""
    words = [w for w in str(label or "").strip().split() if w]
    if not words:
        return "Step"
    return " ".join(words[:max_words])


def _hash_payload(payload: Mapping[str, Any]) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


# ── Governance primitives (Lease, BudgetReservation, ChangeSet, ResourceReceipt) ─────────────

@dataclass
class SquadLease:
    """Worker/squad job lease with TTL and heartbeat tracking."""

    lease_id: str
    holder: str
    incident_id: str
    acquired_at: datetime
    ttl_seconds: int = 300
    expires_at: datetime = field(init=False)
    heartbeats: list[str] = field(default_factory=list)
    released_at: Optional[datetime] = None

    def __post_init__(self) -> None:
        self.expires_at = self.acquired_at + timedelta(seconds=self.ttl_seconds)
        self.heartbeats.append(self.acquired_at.isoformat())

    def heartbeat(self, now: Optional[datetime] = None) -> None:
        ts = _utc_now(now)
        self.expires_at = ts + timedelta(seconds=self.ttl_seconds)
        self.heartbeats.append(ts.isoformat())

    def release(self, now: Optional[datetime] = None) -> None:
        self.released_at = _utc_now(now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "lease_id": self.lease_id,
            "holder": self.holder,
            "incident_id": self.incident_id,
            "acquired_at": self.acquired_at.isoformat(),
            "ttl_seconds": self.ttl_seconds,
            "expires_at": self.expires_at.isoformat(),
            "heartbeat_count": len(self.heartbeats),
            "released_at": self.released_at.isoformat() if self.released_at else None,
        }


@dataclass
class BudgetReservation:
    """Budget quote → reserve → consume → release envelope preceding spendy work."""

    reservation_id: str
    incident_id: str
    quoted_usd: float
    reserved_usd: float
    consumed_usd: float = 0.0
    released_usd: float = 0.0
    status: str = "reserved"  # reserved | consumed | released

    def consume(self, amount_usd: float) -> None:
        amount = max(0.0, float(amount_usd))
        if self.consumed_usd + amount > self.reserved_usd + 1e-9:
            raise ValueError(
                f"Budget reservation {self.reservation_id} exceeded: "
                f"attempted {self.consumed_usd + amount:.4f} > reserved {self.reserved_usd:.4f}"
            )
        self.consumed_usd = round(self.consumed_usd + amount, 4)

    def settle(self) -> None:
        self.released_usd = round(max(0.0, self.reserved_usd - self.consumed_usd), 4)
        self.status = "released" if self.released_usd > 0 else "consumed"

    def to_dict(self) -> dict[str, Any]:
        return {
            "reservation_id": self.reservation_id,
            "incident_id": self.incident_id,
            "quoted_usd": round(self.quoted_usd, 4),
            "reserved_usd": round(self.reserved_usd, 4),
            "consumed_usd": round(self.consumed_usd, 4),
            "released_usd": round(self.released_usd, 4),
            "status": self.status,
        }


@dataclass(frozen=True)
class RollbackPlan:
    """Explicit undo/rollback plan required on every provider/deployment write."""

    action: str
    target_service: str
    environment: str
    revert_to_ref: str
    previous_ref: str
    verification_steps: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "target_service": self.target_service,
            "environment": self.environment,
            "revert_to_ref": self.revert_to_ref,
            "previous_ref": self.previous_ref,
            "verification_steps": list(self.verification_steps),
        }


@dataclass(frozen=True)
class ChangeSet:
    """Canonical ChangeSet representing a provider/deployment write."""

    changeset_id: str
    incident_id: str
    provider: str
    operation: str
    service: str
    environment: str
    target_ref: str
    rollback_plan: RollbackPlan
    approved_by: Optional[str] = None
    autonomy_level: str = "A2"

    def to_dict(self) -> dict[str, Any]:
        return {
            "changeset_id": self.changeset_id,
            "incident_id": self.incident_id,
            "provider": self.provider,
            "operation": self.operation,
            "service": self.service,
            "environment": self.environment,
            "target_ref": self.target_ref,
            "rollback_plan": self.rollback_plan.to_dict(),
            "approved_by": self.approved_by,
            "autonomy_level": self.autonomy_level,
        }


@dataclass(frozen=True)
class ResourceReceipt:
    """Canonical ResourceReceipt with unique dedupe_key for every provider action."""

    receipt_id: str
    dedupe_key: str
    changeset_id: str
    provider: str
    operation: str
    status: str
    payload_hash: str
    summary: str
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "dedupe_key": self.dedupe_key,
            "changeset_id": self.changeset_id,
            "provider": self.provider,
            "operation": self.operation,
            "status": self.status,
            "payload_hash": self.payload_hash,
            "summary": self.summary,
            "created_at": self.created_at,
        }


# ── Knowledge Graph & RCA Models ─────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class CodeGraphEndpoint:
    route: str
    handler: str
    symbols: list[str]
    files: list[str]
    tables: list[str]


@dataclass(frozen=True)
class ReleaseDiffCommit:
    sha: str
    message: str
    files_changed: list[str]
    symbols_changed: list[str]


@dataclass(frozen=True)
class PastIncidentPrecedent:
    precedent_id: str
    service: str
    route: str
    error_signature: str
    root_cause: str
    mitigation_worked: str
    fix_summary: str
    occurred_at: str


@dataclass
class KnowledgeGraphSnapshot:
    """In-memory / bridgeable KG slice for deterministic RCA & postmortem writes."""

    service: str
    repo: str
    serving_sha: str
    previous_healthy_sha: str
    endpoints: list[CodeGraphEndpoint] = field(default_factory=list)
    release_diff: list[ReleaseDiffCommit] = field(default_factory=list)
    past_incidents: list[PastIncidentPrecedent] = field(default_factory=list)
    log_signatures: list[dict[str, Any]] = field(default_factory=list)
    postmortems_written: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class RecalledLearning:
    """A past-incident learning explicitly treated as a hypothesis until corroborated."""

    precedent_id: str
    error_signature: str
    similarity: float
    proposed_mitigation: str
    status: str = "hypothesis"  # hypothesis | corroborated | refuted
    corroborating_evidence: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "precedent_id": self.precedent_id,
            "error_signature": self.error_signature,
            "similarity": round(self.similarity, 3),
            "proposed_mitigation": self.proposed_mitigation,
            "status": self.status,
            "corroborating_evidence": list(self.corroborating_evidence),
        }


@dataclass
class RCAFinding:
    route: str
    endpoint_handler: str
    implicated_symbols: list[str]
    implicated_tables: list[str]
    implicated_commits: list[str]
    log_signature: Optional[str]
    recalled_learning: Optional[RecalledLearning]
    confidence: float
    summary: str
    evidence: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "route": self.route,
            "endpoint_handler": self.endpoint_handler,
            "implicated_symbols": list(self.implicated_symbols),
            "implicated_tables": list(self.implicated_tables),
            "implicated_commits": list(self.implicated_commits),
            "log_signature": self.log_signature,
            "recalled_learning": self.recalled_learning.to_dict() if self.recalled_learning else None,
            "confidence": round(self.confidence, 3),
            "summary": self.summary,
            "evidence": list(self.evidence),
        }


# ── Squad Seats, Dissent, Mitigation, Policy, Rate Guard, Postmortem ────────────────────────

@dataclass(frozen=True)
class SquadMember:
    seat: str  # SRE Lead | Investigator | App Engineer | Reviewer | Scribe
    party: str
    role: str
    responsibility: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "seat": self.seat,
            "party": self.party,
            "role": self.role,
            "responsibility": self.responsibility,
        }


DEFAULT_SQUAD_MEMBERS: tuple[SquadMember, ...] = (
    SquadMember("SRE Lead", "agent:sre", "SRE", "Lease, severity, mitigation, verification, comms"),
    SquadMember("Investigator", "agent:operations_engineer", "Operations Engineer", "KG-backed RCA & precedent recall"),
    SquadMember("App Engineer", "agent:backend_engineer", "Backend Engineer", "Confirm fault, author fix PR + regression test"),
    SquadMember("Reviewer", "agent:adversarial_reviewer", "Adversarial Reviewer", "Challenge plan, vote, record dissent"),
    SquadMember("Scribe", "agent:scribe", "SRE Scribe", "Write postmortem to KG & file hardening items"),
)


@dataclass(frozen=True)
class DissentRecord:
    party: str
    seat: str
    stance: str  # reject | concern
    reason: str
    named_risk: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "party": self.party,
            "seat": self.seat,
            "stance": self.stance,
            "reason": self.reason,
            "named_risk": self.named_risk,
        }


@dataclass
class MitigationProposal:
    action: str  # rollback | restart | fix_forward
    service: str
    environment: str
    target_ref: str
    previous_ref: str
    rationale: str
    rollback_plan: RollbackPlan
    votes: dict[str, str] = field(default_factory=dict)
    dissent: list[DissentRecord] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "service": self.service,
            "environment": self.environment,
            "target_ref": self.target_ref,
            "previous_ref": self.previous_ref,
            "rationale": self.rationale,
            "rollback_plan": self.rollback_plan.to_dict(),
            "votes": dict(self.votes),
            "dissent": [d.to_dict() for d in self.dissent],
        }


@dataclass
class ApprovalCard:
    decision_id: str
    question: str
    recommended_action: str
    action_button_label: str
    rollback_plan: RollbackPlan
    votes_summary: str
    dissent: list[DissentRecord] = field(default_factory=list)
    status: str = "pending"  # pending | approved | rejected
    decided_by: Optional[str] = None
    decided_at: Optional[str] = None
    note: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision_id": self.decision_id,
            "question": self.question,
            "recommended_action": self.recommended_action,
            "action_button_label": self.action_button_label,
            "rollback_plan": self.rollback_plan.to_dict(),
            "votes_summary": self.votes_summary,
            "dissent": [d.to_dict() for d in self.dissent],
            "status": self.status,
            "decided_by": self.decided_by,
            "decided_at": self.decided_at,
            "note": self.note,
        }


@dataclass
class MitigationExecution:
    action: str
    autonomy_level: str
    automatic: bool
    reported: bool
    changeset: ChangeSet
    receipt: ResourceReceipt
    reverted: bool = False
    undo_changeset: Optional[ChangeSet] = None
    undo_receipt: Optional[ResourceReceipt] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "autonomy_level": self.autonomy_level,
            "automatic": self.automatic,
            "reported": self.reported,
            "changeset": self.changeset.to_dict(),
            "receipt": self.receipt.to_dict(),
            "reverted": self.reverted,
            "undo_changeset": self.undo_changeset.to_dict() if self.undo_changeset else None,
            "undo_receipt": self.undo_receipt.to_dict() if self.undo_receipt else None,
        }


@dataclass(frozen=True)
class VerificationResult:
    status: str  # recovered | failed
    error_rate_pct: float
    baseline_pct: float
    requests_checked: int
    summary: str
    checked_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "error_rate_pct": self.error_rate_pct,
            "baseline_pct": self.baseline_pct,
            "requests_checked": self.requests_checked,
            "summary": self.summary,
            "checked_at": self.checked_at,
        }


@dataclass(frozen=True)
class FixPullRequest:
    pr_ref: str
    title: str
    author: str
    files_changed: list[str]
    regression_test: str
    changeset: ChangeSet
    receipt: ResourceReceipt

    def to_dict(self) -> dict[str, Any]:
        return {
            "pr_ref": self.pr_ref,
            "title": self.title,
            "author": self.author,
            "files_changed": list(self.files_changed),
            "regression_test": self.regression_test,
            "changeset": self.changeset.to_dict(),
            "receipt": self.receipt.to_dict(),
        }


@dataclass(frozen=True)
class HardeningItem:
    item_id: str
    title: str
    category: str
    service: str
    priority: str
    rationale: str
    evidence_refs: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "item_id": self.item_id,
            "title": self.title,
            "category": self.category,
            "service": self.service,
            "priority": self.priority,
            "rationale": self.rationale,
            "evidence_refs": list(self.evidence_refs),
        }


@dataclass(frozen=True)
class PostmortemRecord:
    postmortem_id: str
    incident_id: str
    service: str
    environment: str
    author: str
    root_cause: str
    mitigation_summary: str
    verification_summary: str
    kg_precedent_id: str
    hardening_items: list[HardeningItem]
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "postmortem_id": self.postmortem_id,
            "incident_id": self.incident_id,
            "service": self.service,
            "environment": self.environment,
            "author": self.author,
            "root_cause": self.root_cause,
            "mitigation_summary": self.mitigation_summary,
            "verification_summary": self.verification_summary,
            "kg_precedent_id": self.kg_precedent_id,
            "hardening_items": [h.to_dict() for h in self.hardening_items],
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class EscalationRecord:
    escalation_id: str
    reason: str
    triggered_by: str
    auto_undone: bool
    undo_receipt_id: Optional[str]
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "escalation_id": self.escalation_id,
            "reason": self.reason,
            "triggered_by": self.triggered_by,
            "auto_undone": self.auto_undone,
            "undo_receipt_id": self.undo_receipt_id,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class AuditEvent:
    event_id: str
    kind: str
    actor: str
    summary: str
    at: str
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "kind": self.kind,
            "actor": self.actor,
            "summary": self.summary,
            "at": self.at,
            "detail": dict(self.detail),
        }


@dataclass(frozen=True)
class EnvironmentMitigationPolicy:
    """Deterministic environment mitigation policy."""

    staging_autonomy_level: str = "A3"
    production_autonomy_level: str = "A2"
    allow_staging_auto_mitigation: bool = True
    allow_prod_auto_mitigation: bool = False
    tier1_cooldown_seconds: int = TIER1_COOLDOWN_SECONDS

    def is_staging(self, environment: str) -> bool:
        return str(environment or "").strip().lower() in STAGING_ENVIRONMENTS

    def allows_auto_mitigation(self, environment: str) -> bool:
        if self.is_staging(environment):
            return self.allow_staging_auto_mitigation
        return self.allow_prod_auto_mitigation

    def autonomy_level_for(self, environment: str) -> str:
        if self.is_staging(environment):
            return self.staging_autonomy_level
        return self.production_autonomy_level


class Tier1ActionRateGuard:
    """Enforces ≤ 1 tier-1 mitigation action (rollback/restart) per service per 15 minutes."""

    def __init__(self, cooldown_seconds: int = TIER1_COOLDOWN_SECONDS) -> None:
        self.cooldown_seconds = int(cooldown_seconds)
        self._history: dict[str, list[tuple[datetime, str, str]]] = {}

    def check(self, service: str, action: str, *, now: Optional[datetime] = None) -> tuple[bool, Optional[str]]:
        if action not in TIER1_MITIGATION_ACTIONS:
            return True, None
        ts = _utc_now(now)
        window_start = ts - timedelta(seconds=self.cooldown_seconds)
        recent = [entry for entry in self._history.get(service, []) if entry[0] > window_start]
        self._history[service] = recent
        if recent:
            last_ts, last_action, last_incident = recent[-1]
            remaining = int(max(1, (last_ts + timedelta(seconds=self.cooldown_seconds) - ts).total_seconds()))
            return (
                False,
                f"Tier-1 rate limit for '{service}': already executed '{last_action}' "
                f"(incident {last_incident}) within 15 min window ({remaining}s remaining).",
            )
        return True, None

    def record(self, service: str, action: str, incident_id: str, *, now: Optional[datetime] = None) -> None:
        if action not in TIER1_MITIGATION_ACTIONS:
            return
        ts = _utc_now(now)
        self._history.setdefault(service, []).append((ts, action, incident_id))


@dataclass
class IncidentSquadRun:
    """Complete auditable state of an AI SRE incident squad run."""

    incident_id: str
    service: str
    environment: str
    severity: str
    alert: NormalizedAlert
    autonomy_level: str
    status: str  # in_progress | needs_you | resolved | reverted_and_escalated | rate_limited | held
    squad: list[SquadMember]
    lease: SquadLease
    budget: BudgetReservation
    rca: Optional[RCAFinding] = None
    proposal: Optional[MitigationProposal] = None
    approval_card: Optional[ApprovalCard] = None
    mitigation: Optional[MitigationExecution] = None
    verification: Optional[VerificationResult] = None
    fix_pr: Optional[FixPullRequest] = None
    postmortem: Optional[PostmortemRecord] = None
    escalation: Optional[EscalationRecord] = None
    adapter_receipts: list[SREActionReceipt] = field(default_factory=list)
    resource_receipts: list[ResourceReceipt] = field(default_factory=list)
    thread: list[dict[str, Any]] = field(default_factory=list)
    audit_trail: list[AuditEvent] = field(default_factory=list)
    created_at: str = field(default_factory=lambda: _utc_now().isoformat())
    completed_at: Optional[str] = None
    # Internal references for two-phase resume
    _kg: Optional[KnowledgeGraphSnapshot] = field(default=None, repr=False)
    _verifier: Optional[Callable[["IncidentSquadRun"], VerificationResult]] = field(default=None, repr=False)


# ── Orchestrator ─────────────────────────────────────────────────────────────────────────────

class SREIncidentSquadOrchestrator:
    """Governed orchestrator for the 5-seat Ambient AI SRE Incident Squad."""

    def __init__(
        self,
        *,
        policy: Optional[EnvironmentMitigationPolicy] = None,
        rate_guard: Optional[Tier1ActionRateGuard] = None,
        adapters: Optional[SREAdapterRegistry] = None,
        adapter_policy: Optional[AdapterPolicy] = None,
    ) -> None:
        self.policy = policy or EnvironmentMitigationPolicy()
        self.rate_guard = rate_guard or Tier1ActionRateGuard(self.policy.tier1_cooldown_seconds)
        self.adapters = adapters or SREAdapterRegistry(policy=adapter_policy, receipts=ReceiptLedger())
        self._resource_dedupe: dict[str, ResourceReceipt] = {}

    def _emit(
        self,
        run: IncidentSquadRun,
        *,
        kind: str,
        actor: str,
        summary: str,
        detail: Optional[dict[str, Any]] = None,
        now: Optional[datetime] = None,
    ) -> None:
        run.audit_trail.append(
            AuditEvent(
                event_id=f"evt_sre_{uuid4().hex[:10]}",
                kind=kind,
                actor=actor,
                summary=summary,
                at=_utc_now(now).isoformat(),
                detail=detail or {},
            )
        )

    def _post_thread(
        self,
        run: IncidentSquadRun,
        *,
        seat: str,
        party: str,
        kind: str,
        summary: str,
        now: Optional[datetime] = None,
    ) -> None:
        run.thread.append(
            {
                "seat": seat,
                "party": party,
                "kind": kind,
                "summary": summary,
                "at": _utc_now(now).isoformat(),
            }
        )

    def _issue_resource_receipt(
        self,
        *,
        dedupe_key: str,
        changeset: ChangeSet,
        summary: str,
        now: Optional[datetime] = None,
    ) -> ResourceReceipt:
        existing = self._resource_dedupe.get(dedupe_key)
        if existing is not None:
            return existing
        receipt = ResourceReceipt(
            receipt_id=f"rrcpt_{uuid4().hex[:12]}",
            dedupe_key=dedupe_key,
            changeset_id=changeset.changeset_id,
            provider=changeset.provider,
            operation=changeset.operation,
            status="succeeded",
            payload_hash=_hash_payload(changeset.to_dict()),
            summary=summary,
            created_at=_utc_now(now).isoformat(),
        )
        self._resource_dedupe[dedupe_key] = receipt
        return receipt

    def _ack_alert_via_adapter(
        self, run: IncidentSquadRun, alert: NormalizedAlert
    ) -> Optional[SREActionReceipt]:
        provider = alert.provider
        if provider not in self.adapters.policy.allowed_providers:
            return None
        adapter = self.adapters.get(provider)
        note = f"BOSS SRE Squad formed for {run.incident_id}"
        if provider == "pagerduty":
            rcpt = adapter.ack(external_incident_id=alert.external_id, actor="agent:sre", incident_id=run.incident_id, note=note)
        elif provider == "opsgenie":
            rcpt = adapter.ack(alert_id=alert.external_id, actor="agent:sre", incident_id=run.incident_id, note=note)
        elif provider == "datadog":
            rcpt = adapter.post_event(
                monitor_id=alert.external_id,
                title=f"BOSS SRE Squad active: {run.service}",
                text=note,
                tags=[f"service:{run.service}", f"env:{run.environment}"],
                incident_id=run.incident_id,
            )
        elif provider == "grafana":
            rcpt = adapter.create_annotation(
                dashboard_uid=alert.external_id,
                text=note,
                tags=["boss-sre", run.service, run.environment],
                incident_id=run.incident_id,
            )
        elif provider == "sentry":
            rcpt = adapter.add_comment(
                issue_id=alert.external_id,
                actor="agent:sre",
                text=note,
                incident_id=run.incident_id,
            )
        else:
            return None
        run.adapter_receipts.append(rcpt)
        return rcpt

    def _resolve_alert_via_adapter(
        self, run: IncidentSquadRun, resolution: str
    ) -> Optional[SREActionReceipt]:
        alert = run.alert
        provider = alert.provider
        if provider not in self.adapters.policy.allowed_providers:
            return None
        adapter = self.adapters.get(provider)
        if provider == "pagerduty":
            rcpt = adapter.resolve(
                external_incident_id=alert.external_id,
                actor="agent:sre",
                resolution=resolution,
                incident_id=run.incident_id,
            )
        elif provider == "opsgenie":
            rcpt = adapter.close(
                alert_id=alert.external_id,
                actor="agent:sre",
                note=resolution,
                incident_id=run.incident_id,
            )
        elif provider == "datadog":
            rcpt = adapter.post_event(
                monitor_id=alert.external_id,
                title=f"Resolved: {run.service}",
                text=resolution,
                tags=[f"service:{run.service}", "status:resolved"],
                incident_id=run.incident_id,
            )
        elif provider == "grafana":
            rcpt = adapter.create_annotation(
                dashboard_uid=alert.external_id,
                text=f"Resolved: {resolution}",
                tags=["boss-sre", "resolved", run.service],
                incident_id=run.incident_id,
            )
        elif provider == "sentry":
            rcpt = adapter.resolve_issue(
                issue_id=alert.external_id,
                actor="agent:sre",
                in_release=run.fix_pr.pr_ref if run.fix_pr else None,
                incident_id=run.incident_id,
            )
        else:
            return None
        run.adapter_receipts.append(rcpt)
        return rcpt

    def _investigate_via_kg(
        self,
        run: IncidentSquadRun,
        kg: KnowledgeGraphSnapshot,
        *,
        now: datetime,
    ) -> RCAFinding:
        """Investigator: failing route → endpoint → symbols/tables ∩ serving release diff + precedent recall."""
        failing_route = run.alert.route or (kg.endpoints[0].route if kg.endpoints else "POST /orders")
        endpoint = next((e for e in kg.endpoints if e.route == failing_route), None)
        if endpoint is None and kg.endpoints:
            endpoint = kg.endpoints[0]

        endpoint_symbols = set(endpoint.symbols) if endpoint else set()
        endpoint_files = set(endpoint.files) if endpoint else set()
        endpoint_tables = list(endpoint.tables) if endpoint else []

        # Live log signature (resolved before narrowing route diff candidates)
        live_sig = run.alert.error_signature
        if not live_sig and kg.log_signatures:
            s0 = kg.log_signatures[0]
            live_sig = f"{s0.get('exc_type', 'Error')}@{s0.get('location', '')}:{s0.get('symbol', '')}"
        log_blob = " ".join(
            [str(live_sig or "")]
            + [f"{s.get('location', '')} {s.get('symbol', '')} {s.get('exc_type', '')}" for s in kg.log_signatures]
        ).lower()

        # Intersect KG code-graph symbols/files with serving release diff commits
        route_candidates: list[tuple[ReleaseDiffCommit, list[str], bool]] = []
        for commit in kg.release_diff:
            sym_hit = [s for s in commit.symbols_changed if s in endpoint_symbols]
            file_hit = [f for f in commit.files_changed if f in endpoint_files]
            if sym_hit or file_hit:
                matched_syms = sym_hit or list(commit.symbols_changed)
                log_match = bool(log_blob) and (
                    any(f.lower() in log_blob for f in commit.files_changed)
                    or any(s.split(".")[-1].lower() in log_blob for s in matched_syms)
                )
                route_candidates.append((commit, matched_syms, log_match))

        # When live log evidence pinpoints specific changed file/symbol, narrow implicated commits to those
        narrowed = [c for c in route_candidates if c[2]] or route_candidates
        implicated_commits = [c[0].sha for c in narrowed]
        implicated_symbols = list(dict.fromkeys(sym for c in narrowed for sym in c[1]))

        # Past-incident recall — ALWAYS created as a HYPOTHESIS first, then corroborated against live evidence
        recalled: Optional[RecalledLearning] = None
        live_tokens = _sig_tokens(live_sig or "", failing_route, *implicated_symbols)
        best_score = 0.0
        best_prec: Optional[PastIncidentPrecedent] = None
        for prec in kg.past_incidents:
            if prec.service != kg.service:
                continue
            prec_tokens = _sig_tokens(prec.error_signature, prec.route, prec.root_cause)
            score = _jaccard(live_tokens, prec_tokens)
            if score > best_score:
                best_score = score
                best_prec = prec

        if best_prec is not None and best_score >= 0.25:
            # Step 1: Record strictly as a hypothesis first.
            recalled = RecalledLearning(
                precedent_id=best_prec.precedent_id,
                error_signature=best_prec.error_signature,
                similarity=best_score,
                proposed_mitigation=best_prec.mitigation_worked,
                status="hypothesis",
            )
            # Step 2: Corroborate hypothesis ONLY if live route/log signature AND serving diff match.
            corroboration: list[str] = []
            if best_prec.route == failing_route:
                corroboration.append(f"Live failing route matches precedent ({failing_route})")
            if live_sig and _jaccard(_sig_tokens(live_sig), _sig_tokens(best_prec.error_signature)) >= 0.35:
                corroboration.append(f"Live error signature matches precedent ({live_sig})")
            if implicated_commits and implicated_symbols:
                corroboration.append(
                    f"Serving diff {implicated_commits[0][:7]} changed implicated symbol(s): {', '.join(implicated_symbols)}"
                )
            if len(corroboration) >= 2:
                recalled.status = "corroborated"
                recalled.corroborating_evidence = corroboration
            else:
                recalled.corroborating_evidence = corroboration

        confidence = 0.45
        if implicated_commits:
            confidence += 0.30
        if live_sig:
            confidence += 0.10
        if recalled and recalled.status == "corroborated":
            confidence += 0.10
        confidence = min(0.95, confidence)

        evidence: list[dict[str, Any]] = [
            {
                "kind": "code_graph",
                "route": failing_route,
                "handler": endpoint.handler if endpoint else "unknown",
                "symbols": list(endpoint_symbols),
                "tables": endpoint_tables,
            },
            {
                "kind": "release_diff",
                "serving_sha": kg.serving_sha[:7],
                "implicated_commits": [c[:7] for c in implicated_commits],
                "implicated_symbols": implicated_symbols,
            },
        ]
        if live_sig:
            evidence.append({"kind": "logs", "error_signature": live_sig})
        if recalled:
            evidence.append({"kind": "precedent", **recalled.to_dict()})

        commit_word = implicated_commits[0][:7] if implicated_commits else kg.serving_sha[:7]
        sym_word = ", ".join(implicated_symbols) if implicated_symbols else (endpoint.handler if endpoint else "handler")
        summary = (
            f"Release {commit_word} modified {sym_word} on {failing_route} "
            f"(tables: {', '.join(endpoint_tables) or 'none'})."
        )

        run.budget.consume(0.04)
        run.lease.heartbeat(now)
        self._post_thread(
            run,
            seat="Investigator",
            party="agent:operations_engineer",
            kind="finding",
            summary=summary,
            now=now,
        )
        self._emit(
            run,
            kind="squad.rca_completed",
            actor="agent:operations_engineer",
            summary=summary,
            detail={"implicated_commits": implicated_commits, "recalled_status": recalled.status if recalled else None},
            now=now,
        )

        return RCAFinding(
            route=failing_route,
            endpoint_handler=endpoint.handler if endpoint else "unknown",
            implicated_symbols=implicated_symbols,
            implicated_tables=endpoint_tables,
            implicated_commits=implicated_commits,
            log_signature=live_sig,
            recalled_learning=recalled,
            confidence=confidence,
            summary=summary,
            evidence=evidence,
        )

    def _propose_and_critique_mitigation(
        self,
        run: IncidentSquadRun,
        kg: KnowledgeGraphSnapshot,
        *,
        mitigation_action: str,
        critic_dissent: Optional[DissentRecord],
        now: datetime,
    ) -> MitigationProposal:
        target_ref = kg.previous_healthy_sha if mitigation_action == "rollback" else kg.serving_sha
        rollback_plan = RollbackPlan(
            action="redeploy_previous" if mitigation_action == "rollback" else "restart_revert",
            target_service=run.service,
            environment=run.environment,
            revert_to_ref=kg.serving_sha,
            previous_ref=kg.previous_healthy_sha,
            verification_steps=[
                f"Verify 5xx error rate on {run.rca.route if run.rca else '/'} returns to baseline",
                "If verification fails, automatically redeploy serving SHA and escalate",
            ],
        )

        dissent_list: list[DissentRecord] = []
        votes: dict[str, str] = {
            "agent:operations_engineer": "approve",
            "agent:backend_engineer": "approve",
        }
        if critic_dissent is not None:
            dissent_list.append(critic_dissent)
            votes[critic_dissent.party] = "reject" if critic_dissent.stance == "reject" else "approve_with_concern"
            self._post_thread(
                run,
                seat=critic_dissent.seat,
                party=critic_dissent.party,
                kind="dissent",
                summary=f"{critic_dissent.stance}: {critic_dissent.reason}",
                now=now,
            )
        else:
            votes["agent:adversarial_reviewer"] = "approve"
            self._post_thread(
                run,
                seat="Reviewer",
                party="agent:adversarial_reviewer",
                kind="critique",
                summary="Cause is corroborated and rollback plan is reversible.",
                now=now,
            )

        run.budget.consume(0.03)
        run.lease.heartbeat(now)
        proposal = MitigationProposal(
            action=mitigation_action,
            service=run.service,
            environment=run.environment,
            target_ref=target_ref,
            previous_ref=kg.serving_sha,
            rationale=(
                f"Mitigate first via {mitigation_action} to {target_ref[:7]} before landing forward fix."
            ),
            rollback_plan=rollback_plan,
            votes=votes,
            dissent=dissent_list,
        )
        self._emit(
            run,
            kind="squad.mitigation_proposed",
            actor="agent:sre",
            summary=f"Proposed {mitigation_action} to {target_ref[:7]} ({len(dissent_list)} dissent)",
            detail={"votes": votes, "dissent_count": len(dissent_list)},
            now=now,
        )
        return proposal

    def start_incident(
        self,
        *,
        kg: KnowledgeGraphSnapshot,
        alert: Optional[NormalizedAlert] = None,
        provider: Optional[str] = None,
        webhook_payload: Optional[Mapping[str, Any]] = None,
        mitigation_action: str = "rollback",
        critic_dissent: Optional[DissentRecord] = None,
        verifier: Optional[Callable[[IncidentSquadRun], VerificationResult]] = None,
        now: Optional[datetime] = None,
    ) -> IncidentSquadRun:
        """Start an AI SRE incident squad run from a normalized alert or raw provider webhook."""
        ts = _utc_now(now)
        if alert is None:
            if not provider or webhook_payload is None:
                raise ValueError("Provide either `alert` or both `provider` and `webhook_payload`.")
            alert = self.adapters.parse_webhook(provider, webhook_payload)

        incident_id = f"inc_sre_{uuid4().hex[:10]}"
        autonomy = self.policy.autonomy_level_for(alert.environment)
        lease = SquadLease(
            lease_id=f"lease_{uuid4().hex[:10]}",
            holder="agent:sre",
            incident_id=incident_id,
            acquired_at=ts,
            ttl_seconds=300,
        )
        budget = BudgetReservation(
            reservation_id=f"bres_{uuid4().hex[:10]}",
            incident_id=incident_id,
            quoted_usd=0.25,
            reserved_usd=0.25,
        )

        run = IncidentSquadRun(
            incident_id=incident_id,
            service=alert.service or kg.service,
            environment=alert.environment,
            severity=alert.severity,
            alert=alert,
            autonomy_level=autonomy,
            status="in_progress",
            squad=list(DEFAULT_SQUAD_MEMBERS),
            lease=lease,
            budget=budget,
            created_at=ts.isoformat(),
            _kg=kg,
            _verifier=verifier,
        )

        self._emit(
            run,
            kind="incident.ingested",
            actor=f"adapter:{alert.provider}",
            summary=f"Alert ingested from {alert.provider}: {alert.title}",
            detail={"dedupe_key": alert.dedupe_key, "service": run.service, "environment": run.environment},
            now=ts,
        )
        self._emit(
            run,
            kind="squad.formed",
            actor="agent:sre",
            summary=f"5-seat SRE squad formed with lease {lease.lease_id} and budget ${budget.reserved_usd:.2f}",
            detail={"seats": [m.seat for m in run.squad], "autonomy_level": autonomy},
            now=ts,
        )
        self._ack_alert_via_adapter(run, alert)

        # Stage 2: Investigator KG-backed RCA + precedent recall
        run.rca = self._investigate_via_kg(run, kg, now=ts + timedelta(seconds=35))

        # Stage 3: SRE Lead proposes mitigation & Reviewer critiques / records dissent
        run.proposal = self._propose_and_critique_mitigation(
            run,
            kg,
            mitigation_action=mitigation_action,
            critic_dissent=critic_dissent,
            now=ts + timedelta(seconds=75),
        )

        # Stage 4: Tier-1 Rate Guard (≤ 1 tier-1 mitigation per service per 15 min)
        allowed_rate, rate_reason = self.rate_guard.check(run.service, mitigation_action, now=ts + timedelta(seconds=80))
        if not allowed_rate:
            run.status = "rate_limited"
            run.escalation = EscalationRecord(
                escalation_id=f"esc_{uuid4().hex[:10]}",
                reason=rate_reason or "Tier-1 mitigation rate limit exceeded",
                triggered_by="policy:tier1_rate_guard",
                auto_undone=False,
                undo_receipt_id=None,
                created_at=(ts + timedelta(seconds=80)).isoformat(),
            )
            run.approval_card = ApprovalCard(
                decision_id=f"dec_sre_{uuid4().hex[:10]}",
                question=f"Rate limit hit for {run.service}: manual mitigation review required",
                recommended_action="manual_review",
                action_button_label="Review rate limit",
                rollback_plan=run.proposal.rollback_plan,
                votes_summary=_vote_summary(run.proposal.votes),
                dissent=list(run.proposal.dissent),
            )
            self._emit(
                run,
                kind="mitigation.rate_limited",
                actor="policy:tier1_rate_guard",
                summary=run.escalation.reason,
                now=ts + timedelta(seconds=80),
            )
            run.budget.settle()
            return run

        # Stage 5: Environment Policy Gate (staging A3 auto vs production Needs you)
        if self.policy.allows_auto_mitigation(run.environment):
            self._execute_mitigation_and_verify(
                run,
                approved_by="policy:staging_a3_auto",
                automatic=True,
                now=ts + timedelta(seconds=90),
            )
            return run

        # Production (default): raise explicit Needs you approval card with rollback plan & dissent
        run.status = "needs_you"
        run.approval_card = ApprovalCard(
            decision_id=f"dec_sre_{uuid4().hex[:10]}",
            question=f"Approve {mitigation_action} of {run.service} ({run.environment}) to {run.proposal.target_ref[:7]}?",
            recommended_action=f"{mitigation_action}:{run.proposal.target_ref[:7]}",
            action_button_label=f"Approve {mitigation_action}",
            rollback_plan=run.proposal.rollback_plan,
            votes_summary=_vote_summary(run.proposal.votes),
            dissent=list(run.proposal.dissent),
        )
        self._emit(
            run,
            kind="decision.needs_you",
            actor="agent:sre",
            summary=f"Raised approval card {run.approval_card.decision_id} for {run.environment} {mitigation_action}",
            detail={"dissent_count": len(run.proposal.dissent)},
            now=ts + timedelta(seconds=85),
        )
        return run

    def approve_mitigation(
        self,
        run: IncidentSquadRun,
        *,
        actor: str,
        action: str = "approve",
        note: Optional[str] = None,
        now: Optional[datetime] = None,
    ) -> IncidentSquadRun:
        """Resume a Needs-you incident run when a human approves or rejects mitigation."""
        ts = _utc_now(now)
        if run.approval_card is None or run.proposal is None:
            raise ValueError("Incident run has no pending approval card.")
        if run.status not in ("needs_you", "rate_limited"):
            raise ValueError(f"Incident run is in status '{run.status}', not awaiting approval.")

        if action == "reject":
            run.approval_card.status = "rejected"
            run.approval_card.decided_by = f"person:{actor}"
            run.approval_card.decided_at = ts.isoformat()
            run.approval_card.note = note
            run.status = "held"
            run.completed_at = ts.isoformat()
            run.budget.settle()
            run.lease.release(ts)
            self._emit(
                run,
                kind="decision.rejected",
                actor=f"person:{actor}",
                summary=f"Human rejected mitigation ({note or 'held for manual handling'})",
                now=ts,
            )
            return run

        # Re-check tier-1 rate guard unless human explicitly overrides a rate-limited card
        if run.status == "needs_you":
            allowed_rate, rate_reason = self.rate_guard.check(run.service, run.proposal.action, now=ts)
            if not allowed_rate:
                run.status = "rate_limited"
                run.escalation = EscalationRecord(
                    escalation_id=f"esc_{uuid4().hex[:10]}",
                    reason=rate_reason or "Tier-1 mitigation rate limit exceeded",
                    triggered_by="policy:tier1_rate_guard",
                    auto_undone=False,
                    undo_receipt_id=None,
                    created_at=ts.isoformat(),
                )
                self._emit(
                    run,
                    kind="mitigation.rate_limited",
                    actor="policy:tier1_rate_guard",
                    summary=run.escalation.reason,
                    now=ts,
                )
                return run

        run.approval_card.status = "approved"
        run.approval_card.decided_by = f"person:{actor}"
        run.approval_card.decided_at = ts.isoformat()
        run.approval_card.note = note
        self._emit(
            run,
            kind="decision.approved",
            actor=f"person:{actor}",
            summary=f"Approved {run.proposal.action} for {run.service} ({run.environment})",
            now=ts,
        )
        self._execute_mitigation_and_verify(
            run,
            approved_by=f"person:{actor}",
            automatic=False,
            now=ts + timedelta(seconds=5),
        )
        return run

    def _execute_mitigation_and_verify(
        self,
        run: IncidentSquadRun,
        *,
        approved_by: str,
        automatic: bool,
        now: datetime,
    ) -> None:
        assert run.proposal is not None
        assert run._kg is not None
        kg = run._kg
        prop = run.proposal

        changeset = ChangeSet(
            changeset_id=f"cs_{uuid4().hex[:10]}",
            incident_id=run.incident_id,
            provider="boss_deploy",
            operation=prop.action,
            service=run.service,
            environment=run.environment,
            target_ref=prop.target_ref,
            rollback_plan=prop.rollback_plan,
            approved_by=approved_by,
            autonomy_level=run.autonomy_level,
        )
        dedupe_key = f"res:{run.incident_id}:{prop.action}:{run.service}:{prop.target_ref[:12]}"
        receipt = self._issue_resource_receipt(
            dedupe_key=dedupe_key,
            changeset=changeset,
            summary=f"Executed {prop.action} on {run.service} ({run.environment}) → {prop.target_ref[:7]}",
            now=now,
        )
        run.resource_receipts.append(receipt)
        self.rate_guard.record(run.service, prop.action, run.incident_id, now=now)

        run.mitigation = MitigationExecution(
            action=prop.action,
            autonomy_level=run.autonomy_level,
            automatic=automatic,
            reported=True,
            changeset=changeset,
            receipt=receipt,
        )
        run.budget.consume(0.03)
        run.lease.heartbeat(now)
        self._emit(
            run,
            kind="mitigation.executed",
            actor="agent:sre",
            summary=receipt.summary,
            detail={"changeset_id": changeset.changeset_id, "receipt_id": receipt.receipt_id, "automatic": automatic},
            now=now,
        )

        # Post-mitigation verification
        verify_ts = now + timedelta(seconds=45)
        if run._verifier is not None:
            verification = run._verifier(run)
        else:
            verification = VerificationResult(
                status="recovered",
                error_rate_pct=0.35,
                baseline_pct=0.30,
                requests_checked=1240,
                summary=f"Recovered: 0.35% 5xx across 1,240 requests on {run.service} (baseline 0.30%).",
                checked_at=verify_ts.isoformat(),
            )
        run.verification = verification
        run.lease.heartbeat(verify_ts)

        # CRITICAL SAFETY RULE: Failed post-mitigation verification automatically UNDOES mitigation and ESCALATES!
        if verification.status != "recovered":
            undo_ts = verify_ts + timedelta(seconds=5)
            undo_plan = RollbackPlan(
                action="escalate_manual",
                target_service=run.service,
                environment=run.environment,
                revert_to_ref=prop.target_ref,
                previous_ref=prop.previous_ref,
                verification_steps=["Await human incident commander intervention"],
            )
            undo_cs = ChangeSet(
                changeset_id=f"cs_undo_{uuid4().hex[:10]}",
                incident_id=run.incident_id,
                provider="boss_deploy",
                operation=f"undo_{prop.action}",
                service=run.service,
                environment=run.environment,
                target_ref=prop.previous_ref,
                rollback_plan=undo_plan,
                approved_by="policy:auto_undo_on_failed_verify",
                autonomy_level=run.autonomy_level,
            )
            undo_dedupe = f"res:{run.incident_id}:undo_{prop.action}:{run.service}:{prop.previous_ref[:12]}"
            undo_receipt = self._issue_resource_receipt(
                dedupe_key=undo_dedupe,
                changeset=undo_cs,
                summary=f"Auto-undid {prop.action}: restored {prop.previous_ref[:7]} after failed verification",
                now=undo_ts,
            )
            run.resource_receipts.append(undo_receipt)
            run.mitigation.reverted = True
            run.mitigation.undo_changeset = undo_cs
            run.mitigation.undo_receipt = undo_receipt

            run.escalation = EscalationRecord(
                escalation_id=f"esc_{uuid4().hex[:10]}",
                reason=(
                    f"Post-mitigation verification failed ({verification.summary}); "
                    f"mitigation automatically undone ({undo_receipt.receipt_id}) and escalated."
                ),
                triggered_by="agent:sre",
                auto_undone=True,
                undo_receipt_id=undo_receipt.receipt_id,
                created_at=undo_ts.isoformat(),
            )
            run.approval_card = ApprovalCard(
                decision_id=f"dec_esc_{uuid4().hex[:10]}",
                question=f"Mitigation undone on {run.service} ({run.environment}): take incident command?",
                recommended_action="take_incident_command",
                action_button_label="Take command",
                rollback_plan=undo_plan,
                votes_summary="Escalated automatically",
                dissent=list(prop.dissent),
            )
            run.status = "reverted_and_escalated"
            run.completed_at = undo_ts.isoformat()
            run.budget.settle()
            run.lease.release(undo_ts)
            self._post_thread(
                run,
                seat="SRE Lead",
                party="agent:sre",
                kind="escalate",
                summary=run.escalation.reason,
                now=undo_ts,
            )
            self._emit(
                run,
                kind="mitigation.auto_undone_and_escalated",
                actor="agent:sre",
                summary=run.escalation.reason,
                detail={"undo_receipt_id": undo_receipt.receipt_id, "escalation_id": run.escalation.escalation_id},
                now=undo_ts,
            )
            return

        self._emit(
            run,
            kind="mitigation.verified",
            actor="agent:sre",
            summary=verification.summary,
            now=verify_ts,
        )

        # Stage 6: App Engineer authors fix PR + regression test
        fix_ts = verify_ts + timedelta(seconds=30)
        sym = run.rca.implicated_symbols[0] if (run.rca and run.rca.implicated_symbols) else "handler"
        fix_cs = ChangeSet(
            changeset_id=f"cs_fix_{uuid4().hex[:10]}",
            incident_id=run.incident_id,
            provider="github",
            operation="open_fix_pr",
            service=run.service,
            environment=run.environment,
            target_ref=f"fix/{run.incident_id}",
            rollback_plan=RollbackPlan(
                action="close_pr",
                target_service=run.service,
                environment=run.environment,
                revert_to_ref="main",
                previous_ref=kg.serving_sha,
            ),
            approved_by="agent:backend_engineer",
            autonomy_level=run.autonomy_level,
        )
        fix_receipt = self._issue_resource_receipt(
            dedupe_key=f"res:{run.incident_id}:fix_pr:{kg.repo}",
            changeset=fix_cs,
            summary=f"Opened fix PR for {sym} with regression test",
            now=fix_ts,
        )
        run.resource_receipts.append(fix_receipt)
        run.fix_pr = FixPullRequest(
            pr_ref=f"{kg.repo}#17",
            title=f"Fix {sym} null-tier guard on {run.rca.route if run.rca else '/'}",
            author="agent:backend_engineer",
            files_changed=["app/pricing.py", "tests/test_bulk_discount_regression.py"],
            regression_test="tests/test_bulk_discount_regression.py::test_bulk_discount_handles_missing_tier",
            changeset=fix_cs,
            receipt=fix_receipt,
        )
        run.budget.consume(0.05)
        self._post_thread(
            run,
            seat="App Engineer",
            party="agent:backend_engineer",
            kind="fix_pr",
            summary=f"Opened {run.fix_pr.pr_ref} with regression test {run.fix_pr.regression_test}.",
            now=fix_ts,
        )
        self._emit(
            run,
            kind="squad.fix_pr_opened",
            actor="agent:backend_engineer",
            summary=f"Fix PR {run.fix_pr.pr_ref} opened with regression test",
            detail={"pr_ref": run.fix_pr.pr_ref, "regression_test": run.fix_pr.regression_test},
            now=fix_ts,
        )

        # Stage 7: Scribe writes postmortem into KG + files ≥ 2 hardening roadmap items
        close_ts = fix_ts + timedelta(seconds=20)
        hardening_items = [
            HardeningItem(
                item_id=f"hrd_{uuid4().hex[:8]}",
                title=f"Add schema & null-tier contract tests for {run.service} ({sym})",
                category="testing",
                service=run.service,
                priority="P1",
                rationale=f"Prevent TypeError regressions in {sym} before release promotion.",
                evidence_refs=[run.incident_id, run.fix_pr.pr_ref],
            ),
            HardeningItem(
                item_id=f"hrd_{uuid4().hex[:8]}",
                title=f"Split coupon and pricing deploys into independent feature-flagged releases on {run.service}",
                category="release_engineering",
                service=run.service,
                priority="P1",
                rationale="Addresses Reviewer dissent: rolling back pricing faults should not revert unrelated coupon features.",
                evidence_refs=[run.incident_id, kg.serving_sha[:7]],
            ),
            HardeningItem(
                item_id=f"hrd_{uuid4().hex[:8]}",
                title=f"Add canary 5xx gate on {run.rca.route if run.rca else '/'} before 100% traffic shift",
                category="observability",
                service=run.service,
                priority="P2",
                rationale="Catch route-level 5xx spikes during 5% canary bake instead of full rollout.",
                evidence_refs=[run.incident_id, receipt.receipt_id],
            ),
        ]

        new_precedent_id = f"prec_{uuid4().hex[:8]}"
        kg.past_incidents.append(
            PastIncidentPrecedent(
                precedent_id=new_precedent_id,
                service=run.service,
                route=run.rca.route if run.rca else "/",
                error_signature=(run.rca.log_signature or run.alert.title) if run.rca else run.alert.title,
                root_cause=run.rca.summary if run.rca else run.alert.summary,
                mitigation_worked=f"{prop.action} to {prop.target_ref[:7]}",
                fix_summary=run.fix_pr.title,
                occurred_at=close_ts.isoformat(),
            )
        )
        postmortem = PostmortemRecord(
            postmortem_id=f"pm_{uuid4().hex[:10]}",
            incident_id=run.incident_id,
            service=run.service,
            environment=run.environment,
            author="agent:scribe",
            root_cause=run.rca.summary if run.rca else run.alert.summary,
            mitigation_summary=receipt.summary,
            verification_summary=verification.summary,
            kg_precedent_id=new_precedent_id,
            hardening_items=hardening_items,
            created_at=close_ts.isoformat(),
        )
        kg.postmortems_written.append(postmortem.to_dict())
        run.postmortem = postmortem
        run.budget.consume(0.02)
        run.budget.settle()
        run.lease.release(close_ts)

        self._resolve_alert_via_adapter(
            run,
            resolution=f"Mitigated via {prop.action}, verified recovered, fix PR {run.fix_pr.pr_ref}, postmortem {postmortem.postmortem_id}",
        )
        run.status = "resolved"
        run.completed_at = close_ts.isoformat()
        self._post_thread(
            run,
            seat="Scribe",
            party="agent:scribe",
            kind="postmortem",
            summary=f"Wrote postmortem {postmortem.postmortem_id} to KG and filed {len(hardening_items)} hardening items.",
            now=close_ts,
        )
        self._emit(
            run,
            kind="incident.resolved",
            actor="agent:scribe",
            summary=f"Incident resolved; postmortem {postmortem.postmortem_id} written to KG with {len(hardening_items)} hardening items",
            detail={"postmortem_id": postmortem.postmortem_id, "hardening_count": len(hardening_items)},
            now=close_ts,
        )


def _sig_tokens(*texts: str) -> set[str]:
    out: set[str] = set()
    for text_val in texts:
        for tok in str(text_val or "").lower().replace("/", " ").replace(":", " ").replace(".", " ").replace("_", " ").split():
            if len(tok) >= 3:
                out.add(tok)
    return out


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / float(len(a | b))


def _vote_summary(votes: Mapping[str, str]) -> str:
    approvals = sum(1 for v in votes.values() if v.startswith("approve"))
    return f"{approvals}/{len(votes)}"


# ── Diagram-First Projection (Visibility is a DIAGRAM, not text!) ────────────────────────────

def build_incident_flow_diagram(run: IncidentSquadRun) -> dict[str, Any]:
    """Build a diagram-first flow chart payload for an SRE incident squad run.

    Guarantees:
      * Every node label is strictly ``≤ 4 words``.
      * Every edge label is strictly ``≤ 3 words``.
      * Dissent is emitted as a split arrow (`dissent=True`, `kind="dissent"`).
      * Human decisions are emitted as amber `needs_you` nodes with one `action_button`.
      * All prose/evidence/rationale/receipts live inside click-to-open `detail` payloads.
    """
    nodes: list[dict[str, Any]] = []
    edges: list[dict[str, Any]] = []

    def add_node(
        node_id: str,
        node_type: str,
        label: str,
        stage: int,
        *,
        tone: str = "neutral",
        seat: Optional[str] = None,
        role: Optional[str] = None,
        badges: Optional[list[str]] = None,
        action_button: Optional[dict[str, Any]] = None,
        detail: Optional[dict[str, Any]] = None,
    ) -> str:
        nodes.append(
            {
                "id": node_id,
                "type": node_type,
                "label": clamp_words(label, MAX_NODE_WORDS),
                "stage": stage,
                "tone": tone,
                "seat": seat,
                "role": role,
                "badges": list(badges or []),
                "action_button": action_button,
                "detail": detail or {},
            }
        )
        return node_id

    def add_edge(
        src: str,
        dst: str,
        kind: str,
        label: str,
        *,
        dissent: bool = False,
        detail: Optional[dict[str, Any]] = None,
    ) -> None:
        edges.append(
            {
                "id": f"e:{src}->{dst}:{kind}:{len(edges)}",
                "from": src,
                "to": dst,
                "kind": kind,
                "label": clamp_words(label, MAX_EDGE_WORDS),
                "dissent": bool(dissent),
                "detail": detail or {},
            }
        )

    # Stage 0: Signal (alert)
    sig_id = add_node(
        f"signal:{run.alert.external_id}",
        "signal",
        f"{run.service} alert",
        0,
        tone="red" if run.severity in ("critical", "high") else "amber",
        badges=[run.alert.provider, run.severity],
        detail={
            "title": run.alert.title,
            "summary": run.alert.summary,
            "evidence": [run.alert.to_dict()],
            "receipts": [r.to_dict() for r in run.adapter_receipts],
        },
    )

    # Stage 1: Who acted (Squad formation)
    squad_id = add_node(
        f"squad:{run.incident_id}",
        "squad",
        "SRE Incident Squad",
        1,
        tone="accent",
        seat="SRE Lead",
        role="5 seats",
        badges=[run.autonomy_level, run.environment],
        detail={
            "title": "AI SRE Incident Squad",
            "summary": f"5-seat squad under lease {run.lease.lease_id}",
            "squad": [m.to_dict() for m in run.squad],
            "lease": run.lease.to_dict(),
            "budget": run.budget.to_dict(),
            "thread": list(run.thread),
        },
    )
    add_edge(sig_id, squad_id, "raised", "paged squad")

    # Stage 2: What they did (KG RCA + Precedent recall)
    prev_id = squad_id
    if run.rca is not None:
        sym = run.rca.implicated_symbols[0] if run.rca.implicated_symbols else "route fault"
        rca_id = add_node(
            f"rca:{run.incident_id}",
            "agent",
            f"RCA {sym}",
            2,
            tone="accent",
            seat="Investigator",
            role="Operations Engineer",
            badges=[f"{int(round(run.rca.confidence * 100))}%"],
            detail={
                "title": "KG-Backed Root Cause Analysis",
                "summary": run.rca.summary,
                "evidence": run.rca.evidence,
                "rationale": f"Correlated {run.rca.route} → {run.rca.endpoint_handler} → {', '.join(run.rca.implicated_symbols)}",
                "thread": [t for t in run.thread if t["seat"] == "Investigator"],
            },
        )
        add_edge(squad_id, rca_id, "investigated", "traced KG")
        prev_id = rca_id

        if run.rca.recalled_learning is not None:
            rl = run.rca.recalled_learning
            learn_label = "Precedent corroborated" if rl.status == "corroborated" else "Precedent hypothesis"
            learn_id = add_node(
                f"learning:{rl.precedent_id}",
                "learning",
                learn_label,
                2,
                tone="green" if rl.status == "corroborated" else "amber",
                badges=[rl.status],
                detail={
                    "title": f"Recalled Precedent {rl.precedent_id}",
                    "summary": f"Status: {rl.status} (similarity {int(round(rl.similarity * 100))}%)",
                    "rationale": "; ".join(rl.corroborating_evidence) or "Awaiting live corroboration",
                    "evidence": [rl.to_dict()],
                },
            )
            add_edge(rca_id, learn_id, "recalled", rl.status)
            prev_id = learn_id

    # Stage 3: How they agreed (Proposal + Dissent split arrow + Decision / Needs you)
    if run.proposal is not None:
        prop_id = add_node(
            f"proposal:{run.incident_id}",
            "action",
            f"Propose {run.proposal.action}",
            3,
            tone="neutral",
            seat="SRE Lead",
            role="SRE",
            badges=[_vote_summary(run.proposal.votes)],
            detail={
                "title": f"Mitigation Proposal ({run.proposal.action})",
                "summary": run.proposal.rationale,
                "rollback_plan": run.proposal.rollback_plan.to_dict(),
                "votes": dict(run.proposal.votes),
                "dissent": [d.to_dict() for d in run.proposal.dissent],
            },
        )
        add_edge(prev_id, prop_id, "proposed", f"{run.proposal.action}")

        # Split arrow for dissent!
        for idx, d in enumerate(run.proposal.dissent):
            dissent_node_id = add_node(
                f"dissent:{run.incident_id}:{idx}",
                "agent",
                "Reviewer dissents",
                3,
                tone="red",
                seat=d.seat,
                role="Adversarial Reviewer",
                badges=[d.stance],
                detail={
                    "title": f"Dissent from {d.seat}",
                    "summary": d.reason,
                    "rationale": f"Risk: {d.named_risk}",
                    "dissent": [d.to_dict()],
                },
            )
            add_edge(
                prop_id,
                dissent_node_id,
                "dissent",
                f"dissent {d.stance}",
                dissent=True,
                detail={"title": f"{d.seat} dissent", "summary": d.reason, "rationale": d.named_risk},
            )

        prev_id = prop_id

    # Human decision node (amber Needs you with ONE action button) or approved person node
    if run.approval_card is not None:
        if run.approval_card.status == "pending":
            ny_id = add_node(
                f"needs_you:{run.approval_card.decision_id}",
                "needs_you",
                "Needs you",
                3,
                tone="amber",
                badges=["approval"],
                action_button={
                    "label": clamp_words(run.approval_card.action_button_label, 3),
                    "action": "approve_mitigation",
                    "decision_id": run.approval_card.decision_id,
                },
                detail={
                    "title": run.approval_card.question,
                    "summary": f"Votes: {run.approval_card.votes_summary}",
                    "rollback_plan": run.approval_card.rollback_plan.to_dict(),
                    "dissent": [d.to_dict() for d in run.approval_card.dissent],
                },
            )
            add_edge(prev_id, ny_id, "asks", "needs approval")
            prev_id = ny_id
        else:
            person_label = "Human approved" if run.approval_card.status == "approved" else "Human held"
            person_id = add_node(
                f"person:{run.approval_card.decision_id}",
                "person",
                person_label,
                3,
                tone="green" if run.approval_card.status == "approved" else "amber",
                badges=[run.approval_card.status],
                detail={
                    "title": run.approval_card.question,
                    "summary": f"{run.approval_card.status} by {run.approval_card.decided_by}",
                    "rationale": run.approval_card.note or "Approved rollback plan",
                    "rollback_plan": run.approval_card.rollback_plan.to_dict(),
                },
            )
            add_edge(prev_id, person_id, "decided", run.approval_card.status)
            prev_id = person_id

    # Stage 4: What it resolved (Mitigation execution, verification, auto-undo, fix PR)
    if run.mitigation is not None:
        mit_label = (
            f"Auto {run.mitigation.action}" if run.mitigation.automatic else f"Ran {run.mitigation.action}"
        )
        mit_id = add_node(
            f"mitigation:{run.mitigation.changeset.changeset_id}",
            "run",
            mit_label,
            4,
            tone="red" if run.mitigation.reverted else "green",
            badges=[run.mitigation.autonomy_level] + (["reverted"] if run.mitigation.reverted else []),
            detail={
                "title": "Mitigation Execution",
                "summary": run.mitigation.receipt.summary,
                "receipts": [run.mitigation.receipt.to_dict()],
                "rollback_plan": run.mitigation.changeset.rollback_plan.to_dict(),
            },
        )
        add_edge(prev_id, mit_id, "executed", run.mitigation.action)
        prev_id = mit_id

        if run.mitigation.reverted and run.mitigation.undo_receipt is not None:
            undo_id = add_node(
                f"undo:{run.mitigation.undo_receipt.receipt_id}",
                "action",
                "Auto undo rollback",
                4,
                tone="red",
                badges=["reverted"],
                detail={
                    "title": "Automatic Undo on Failed Verification",
                    "summary": run.mitigation.undo_receipt.summary,
                    "rationale": run.verification.summary if run.verification else "Verification failed",
                    "receipts": [run.mitigation.undo_receipt.to_dict()],
                },
            )
            add_edge(mit_id, undo_id, "reverted", "verify failed")
            prev_id = undo_id

    if run.fix_pr is not None:
        fix_id = add_node(
            f"fix:{run.fix_pr.receipt.receipt_id}",
            "run",
            "Fix PR opened",
            4,
            tone="green",
            seat="App Engineer",
            role="Backend Engineer",
            badges=["regression test"],
            detail={
                "title": run.fix_pr.title,
                "summary": f"{run.fix_pr.pr_ref} · {run.fix_pr.regression_test}",
                "receipts": [run.fix_pr.receipt.to_dict()],
                "evidence": [{"files_changed": run.fix_pr.files_changed, "regression_test": run.fix_pr.regression_test}],
            },
        )
        add_edge(prev_id, fix_id, "fixed", "opened PR")
        prev_id = fix_id

    # Stage 5: Outcome (Recovered + Postmortem OR Escalated)
    if run.status == "resolved":
        out_id = add_node(
            f"outcome:{run.incident_id}",
            "outcome",
            "Recovered and hardened",
            5,
            tone="green",
            seat="Scribe",
            role="SRE Scribe",
            badges=[f"{len(run.postmortem.hardening_items) if run.postmortem else 0} hardening"],
            detail={
                "title": "Incident Resolved & Postmortem Written",
                "summary": run.verification.summary if run.verification else "Recovered",
                "postmortem": run.postmortem.to_dict() if run.postmortem else None,
                "hardening_items": [h.to_dict() for h in run.postmortem.hardening_items] if run.postmortem else [],
                "receipts": [r.to_dict() for r in run.adapter_receipts] + [r.to_dict() for r in run.resource_receipts],
                "thread": list(run.thread),
            },
        )
        add_edge(prev_id, out_id, "closed", "verified")
    elif run.status in ("reverted_and_escalated", "rate_limited"):
        esc_label = "Undone and escalated" if run.status == "reverted_and_escalated" else "Rate limit escalated"
        out_id = add_node(
            f"outcome:{run.incident_id}",
            "outcome",
            esc_label,
            5,
            tone="red",
            badges=["escalated"],
            detail={
                "title": "Escalated to Human Commander",
                "summary": run.escalation.reason if run.escalation else "Escalated",
                "receipts": [r.to_dict() for r in run.resource_receipts],
                "thread": list(run.thread),
            },
        )
        add_edge(prev_id, out_id, "escalated", "escalated")

    needs_you_flag = run.status in ("needs_you", "reverted_and_escalated", "rate_limited") and (
        run.approval_card is not None and run.approval_card.status == "pending"
    )
    has_dissent = bool(run.proposal and run.proposal.dissent)

    # Sanity assertion: every node label strictly ≤ 4 words, every edge label strictly ≤ 3 words
    for n in nodes:
        assert len(n["label"].split()) <= MAX_NODE_WORDS, f"Node label exceeds 4 words: {n['label']}"
    for e in edges:
        assert len(e["label"].split()) <= MAX_EDGE_WORDS, f"Edge label exceeds 3 words: {e['label']}"

    return {
        "incident_id": run.incident_id,
        "nodes": nodes,
        "edges": edges,
        "badges": {
            "problem_type": "Incident",
            "outcome": run.status,
            "needs_you": needs_you_flag,
            "dissent": has_dissent,
            "cost_usd": round(run.budget.consumed_usd, 4),
            "autonomy_level": run.autonomy_level,
            "environment": run.environment,
            "service": run.service,
        },
        "audit_trail": [ev.to_dict() for ev in run.audit_trail],
    }


# ── Order API D2 Rehearsal Runner ────────────────────────────────────────────────────────────

def build_order_api_kg(*, include_precedent: bool = True) -> KnowledgeGraphSnapshot:
    """Build deterministic Order API D2 Knowledge Graph snapshot."""
    precedents: list[PastIncidentPrecedent] = []
    if include_precedent:
        precedents.append(
            PastIncidentPrecedent(
                precedent_id="INC-1",
                service=ORDER_API_SERVICE,
                route=ORDER_API_ROUTE,
                error_signature="TypeError: unsupported operand in bulk_discount (app/pricing.py)",
                root_cause="Missing null guard on bulk_discount tier lookup in app/pricing.py",
                mitigation_worked="rollback to previous healthy release",
                fix_summary="Guard missing tier multiplier in bulk_discount",
                occurred_at="2026-10-12T10:00:00+00:00",
            )
        )
    return KnowledgeGraphSnapshot(
        service=ORDER_API_SERVICE,
        repo=ORDER_API_REPO,
        serving_sha=ORDER_API_SERVING_SHA,
        previous_healthy_sha=ORDER_API_PREVIOUS_SHA,
        endpoints=[
            CodeGraphEndpoint(
                route=ORDER_API_ROUTE,
                handler="app.orders.create_order",
                symbols=[
                    "app.orders.create_order",
                    "app.pricing.order_total",
                    "app.pricing.bulk_discount",
                    "app.coupons.apply_coupon",
                ],
                files=["app/orders.py", "app/pricing.py", "app/coupons.py"],
                tables=["orders", "pricing_tiers"],
            ),
            CodeGraphEndpoint(
                route="GET /orders/{id}",
                handler="app.orders.get_order",
                symbols=["app.orders.get_order"],
                files=["app/orders.py"],
                tables=["orders"],
            ),
        ],
        release_diff=[
            ReleaseDiffCommit(
                sha=ORDER_API_SERVING_SHA,
                message="Bulk discount tiers for 10+ items",
                files_changed=["app/pricing.py"],
                symbols_changed=["app.pricing.bulk_discount"],
            ),
            ReleaseDiffCommit(
                sha=ORDER_API_COUPON_SHA,
                message="Coupon codes on checkout",
                files_changed=["app/coupons.py"],
                symbols_changed=["app.coupons.apply_coupon"],
            ),
        ],
        past_incidents=precedents,
        log_signatures=[
            {
                "exc_type": "TypeError",
                "location": "app/pricing.py:42",
                "symbol": "bulk_discount",
                "route": ORDER_API_ROUTE,
                "count": 79,
                "sample": "unsupported operand type(s) for *: 'NoneType' and 'float'",
            }
        ],
    )


def _sample_order_api_webhook(provider: str, environment: str) -> dict[str, Any]:
    if provider == "pagerduty":
        return {
            "event": {
                "event_type": "incident.triggered",
                "occurred_at": "2026-11-15T14:00:00Z",
                "data": {
                    "id": f"PD-ORDER-{environment[:4].upper()}",
                    "title": f"Order API ({environment}) 5xx at 6.6% on POST /orders",
                    "urgency": "high_urgency",
                    "status": "triggered",
                    "service": {"summary": ORDER_API_SERVICE},
                    "custom_details": {
                        "environment": environment,
                        "route": ORDER_API_ROUTE,
                        "error_signature": "TypeError: bulk_discount NoneType * float in app/pricing.py",
                    },
                    "html_url": "https://pagerduty.example/incidents/PD-ORDER",
                },
            }
        }
    if provider == "opsgenie":
        return {
            "action": "Create",
            "alert": {
                "alertId": f"OG-ORDER-{environment[:4].upper()}",
                "message": f"Order API ({environment}) 5xx at 6.6%",
                "priority": "P1",
                "tags": [f"service:{ORDER_API_SERVICE}", f"env:{environment}"],
                "details": {
                    "service": ORDER_API_SERVICE,
                    "environment": environment,
                    "route": ORDER_API_ROUTE,
                    "error_signature": "TypeError: bulk_discount NoneType * float in app/pricing.py",
                },
            },
        }
    if provider == "datadog":
        return {
            "alert_id": f"DD-ORDER-{environment[:4].upper()}",
            "title": f"Order API ({environment}) 5xx spike",
            "alert_transition": "Triggered",
            "priority": "P1",
            "tags": f"service:{ORDER_API_SERVICE},env:{environment},route:{ORDER_API_ROUTE}",
            "error_signature": "TypeError: bulk_discount NoneType * float in app/pricing.py",
            "event_msg": "6.6% of POST /orders requests failing with 500",
        }
    if provider == "grafana":
        return {
            "status": "firing",
            "alerts": [
                {
                    "status": "firing",
                    "fingerprint": f"gf-order-{environment}",
                    "labels": {
                        "alertname": "OrderApiErrorRate",
                        "service": ORDER_API_SERVICE,
                        "env": environment,
                        "route": ORDER_API_ROUTE,
                        "severity": "critical",
                        "error_signature": "TypeError: bulk_discount NoneType * float in app/pricing.py",
                    },
                    "annotations": {"summary": f"Order API ({environment}) 5xx at 6.6%"},
                }
            ],
        }
    return {
        "action": "triggered",
        "data": {
            "issue": {
                "id": f"SENTRY-ORDER-{environment[:4].upper()}",
                "title": "TypeError: unsupported operand type(s) for *: 'NoneType' and 'float'",
                "culprit": "app.pricing.bulk_discount",
                "level": "error",
                "status": "unresolved",
                "project": {"slug": ORDER_API_SERVICE},
                "metadata": {"type": "TypeError", "value": "NoneType * float in bulk_discount"},
            },
            "event": {
                "environment": environment,
                "transaction": ORDER_API_ROUTE,
                "tags": [["service", ORDER_API_SERVICE], ["route", ORDER_API_ROUTE]],
            },
        },
    }


def run_order_api_incident_rehearsal(
    *,
    environment: str = "production",
    provider: str = "pagerduty",
    approve_as: Optional[str] = None,
    verification_outcome: str = "recovered",
    include_precedent: bool = True,
    policy: Optional[EnvironmentMitigationPolicy] = None,
    rate_guard: Optional[Tier1ActionRateGuard] = None,
    orchestrator: Optional[SREIncidentSquadOrchestrator] = None,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """Run deterministic end-to-end Order API D2 rehearsal and return run + diagram."""
    ts = _utc_now(now)
    kg = build_order_api_kg(include_precedent=include_precedent)
    orch = orchestrator or SREIncidentSquadOrchestrator(policy=policy, rate_guard=rate_guard)
    webhook = _sample_order_api_webhook(provider, environment)

    from .production import is_production_environment

    critic_dissent = DissentRecord(
        party="agent:adversarial_reviewer",
        seat="Reviewer",
        stance="reject" if is_production_environment(environment) else "concern",
        reason=f"Rollback also reverts coupon commit {ORDER_API_COUPON_SHA[:7]} shipped in the same release.",
        named_risk="Customers temporarily lose checkout coupon codes until forward fix ships.",
    )

    def _verifier(r: IncidentSquadRun) -> VerificationResult:
        if verification_outcome == "recovered":
            return VerificationResult(
                status="recovered",
                error_rate_pct=0.4,
                baseline_pct=0.3,
                requests_checked=1180,
                summary="Recovered: 0.4% of 1,180 POST /orders requests failed (baseline 0.3%).",
                checked_at=(ts + timedelta(seconds=180)).isoformat(),
            )
        return VerificationResult(
            status="failed",
            error_rate_pct=6.1,
            baseline_pct=0.3,
            requests_checked=920,
            summary="Still failing: 6.1% of 920 POST /orders requests returned 5xx after rollback.",
            checked_at=(ts + timedelta(seconds=180)).isoformat(),
        )

    run = orch.start_incident(
        kg=kg,
        provider=provider,
        webhook_payload=webhook,
        mitigation_action="rollback",
        critic_dissent=critic_dissent,
        verifier=_verifier,
        now=ts,
    )

    if approve_as and run.status == "needs_you":
        run = orch.approve_mitigation(
            run,
            actor=approve_as,
            action="approve",
            note="Approved rollback with forward fix queued",
            now=ts + timedelta(seconds=120),
        )

    diagram = build_incident_flow_diagram(run)
    return {
        "run": run,
        "kg": kg,
        "diagram": diagram,
        "orchestrator": orch,
    }


__all__ = [
    "ApprovalCard",
    "AuditEvent",
    "BudgetReservation",
    "ChangeSet",
    "CodeGraphEndpoint",
    "DEFAULT_SQUAD_MEMBERS",
    "DissentRecord",
    "EnvironmentMitigationPolicy",
    "EscalationRecord",
    "FixPullRequest",
    "HardeningItem",
    "IncidentSquadRun",
    "KnowledgeGraphSnapshot",
    "MAX_EDGE_WORDS",
    "MAX_NODE_WORDS",
    "MitigationExecution",
    "MitigationProposal",
    "ORDER_API_COUPON_SHA",
    "ORDER_API_PREVIOUS_SHA",
    "ORDER_API_REPO",
    "ORDER_API_ROUTE",
    "ORDER_API_SERVICE",
    "ORDER_API_SERVING_SHA",
    "PastIncidentPrecedent",
    "PostmortemRecord",
    "RCAFinding",
    "RecalledLearning",
    "ReleaseDiffCommit",
    "ResourceReceipt",
    "RollbackPlan",
    "SREIncidentSquadOrchestrator",
    "SquadLease",
    "SquadMember",
    "TIER1_COOLDOWN_SECONDS",
    "Tier1ActionRateGuard",
    "VerificationResult",
    "build_incident_flow_diagram",
    "build_order_api_kg",
    "clamp_words",
    "run_order_api_incident_rehearsal",
]
