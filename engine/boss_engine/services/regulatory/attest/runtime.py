"""The process-wide wiring the API routes use.

The obligations, mapping and gaps streams each own their data; until they merge, the API runs on
an in-memory store and empty sources, and those streams call `configure` with their real ones.
Attestation records are in memory in this PR (see docs/packs/regulatory/ATTESTATION.md).
"""
from __future__ import annotations

from typing import Any, Callable, Iterable, Optional

from .memory import InMemoryStore, RecordingPorts
from .models import ControlRef, EscalationPolicy
from .service import AttestationService


class Runtime:
    def __init__(self) -> None:
        self.store: Any = InMemoryStore()
        self.controls: Callable[[], Iterable[ControlRef]] = lambda: ()
        self.chain_source: Any = _EmptySource()
        self.policy = EscalationPolicy()
        self._fallback = RecordingPorts()
        self.notifier: Any = self._fallback
        self.audit: Any = self._fallback
        self.tasks: Any = self._fallback
        self.approvals: Any = self._fallback
        self.sign_bundle: Optional[Callable[[bytes], dict]] = None

    def service(self, *, audit: Any = None) -> AttestationService:
        return AttestationService(store=self.store, controls=self.controls, notifier=self.notifier,
                                  audit=audit or self.audit, tasks=self.tasks,
                                  approvals=self.approvals, policy=self.policy)

    def can_attest(self, control_id: str, principal: str) -> bool:
        """The owner may attest; a role-keyed owner is resolved by the caller's role check."""
        for c in self.controls():
            if c.control_id == control_id:
                return c.owner == principal or c.owner.startswith("role:")
        return False


class _EmptySource:
    def obligations(self):
        return []

    def controls_for(self, obligation_id):
        return []

    def evidence_for(self, control_id):
        return []


runtime = Runtime()


def configure(**kwargs: Any) -> Runtime:
    for k, v in kwargs.items():
        if not hasattr(runtime, k):
            raise AttributeError(k)
        setattr(runtime, k, v)
    return runtime
