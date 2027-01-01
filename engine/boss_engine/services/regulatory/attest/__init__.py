"""Periodic control attestation, overdue detection and escalation (Phase 3, Pack 2).

See docs/packs/regulatory/ATTESTATION.md. Pure logic over narrow ports: no network, no model.
"""
from .models import (  # noqa: F401
    Attestation, AttestationError, ControlRef, EscalationPolicy, Outcome, Period,
    SelfClosureRefused,
)
from .schedule import due_at, period_for, periods_between  # noqa: F401
from .service import AttestationService  # noqa: F401
