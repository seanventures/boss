"""Synthetic attestation data: invented controls and people only."""
from __future__ import annotations

from datetime import date, datetime, timezone

from .memory import InMemoryStore, RecordingPorts
from .models import ControlRef, EscalationPolicy
from .service import AttestationService

CONTROLS: tuple[ControlRef, ...] = (
    ControlRef("CTL-001", owner="owner.alpha", frequency="quarterly",
               manager_role="role:risk-manager", head_role="role:compliance-head",
               title="Customer due diligence review"),
    ControlRef("CTL-002", owner="owner.beta", frequency="monthly",
               manager_role="role:risk-manager", head_role="role:compliance-head",
               title="Transaction monitoring tuning"),
    ControlRef("CTL-003", owner="owner.gamma", frequency="annual",
               manager_role="role:ops-manager", head_role="role:compliance-head",
               title="Record retention check"),
)


def build_service(now: datetime = datetime(2027, 1, 1, tzinfo=timezone.utc),
                  policy: EscalationPolicy = EscalationPolicy()
                  ) -> tuple[AttestationService, InMemoryStore, RecordingPorts]:
    store, ports = InMemoryStore(), RecordingPorts()
    svc = AttestationService(store=store, controls=lambda: CONTROLS, notifier=ports, audit=ports,
                             tasks=ports, approvals=ports, policy=policy, clock=lambda: now,
                             first_period_start=date(2026, 10, 1))
    return svc, store, ports
