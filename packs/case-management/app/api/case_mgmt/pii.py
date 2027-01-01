"""Views: PII masking (SPEC §7.3, AT-26), SAR redaction for tipping-off protection (AT-16),
and custom-field validation (overlay `fields.*`).

P fields are masked in lists by default. Case roles (analyst, investigator, checker, mlro) may
unmask on view, and the unmask is logged (`pii.unmask`). QA and admin never unmask; an auditor
sees P fields only when `auditor_pii_unmasked` is true.
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any, Mapping, Optional

from .config import PackConfig
from .model import Alert, Case, Customer

CASE_ROLES = ("analyst", "investigator", "checker", "mlro")
P_FIELDS_CUSTOMER = ("display_name", "date_of_birth", "nationality", "address", "national_id",
                     "occupation")
SAR_STATES = ("sar_drafting", "sar_ready", "sar_filed")
SAR_OUTCOMES = ("sar_filed", "str_filed")


def plain(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {k: plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [plain(v) for v in value]
    return value


def mask_text(value: str, keep: int = 0) -> str:
    if not value:
        return value
    return "•••• " + value[-keep:] if keep else "••••"


def can_unmask(actor, config: PackConfig) -> bool:
    if actor.has(*CASE_ROLES):
        return True
    return actor.has("auditor") and bool(config.get("rules", "auditor_pii_unmasked"))


def customer_view(customer: Optional[Customer], actor, config: PackConfig, *,
                  unmask: bool = False) -> Optional[dict[str, Any]]:
    if customer is None:
        return None
    out = plain(customer.to_dict())
    out.pop("tags", None)
    show = unmask and can_unmask(actor, config)
    if not show:
        out["display_name"] = _label(customer)
        for f in P_FIELDS_CUSTOMER[1:]:
            if f == "national_id":
                out[f] = mask_text(customer.national_id, 4)
            elif f == "address":
                out[f] = {"masked": True} if customer.address else {}
            else:
                out[f] = "••••" if out.get(f) else out.get(f)
    out["masked"] = not show
    out["can_unmask"] = can_unmask(actor, config)
    return out


def _label(customer: Customer) -> str:
    """The masked list label: the subject's reference, not their name."""
    return f"Subject {customer.customer_id}"


def alert_dict(alert: Alert) -> dict[str, Any]:
    return plain(alert.to_dict())


def case_dict(case: Case, *, sar_visible: bool) -> dict[str, Any]:
    """A case as a user sees it. Outside the SAR circle nothing says a SAR exists: the SAR
    states read as `pending_closure`, a SAR outcome and the sar id are withheld."""
    out = plain(case.to_dict())
    restricted = not sar_visible and (case.state in SAR_STATES or case.sar_id is not None
                                      or case.proposed_outcome in SAR_OUTCOMES
                                      or case.outcome in SAR_OUTCOMES)
    if restricted:
        if out["state"] in SAR_STATES:
            out["state"] = "pending_closure"
        for k in ("proposed_outcome", "outcome"):
            if out.get(k) in SAR_OUTCOMES:
                out[k] = "restricted" if case.state == "closed" else None
        out["sar_id"] = None
        out["detected_at"] = None
    out["sar_restricted"] = restricted
    return out


_FIELD_TYPES = {"string": str, "number": (int, float), "integer": int, "boolean": bool,
                "date": str, "enum": str}


def validate_custom(config: PackConfig, entity: str, values: Mapping[str, Any],
                    alert_type: Optional[str] = None) -> dict[str, Any]:
    """Custom fields (overlay fields.<entity>_fields): required ones present, types right,
    enum values among the options, undeclared keys refused. Raises ValueError(reason)."""
    declared = {f["key"]: f for f in config.custom_fields(entity, alert_type)}
    every = {f["key"] for f in config.values["fields"][f"{entity}_fields"]}
    out: dict[str, Any] = {}
    for key, value in values.items():
        if key.startswith("_"):
            out[key] = value
            continue
        if key not in every:
            raise ValueError(f"{key}: not a declared {entity} field")
        spec = declared.get(key)
        if spec is None:
            raise ValueError(f"{key}: does not apply to {alert_type} alerts")
        kind = spec.get("type", "string")
        if value is not None and value != "":
            if kind in ("number", "integer") and isinstance(value, str):
                try:
                    value = int(value) if kind == "integer" else float(value)
                except ValueError:
                    raise ValueError(f"{key}: expected {kind}") from None
            if kind == "boolean" and isinstance(value, str):
                value = value.strip().lower() in ("1", "true", "yes")
            if not isinstance(value, _FIELD_TYPES[kind]) or (
                    kind in ("number", "integer") and isinstance(value, bool)):
                raise ValueError(f"{key}: expected {kind}")
            if kind == "enum" and value not in (spec.get("options") or []):
                raise ValueError(f"{key}: must be one of {', '.join(spec.get('options') or [])}")
        out[key] = value
    for key, spec in declared.items():
        if spec.get("required") and (out.get(key) is None or out.get(key) == ""):
            raise ValueError(f"{key}: required")
    return out


__all__ = ["CASE_ROLES", "alert_dict", "can_unmask", "case_dict", "customer_view",
           "mask_text", "plain", "validate_custom"]
