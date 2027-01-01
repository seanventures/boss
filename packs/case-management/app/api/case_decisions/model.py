"""The minimal interface this stream needs from the case-core models (SPEC.md §3).

case-decisions codes against THESE shapes, not against case-core's tables: case-core's ORM rows
adapt to them in one place (`from_case_core`, added when its skeleton lands). Everything here is a
plain frozen dataclass so the maker-checker rules, the SAR draft and the evidence pack are pure
functions of their inputs, testable without a database, and the same on every worker (the API is
stateless: no module-level state, no in-process timers).

Identities are ids and roles only. A person's name is PII (class P) and never appears here.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import Enum
from typing import Any, Mapping, Optional


class ActorKind(str, Enum):
    USER = "user"
    AGENT = "agent"
    SYSTEM = "system"


#: The seven case roles (SPEC.md §1).
ROLES = frozenset({"analyst", "investigator", "checker", "mlro", "qa", "auditor", "admin"})


@dataclass(frozen=True)
class Actor:
    """Who is acting. `roles` come from the SSO group mapping (overlay `roles.<role>.sso_groups`);
    `groups` are the SSO groups themselves, used for per-group limits (`limits.users.<group>`)."""

    id: str
    kind: ActorKind = ActorKind.USER
    roles: frozenset[str] = frozenset()
    groups: frozenset[str] = frozenset()

    def has(self, role: str) -> bool:
        return role in self.roles

    @property
    def is_agent(self) -> bool:
        return self.kind is ActorKind.AGENT


class Band(str, Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class DecisionKind(str, Enum):
    FP_CLOSE = "fp_close"                  # an alert closed as false positive
    CASE_OUTCOME = "case_outcome"          # a case's outcome (close, FP, SAR, exit ...)
    RISK_RATING_CHANGE = "risk_rating_change"
    SAR_FILING = "sar_filing"
    SAR_WITHDRAW = "sar_withdraw"          # SPEC §4.2: itself maker-checker'd when configured
    REOPEN = "reopen"


#: Case outcomes (SPEC.md §3.1 Case.outcome). `escalate` is not an outcome: it is a transition.
OUTCOMES = ("no_action", "false_positive", "risk_rating_changed", "exit_relationship",
            "sar_filed", "str_filed", "referred_fraud_ops")
SAR_OUTCOMES = frozenset({"sar_filed", "str_filed"})
#: Outcomes a sanctions true match forbids (SPEC §6.1.4): only escalate, SAR or exit remain.
SANCTION_BLOCKED_OUTCOMES = frozenset({"no_action", "false_positive", "risk_rating_changed",
                                       "referred_fraud_ops"})


@dataclass(frozen=True)
class ScreeningHit:
    hit_id: str
    list_name: str                          # sanctions | pep | adverse_media
    match_score: int
    disposition: str = "unreviewed"         # unreviewed | true_match | possible | false_match
    disposition_reason: Optional[str] = None
    dispositioned_by: Optional[str] = None
    subject_ref: Optional[str] = None       # customer or counterparty id (never a name)


@dataclass(frozen=True)
class Transaction:
    txn_id: str
    account_id: str
    booked_at: datetime
    amount: Decimal
    currency: str
    direction: str
    channel: str
    counterparty_id: Optional[str] = None
    country: Optional[str] = None
    flagged: bool = False


@dataclass(frozen=True)
class Attachment:
    attachment_id: str
    filename: str
    mime: str
    sha256: str
    size: int
    data_class: str
    uploaded_by: str
    content: Optional[bytes] = None         # the original file, when the pack is built


@dataclass(frozen=True)
class Note:
    note_id: str
    author: str
    body: str
    at: datetime
    visibility: str = "team"                # team | mlro_only


@dataclass(frozen=True)
class Narrative:
    version: int
    body: str
    citations: tuple[Mapping[str, Any], ...] = ()
    produced_by: str = ""                   # "agent:<role>" or a user id
    model_id: Optional[str] = None
    prompt_hash: Optional[str] = None
    unsupported_sentences: int = 0
    editors: frozenset[str] = frozenset()   # every user who edited ANY version (they are makers)
    accepted_by: Optional[str] = None


@dataclass(frozen=True)
class StateChange:
    at: datetime
    from_state: Optional[str]
    to_state: str
    actor: str
    action: str


@dataclass(frozen=True)
class CaseFacts:
    """A read-only snapshot of one case: everything a decision, a SAR draft or an evidence pack
    reads. case-core builds it from its rows; this stream never writes it."""

    case_id: str
    tenant_id: str
    case_type: str                          # aml | fraud | kyc
    state: str
    risk_band: Band                         # the highest band of the linked alerts
    exposure_amount: Decimal
    currency: str
    owner_id: Optional[str]
    subject_customer_ids: tuple[str, ...]
    linked_alert_ids: tuple[str, ...] = ()
    typology_ids: tuple[str, ...] = ()
    priority: str = "P3"
    opened_at: Optional[datetime] = None
    detected_at: Optional[datetime] = None  # the decision to escalate; starts the SAR clock
    kyc_snapshot: Mapping[str, Any] = field(default_factory=dict)
    transactions: tuple[Transaction, ...] = ()
    graph_edges: tuple[Mapping[str, Any], ...] = ()   # {id, source, target, kind}
    screening_hits: tuple[ScreeningHit, ...] = ()
    narrative: Optional[Narrative] = None
    notes: tuple[Note, ...] = ()
    attachments: tuple[Attachment, ...] = ()
    checklist: Mapping[str, bool] = field(default_factory=dict)
    timeline: tuple[StateChange, ...] = ()
    legal_hold: bool = False
    config_version: Optional[str] = None
    config_hash: Optional[str] = None

    @property
    def unreviewed_hits(self) -> tuple[ScreeningHit, ...]:
        return tuple(h for h in self.screening_hits if h.disposition == "unreviewed")

    @property
    def sanctions_true_match(self) -> bool:
        return any(h.list_name == "sanctions" and h.disposition == "true_match"
                   for h in self.screening_hits)
