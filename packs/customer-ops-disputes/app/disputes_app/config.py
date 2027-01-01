"""The configuration the disputes app runs on: the pack's overlay_schema defaults with the
customer's configuration overlay on top (docs/packs/FORMAT.md). The app never reads a setting
from anywhere else, so what the onboarding agent writes into the overlay is what runs.

Sources:
  DISPUTES_PACK_MANIFEST  the pack's boss-pack.yaml (default: the one beside this app)
  DISPUTES_OVERLAY_PATH   the customer's overlay YAML (optional; no overlay = pack defaults)

The merge is the framework's own (`boss_engine.packs.effective_config`), and an overlay the
pack does not allow is refused at start with every finding (`validate_overlay`).
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional

import yaml

PACK_ROOT = Path(__file__).resolve().parents[2]
MANIFEST_PATH = PACK_ROOT / "boss-pack.yaml"

#: Staff roles, lowest approval authority first. `assistant` is the AI role agent and
#: `customer` the cardholder; neither approves anything.
APPROVER_ROLES = ("analyst", "supervisor", "manager")
STAFF_ROLES = ("service_rep", "analyst", "supervisor", "manager", "auditor", "admin")


class ConfigError(ValueError):
    def __init__(self, errors: list[str]):
        self.errors = errors
        super().__init__("the configuration overlay is not valid for this pack: "
                         + "; ".join(errors))


def load_manifest(path: Optional[Path] = None) -> dict[str, Any]:
    from boss_engine.packs import load_manifest_yaml

    target = Path(path or os.environ.get("DISPUTES_PACK_MANIFEST") or MANIFEST_PATH)
    return load_manifest_yaml(target.read_text(encoding="utf-8"))


def load_overlay(path: Optional[str] = None) -> dict[str, Any]:
    target = path or os.environ.get("DISPUTES_OVERLAY_PATH") or ""
    if not target:
        return {}
    data = yaml.safe_load(Path(target).read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise ConfigError(["$: an overlay is a mapping of section -> {key: value}"])
    return data


@dataclass(frozen=True)
class Settings:
    """The effective configuration, read through named accessors so a typo is a crash in a
    test, not a silent default in production."""

    sections: Mapping[str, Mapping[str, Any]]

    def get(self, section: str, key: str) -> Any:
        return self.sections[section][key]

    # ---- limits -------------------------------------------------------------------------
    def approval_limit_usd(self, role: str) -> float:
        if role not in APPROVER_ROLES:
            return 0.0
        return float(self.get("limits", f"approval_limit_{role}_usd"))

    def fx_to_usd(self, currency: str) -> float:
        rates = self.get("limits", "fx_to_usd") or {}
        if currency not in rates:
            raise ValueError(f"no fx_to_usd rate for {currency} in the overlay's limits")
        return float(rates[currency])

    @property
    def max_provisional_credit_usd(self) -> float:
        return float(self.get("limits", "max_provisional_credit_usd"))

    # ---- rules --------------------------------------------------------------------------
    @property
    def acknowledge_hours(self) -> int:
        return int(self.get("rules", "acknowledge_hours"))

    @property
    def provisional_credit_business_days(self) -> int:
        return int(self.get("rules", "provisional_credit_business_days"))

    @property
    def resolution_days(self) -> int:
        return int(self.get("rules", "resolution_days"))

    @property
    def at_risk_fraction(self) -> float:
        return float(self.get("rules", "at_risk_fraction"))

    @property
    def chargeback_filing_buffer_days(self) -> int:
        return int(self.get("rules", "chargeback_filing_buffer_days"))

    @property
    def offer_provisional_credit(self) -> bool:
        return bool(self.get("rules", "offer_provisional_credit"))

    @property
    def evidence_required_to_file(self) -> int:
        return int(self.get("rules", "evidence_required_to_file"))

    # ---- fields / forms -----------------------------------------------------------------
    @property
    def intake_extra_fields(self) -> list[dict[str, Any]]:
        return list(self.get("fields", "intake_extra_fields") or [])

    @property
    def customer_reason_codes(self) -> list[str]:
        return list(self.get("forms", "customer_reason_codes") or [])

    # ---- integrations -------------------------------------------------------------------
    def provider(self, name: str) -> str:
        return str(self.get("integrations", f"{name}_provider"))

    @property
    def connector_seed(self) -> int:
        return int(self.get("integrations", "connector_seed"))

    @property
    def sandbox(self) -> bool:
        return all(self.provider(n).startswith("mock_")
                   for n in ("card_network", "payments", "core_banking"))


def settings_from(manifest: dict[str, Any], overlay: Optional[dict[str, Any]]) -> Settings:
    from boss_engine.packs import effective_config, validate_overlay

    errors = validate_overlay(overlay or {}, manifest)
    if errors:
        raise ConfigError(errors)
    return Settings(sections=effective_config(manifest, overlay or {}))


def load_settings() -> Settings:
    return settings_from(load_manifest(), load_overlay())
