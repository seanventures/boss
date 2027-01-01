"""Attestation data types."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from enum import StrEnum
from typing import Any, Optional

FREQUENCIES = ("daily", "weekly", "monthly", "quarterly", "semiannual", "annual")


class Outcome(StrEnum):
    ATTESTED = "attested"
    EXCEPTION = "exception"


class AttestationError(ValueError):
    """A refused attestation. `code` is safe to show."""

    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code


class SelfClosureRefused(AttestationError):
    """The person who raised an exception may not attest its closure."""

    def __init__(self) -> None:
        super().__init__("self_closure_refused",
                         "an exception cannot be closed by the person who raised it")


@dataclass(frozen=True)
class Period:
    key: str          # "2027-01", "2027-Q1", "2027", "2027-W03", "2027-01-05"
    start: date       # first day
    end: date         # last day (inclusive)
    frequency: str


@dataclass(frozen=True)
class ControlRef:
    """What attestation needs to know about a control (the mapping stream owns the rest)."""
    control_id: str
    owner: str                      # principal id or role key of the control owner
    frequency: str = "quarterly"
    manager_role: Optional[str] = None    # escalation level 1
    head_role: Optional[str] = None       # escalation level 2 (compliance head)
    title: str = ""


@dataclass(frozen=True)
class EscalationPolicy:
    """Days past due at which each level is told. Level 0 (owner) starts at `owner_days` past due."""
    owner_days: int = 1
    manager_days: int = 7
    head_days: int = 14
    grace_days: int = 10     # days after a period ends before it is due

    def __post_init__(self) -> None:
        if not (1 <= self.owner_days <= self.manager_days <= self.head_days):
            raise ValueError("thresholds must satisfy 1 <= owner <= manager <= head")
        if self.grace_days < 0:
            raise ValueError("grace_days must be >= 0")

    def level_for(self, days_overdue: int) -> Optional[int]:
        if days_overdue >= self.head_days:
            return 2
        if days_overdue >= self.manager_days:
            return 1
        if days_overdue >= self.owner_days:
            return 0
        return None


@dataclass(frozen=True)
class Attestation:
    id: str
    control_id: str
    period: str
    attester: str
    statement: str
    outcome: Outcome
    evidence_refs: tuple[str, ...] = ()
    attested_at: Optional[datetime] = None
    closes: Optional[str] = None   # id of the exception attestation this one closes

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "control_id": self.control_id, "period": self.period,
                "attester": self.attester, "statement": self.statement,
                "outcome": str(self.outcome), "evidence_refs": list(self.evidence_refs),
                "attested_at": self.attested_at.isoformat() if self.attested_at else None,
                "closes": self.closes}


@dataclass
class Escalation:
    control_id: str
    period: str
    level: int
    recipient: str
    days_overdue: int
    due: date
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def dedupe_key(self) -> str:
        return f"attest:{self.control_id}:{self.period}:L{self.level}"
