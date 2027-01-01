"""Attestation settings: the defaults, the customer overlay on top, and the rules no overlay changes.

The overlay (docs/packs/FORMAT.md) is closed sections of flat key -> value. This stream reads:

    rules.attestation_cadence          monthly | quarterly | semiannual | annual   (quarterly)
    rules.attestation_due_days         days after a period ends before it is due     (15)
    rules.attestation_min_evidence     evidence links an attestation must carry      (1)
    rules.escalation_manager_days      days overdue before the owner's manager hears (7)
    rules.escalation_lead_days         days overdue before the compliance lead hears (14)
    rules.attestation_maker_checker    all | high_risk | none                        (high_risk)
    roles.attestation_checker_role     who reviews under maker-checker    (compliance_reviewer)
    roles.compliance_lead_role         the last escalation step                (compliance_lead)
    roles.owner_manager_fallback_role  when the owner has no manager    (control_owner_manager)
    roles.attestation_admin_role       who assigns owners                     (compliance_admin)

Escalation is three steps: (1) the owner is notified on the due date, (2) the owner's manager (or
the fallback role) after `escalation_manager_days`, (3) the compliance lead after
`escalation_lead_days`.

FROZEN (no overlay changes them; `load` refuses with the reason): a statement is required; the
signer of an attestation can never be its checker (four-eyes); escalation steps are strictly
ordered (manager before lead) and the lead step is never switched off; every action is audited.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Optional

CADENCES: dict[str, int] = {"monthly": 1, "quarterly": 3, "semiannual": 6, "annual": 12}
MAKER_CHECKER_SCOPES = ("all", "high_risk", "none")

#: Every overlay key this stream reads, with its section, type and default. boss-pack.yaml's
#: overlay_schema for these keys is held equal to this table (test_attestation_config).
OVERLAY_KEYS: dict[str, tuple[str, type, Any]] = {
    "attestation_cadence": ("rules", str, "quarterly"),
    "attestation_due_days": ("rules", int, 15),
    "attestation_min_evidence": ("rules", int, 1),
    "escalation_manager_days": ("rules", int, 7),
    "escalation_lead_days": ("rules", int, 14),
    "attestation_maker_checker": ("rules", str, "high_risk"),
    "attestation_checker_role": ("roles", str, "compliance_reviewer"),
    "compliance_lead_role": ("roles", str, "compliance_lead"),
    "owner_manager_fallback_role": ("roles", str, "control_owner_manager"),
    "attestation_admin_role": ("roles", str, "compliance_admin"),
}

#: Keys an overlay might try that this pack freezes, with the answer an admin is told.
FROZEN: dict[str, str] = {
    "attestation_statement_optional": "an attestation always carries a statement",
    "attestation_self_review": "the signer can never review their own attestation (four-eyes)",
    "escalation_lead_enabled": "an overdue attestation always reaches the compliance lead",
    "attestation_audit_enabled": "every attestation action is audited",
}


class ConfigRefused(ValueError):
    """An overlay value the pack cannot take; the message is what the admin is told."""


@dataclass(frozen=True)
class AttestationConfig:
    cadence: str = "quarterly"
    due_days: int = 15
    min_evidence: int = 1
    escalation_manager_days: int = 7
    escalation_lead_days: int = 14
    maker_checker: str = "high_risk"
    checker_role: str = "compliance_reviewer"
    compliance_lead_role: str = "compliance_lead"
    owner_manager_fallback_role: str = "control_owner_manager"
    admin_role: str = "compliance_admin"

    def maker_checker_applies(self, *, high_risk: bool) -> bool:
        return self.maker_checker == "all" or (self.maker_checker == "high_risk" and high_risk)


_FIELD = {
    "attestation_cadence": "cadence", "attestation_due_days": "due_days",
    "attestation_min_evidence": "min_evidence",
    "escalation_manager_days": "escalation_manager_days",
    "escalation_lead_days": "escalation_lead_days",
    "attestation_maker_checker": "maker_checker", "attestation_checker_role": "checker_role",
    "compliance_lead_role": "compliance_lead_role",
    "owner_manager_fallback_role": "owner_manager_fallback_role",
    "attestation_admin_role": "admin_role",
}


def load(overlay: Optional[Mapping[str, Any]] = None) -> AttestationConfig:
    """Defaults + the overlay's keys for this stream. Keys of other streams are ignored (the generic
    overlay validator owns undeclared keys); a frozen key or a bad value is refused."""
    values: dict[str, Any] = {}
    for section, body in (overlay or {}).items():
        if not isinstance(body, Mapping):
            continue
        for key, value in body.items():
            if key in FROZEN:
                raise ConfigRefused(f"{section}.{key}: {FROZEN[key]}")
            spec = OVERLAY_KEYS.get(key)
            if spec is None or spec[0] != section:
                continue
            kind = spec[1]
            if kind is int and (isinstance(value, bool) or not isinstance(value, int)):
                raise ConfigRefused(f"{section}.{key} must be a whole number")
            if kind is str and (not isinstance(value, str) or not value.strip()):
                raise ConfigRefused(f"{section}.{key} must be a non-empty text")
            values[_FIELD[key]] = value.strip() if isinstance(value, str) else value
    cfg = AttestationConfig(**values)
    if cfg.cadence not in CADENCES:
        raise ConfigRefused(f"rules.attestation_cadence must be one of {', '.join(CADENCES)}")
    if cfg.maker_checker not in MAKER_CHECKER_SCOPES:
        raise ConfigRefused("rules.attestation_maker_checker must be one of "
                            + ", ".join(MAKER_CHECKER_SCOPES))
    if not 0 <= cfg.due_days <= 90:
        raise ConfigRefused("rules.attestation_due_days must be between 0 and 90")
    if not 0 <= cfg.min_evidence <= 20:
        raise ConfigRefused("rules.attestation_min_evidence must be between 0 and 20")
    if not 1 <= cfg.escalation_manager_days < cfg.escalation_lead_days <= 120:
        raise ConfigRefused("escalation steps must be ordered: 1 <= escalation_manager_days < "
                            "escalation_lead_days <= 120")
    if cfg.checker_role == cfg.compliance_lead_role == cfg.owner_manager_fallback_role:
        raise ConfigRefused("the checker, manager-fallback and compliance-lead roles cannot all be one role")
    return cfg
