"""The obligation / control / mapping interface this stream codes against (Phase 3, #675).

Three streams produce what attestation and the report read:
    feat/p3-ingest   rulebook PDF/HTML -> the OBLIGATION REGISTER (obligations, by regulation/version)
    feat/p3-mapping  obligations -> the CONTROL LIBRARY -> implementing systems and code (code KG)
    feat/p3-gaps     a new or changed rule -> GAPS, each remediated by a governed BOSS build whose
                     evidence links back to the obligation
This stream (feat/p3-attest) only READS them, through `RegisterSource`. Until those land,
`StubRegister` (synthetic data, samples.py) stands in; the KG-backed adapter replaces it with no
change here. Every record is a frozen dataclass of plain values, so the same shapes serialize to
the report JSON and to the web client's types (app/web/lib/api/types.ts) one to one.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Optional, Protocol, Sequence

#: An obligation's lifecycle in the register (ingest): `new` and `changed` come from a rule change.
OBLIGATION_STATUSES = ("active", "new", "changed", "retired")
IMPLEMENTATION_KINDS = ("system", "code", "process")
EVIDENCE_KINDS = ("build", "test", "document", "link", "attestation")
MAPPING_STATUSES = ("approved", "proposed")
GAP_KINDS = ("missing_control", "impacted_control")
GAP_STATUSES = ("open", "remediating", "closed")


@dataclass(frozen=True)
class Obligation:
    id: str
    regulation: str
    version: str
    citation: str
    title: str
    text: str = ""
    status: str = "active"
    effective_from: Optional[date] = None


@dataclass(frozen=True)
class Control:
    id: str
    name: str
    description: str = ""
    #: The control's owner role in the library; the PERSON is assigned in attestation (assign_owner).
    owner_role: str = "control_owner"
    #: None = the overlay's cadence (rules.attestation_cadence).
    cadence: Optional[str] = None
    #: High-risk controls get maker-checker under the overlay's `high_risk` scope.
    high_risk: bool = False


@dataclass(frozen=True)
class Implementation:
    control_id: str
    kind: str
    ref: str
    description: str = ""


@dataclass(frozen=True)
class Evidence:
    id: str
    control_id: str
    kind: str
    uri: str
    title: str
    captured_at: Optional[datetime] = None
    #: Where it came from, e.g. the remediation build ("build:crun_..."); None when uploaded.
    source: Optional[str] = None
    obligation_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class Mapping:
    obligation_id: str
    control_id: str
    status: str = "approved"
    rationale: str = ""


@dataclass(frozen=True)
class Gap:
    id: str
    obligation_id: str
    kind: str
    summary: str
    control_id: Optional[str] = None
    status: str = "open"
    #: The governed BOSS build remediating it (feat/p3-gaps), once started.
    remediation_build: Optional[str] = None
    evidence_ids: tuple[str, ...] = field(default_factory=tuple)


class RegisterSource(Protocol):
    """What the register, the control library and the gap analysis expose to this stream."""

    def obligations(self) -> Sequence[Obligation]: ...
    def controls(self) -> Sequence[Control]: ...
    def mappings(self) -> Sequence[Mapping]: ...
    def implementations(self, control_id: str) -> Sequence[Implementation]: ...
    def evidence(self, control_id: str) -> Sequence[Evidence]: ...
    def gaps(self) -> Sequence[Gap]: ...


class Directory(Protocol):
    """Who people are, for escalation: the owner's manager, and who holds a role. The pack reads
    this from BOSS identity (SSO groups -> roles); StubDirectory stands in for tests and demos."""

    def manager_of(self, user_id: str) -> Optional[str]: ...
    def users_with_role(self, role: str) -> Sequence[str]: ...
    def display_name(self, user_id: str) -> str: ...


class StubRegister:
    """An in-memory RegisterSource over plain lists (samples.py seeds it)."""

    def __init__(self, *, obligations: Sequence[Obligation] = (), controls: Sequence[Control] = (),
                 mappings: Sequence[Mapping] = (), implementations: Sequence[Implementation] = (),
                 evidence: Sequence[Evidence] = (), gaps: Sequence[Gap] = ()):
        self._obligations = list(obligations)
        self._controls = list(controls)
        self._mappings = list(mappings)
        self._implementations = list(implementations)
        self._evidence = list(evidence)
        self._gaps = list(gaps)

    def obligations(self) -> Sequence[Obligation]:
        return list(self._obligations)

    def controls(self) -> Sequence[Control]:
        return list(self._controls)

    def mappings(self) -> Sequence[Mapping]:
        return list(self._mappings)

    def implementations(self, control_id: str) -> Sequence[Implementation]:
        return [i for i in self._implementations if i.control_id == control_id]

    def evidence(self, control_id: str) -> Sequence[Evidence]:
        return [e for e in self._evidence if e.control_id == control_id]

    def gaps(self) -> Sequence[Gap]:
        return list(self._gaps)

    def control(self, control_id: str) -> Optional[Control]:
        return next((c for c in self._controls if c.id == control_id), None)


def control_of(register: RegisterSource, control_id: str) -> Optional[Control]:
    return next((c for c in register.controls() if c.id == control_id), None)


class StubDirectory:
    def __init__(self, *, managers: Optional[dict[str, str]] = None,
                 roles: Optional[dict[str, Sequence[str]]] = None,
                 names: Optional[dict[str, str]] = None):
        self._managers = dict(managers or {})
        self._roles = {k: list(v) for k, v in (roles or {}).items()}
        self._names = dict(names or {})

    def manager_of(self, user_id: str) -> Optional[str]:
        return self._managers.get(user_id)

    def users_with_role(self, role: str) -> Sequence[str]:
        return list(self._roles.get(role, []))

    def display_name(self, user_id: str) -> str:
        return self._names.get(user_id, user_id)
