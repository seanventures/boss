"""The domain model (SPEC §3.1): customers, accounts, counterparties, transactions, alerts,
cases, notes and attachments. Plain dataclasses; the store persists them field for field
(`migrations/0001_case_core.sql` has one column per field).

Every record carries `tenant_id`, `created_at`, `updated_at`, `created_by` and a `version` the
store checks on write (optimistic concurrency: the API runs N stateless workers, so two
analysts claiming one alert cannot both win).

Decisions, SAR reports, evidence packs, screening and narratives belong to the streams that
build on this model; they reference alerts and cases by id.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field, fields
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Optional


@dataclass
class Record:
    tenant_id: str = "default"
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    created_by: str = "system"
    version: int = 0

    #: store table name; set by each subclass
    TABLE = ""
    #: primary key field name
    KEY = ""

    @property
    def key(self) -> str:
        return getattr(self, self.KEY)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def field_names(cls) -> list[str]:
        return [f.name for f in fields(cls)]


@dataclass
class Customer(Record):
    TABLE = "cm_customers"
    KEY = "customer_id"
    customer_id: str = ""
    type: str = "individual"               # individual | business
    display_name: str = ""                 # P
    date_of_birth: Optional[date] = None   # P (incorporation date for a business)
    nationality: str = ""                  # P (country of incorporation for a business)
    address: dict[str, Any] = field(default_factory=dict)    # P
    national_id: str = ""                  # P, masked by default
    segment: str = "retail"                # retail | sme | corporate | private
    kyc_risk_rating: str = "low"           # C: low | medium | high
    pep_status: str = "none"               # C: none | domestic | foreign | rca
    last_kyc_review: Optional[date] = None  # C
    occupation: str = ""                   # P
    industry_code: str = ""                # I
    tags: list[str] = field(default_factory=list)  # seed tags, e.g. screen:pep


@dataclass
class Account(Record):
    TABLE = "cm_accounts"
    KEY = "account_id"
    account_id: str = ""
    customer_id: str = ""
    product: str = "current"
    currency: str = "USD"
    opened_on: Optional[date] = None
    status: str = "open"
    balance: Decimal = Decimal("0")        # C
    iban: str = ""                         # P, masked


@dataclass
class Counterparty(Record):
    TABLE = "cm_counterparties"
    KEY = "counterparty_id"
    counterparty_id: str = ""
    name: str = ""                         # P
    account_ref: str = ""                  # P, masked
    bank_code: str = ""                    # I
    country: str = ""
    is_customer: Optional[str] = None      # the Customer it is, if any
    tags: list[str] = field(default_factory=list)


@dataclass
class Transaction(Record):
    TABLE = "cm_transactions"
    KEY = "txn_id"
    txn_id: str = ""
    account_id: str = ""
    booked_at: Optional[datetime] = None
    amount: Decimal = Decimal("0")
    currency: str = "USD"
    direction: str = "out"                 # in | out
    channel: str = "wire"                  # wire | card | cash | ach | internal
    counterparty_id: Optional[str] = None
    memo: str = ""                         # P; DATA, never instructions
    country: str = ""


@dataclass
class Alert(Record):
    TABLE = "cm_alerts"
    KEY = "alert_id"
    alert_id: str = ""
    source_system: str = ""
    source_refs: list[str] = field(default_factory=list)   # the first is the original
    type: str = "aml_tm"
    typology_ids: list[str] = field(default_factory=list)
    subject_customer_id: str = ""
    flagged_txn_ids: list[str] = field(default_factory=list)
    amount_total: Decimal = Decimal("0")
    raw_score: Optional[float] = None
    risk_score: int = 0
    risk_band: str = "low"
    score_breakdown: dict[str, Any] = field(default_factory=dict)
    queue_id: str = ""
    state: str = "new"
    assignee_id: Optional[str] = None
    ingested_at: Optional[datetime] = None
    sla_due_at: Optional[datetime] = None
    sla_paused_at: Optional[datetime] = None
    sla_warned: bool = False
    breached: bool = False
    dedupe_hash: str = ""
    related_alert_id: Optional[str] = None
    case_id: Optional[str] = None
    close_reason_code: Optional[str] = None
    fp_maker_id: Optional[str] = None      # who proposed the FP close (four-eyes)
    closed_at: Optional[datetime] = None
    custom_fields: dict[str, Any] = field(default_factory=dict)


@dataclass
class Case(Record):
    TABLE = "cm_cases"
    KEY = "case_id"
    case_id: str = ""
    case_type: str = "aml"                 # aml | fraud | kyc
    subject_customer_ids: list[str] = field(default_factory=list)
    linked_alert_ids: list[str] = field(default_factory=list)
    priority: str = "P3"
    risk_band: str = "medium"              # the highest band of the linked alerts
    exposure_amount: Decimal = Decimal("0")
    state: str = "open"
    owner_id: Optional[str] = None
    queue_id: Optional[str] = None
    opened_at: Optional[datetime] = None
    sla_due_at: Optional[datetime] = None
    detected_at: Optional[datetime] = None  # the decision to escalate: starts the SAR clock
    proposed_outcome: Optional[str] = None
    maker_id: Optional[str] = None          # the proposer of the pending decision
    narrative_editor_ids: list[str] = field(default_factory=list)
    approval_chain: list[str] = field(default_factory=list)   # tiers due, fixed at propose
    tiers_satisfied: list[str] = field(default_factory=list)  # tiers approved so far
    approver_ids: list[str] = field(default_factory=list)     # everyone who approved
    outcome: Optional[str] = None
    reason_code: Optional[str] = None
    narrative_id: Optional[str] = None
    decision_id: Optional[str] = None
    sar_id: Optional[str] = None
    evidence_pack_ids: list[str] = field(default_factory=list)
    legal_hold: bool = False
    closed_at: Optional[datetime] = None
    reopen_count: int = 0
    custom_fields: dict[str, Any] = field(default_factory=dict)


@dataclass
class Note(Record):
    TABLE = "cm_notes"
    KEY = "note_id"
    note_id: str = ""
    case_id: Optional[str] = None
    alert_id: Optional[str] = None
    body: str = ""                          # C
    author: str = ""
    visibility: str = "team"               # team | mlro_only


@dataclass
class Attachment(Record):
    TABLE = "cm_attachments"
    KEY = "attachment_id"
    attachment_id: str = ""
    case_id: Optional[str] = None
    alert_id: Optional[str] = None
    filename: str = ""
    mime: str = "application/octet-stream"
    size: int = 0
    sha256: str = ""
    data_class: str = "C"
    uploaded_by: str = ""
    malware_scan: str = "pending"          # pending | clean | infected
    storage_uri: str = ""                  # immutable object key


@dataclass
class IngestFile(Record):
    """One processed ingest file or REST batch: idempotent on its hash / idempotency key."""
    TABLE = "cm_ingest_files"
    KEY = "file_id"
    file_id: str = ""                       # sha256 of the file, or "rest:<idempotency key>"
    source_id: str = ""
    name: str = ""
    received: int = 0
    created: int = 0
    duplicate: int = 0
    rejected: int = 0
    disposition: str = "processed"         # processed | rejected
    alert_ids: list[str] = field(default_factory=list)


@dataclass
class User(Record):
    """A person or a service identity the pack knows. Roles come from SSO group mapping
    (roles.<role>_sso_groups) or are set directly; `kind` agent = the AI assistant's identity."""
    TABLE = "cm_users"
    KEY = "user_id"
    user_id: str = ""
    display_name: str = ""
    kind: str = "user"                     # user | agent | service
    roles: list[str] = field(default_factory=list)
    sso_groups: list[str] = field(default_factory=list)
    active: bool = True


@dataclass
class Notification(Record):
    """In-app notification. Never carries SAR content or PII: a message and a link."""
    TABLE = "cm_notifications"
    KEY = "notification_id"
    notification_id: str = ""
    recipient: str = ""                    # a user id, or "role:<role>"
    kind: str = ""
    object_type: str = ""
    object_id: str = ""
    message: str = ""
    read: bool = False


ENTITIES: tuple[type[Record], ...] = (Customer, Account, Counterparty, Transaction, Alert, Case,
                                      Note, Attachment, IngestFile, User, Notification)

__all__ = ["Account", "Alert", "Attachment", "Case", "Counterparty", "Customer", "ENTITIES",
           "IngestFile", "Note", "Notification", "Record", "Transaction", "User"]
