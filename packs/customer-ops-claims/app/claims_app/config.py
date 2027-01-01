"""The configuration the claims app runs on: the pack's own `overlay_schema` defaults (read from
boss-pack.yaml, the ONE place a default lives) with the customer's overlay on top.

The overlay is what the onboarding/customization agent writes; BOSS hands it to the app as a
file (`CLAIMS_OVERLAY_PATH`) or inline JSON (`CLAIMS_OVERLAY_JSON`). An overlay key the pack
does not declare, or a value of the wrong type, is refused at start, key by key, with the
framework's own validator (boss_engine.packs.validate_overlay)."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional

import yaml

from boss_engine.packs import effective_config, validate_overlay

APP_ROOT = Path(__file__).resolve().parents[1]
PACK_ROOT = APP_ROOT.parent
MANIFEST_PATH = PACK_ROOT / "boss-pack.yaml"

#: The staff roles that hold claim authority, lowest first. A role's reserve and payout limits
#: are the overlay's `limits.<role>_reserve_limit` / `limits.<role>_payout_limit`.
AUTHORITY_ROLES = ("adjuster", "senior_adjuster", "claims_manager", "claims_director")
#: Every staff role the app knows. `ai_assessor` is the AI's service identity: it may write an
#: assessment and nothing else (no decision, no approval, no payment).
ALL_ROLES = ("intake_agent",) + AUTHORITY_ROLES + ("siu_investigator", "auditor", "ai_assessor")

QUEUES = ("fast_track", "standard", "complex", "siu_review", "coverage_review")


class ConfigError(ValueError):
    def __init__(self, errors: list[str]):
        self.errors = errors
        super().__init__("invalid claims configuration: " + "; ".join(errors))


def load_manifest(path: Optional[Path] = None) -> dict[str, Any]:
    target = Path(os.environ.get("CLAIMS_PACK_MANIFEST") or path or MANIFEST_PATH)
    return yaml.safe_load(target.read_text(encoding="utf-8"))


def _overlay_from_env() -> dict[str, Any]:
    inline = os.environ.get("CLAIMS_OVERLAY_JSON")
    if inline:
        return json.loads(inline)
    path = os.environ.get("CLAIMS_OVERLAY_PATH")
    if path:
        return yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    return {}


@dataclass(frozen=True)
class ClaimsConfig:
    """The effective configuration, section -> key -> value, plus typed accessors."""

    sections: Mapping[str, Mapping[str, Any]]

    def get(self, section: str, key: str) -> Any:
        return self.sections[section][key]

    # -- limits ----------------------------------------------------------------------------
    def reserve_limit_minor(self, role: str) -> int:
        if role not in AUTHORITY_ROLES:
            return 0
        return int(round(float(self.get("limits", f"{role}_reserve_limit")) * 100))

    def payout_limit_minor(self, role: str) -> int:
        if role not in AUTHORITY_ROLES:
            return 0
        return int(round(float(self.get("limits", f"{role}_payout_limit")) * 100))

    @property
    def fast_track_max_minor(self) -> int:
        return int(round(float(self.get("limits", "fast_track_max")) * 100))

    # -- rules -----------------------------------------------------------------------------
    def rule(self, key: str) -> Any:
        return self.get("rules", key)

    def sla_target(self, queue: str) -> dict[str, float]:
        targets = self.rule("sla_targets")
        return dict(targets.get(queue) or targets["standard"])

    @property
    def max_document_bytes(self) -> int:
        return int(float(self.rule("max_document_mb")) * 1024 * 1024)

    def as_dict(self) -> dict[str, Any]:
        return {s: dict(v) for s, v in self.sections.items()}


def build_config(overlay: Optional[Mapping[str, Any]] = None,
                 manifest: Optional[dict[str, Any]] = None) -> ClaimsConfig:
    manifest = manifest or load_manifest()
    overlay = dict(overlay if overlay is not None else _overlay_from_env())
    errors = validate_overlay(overlay, manifest)
    if errors:
        raise ConfigError(errors)
    sections = effective_config(manifest, overlay)
    problems = []
    for role in AUTHORITY_ROLES:
        for kind in ("reserve", "payout"):
            if float(sections["limits"][f"{role}_{kind}_limit"]) < 0:
                problems.append(f"limits.{role}_{kind}_limit must not be negative")
    # Authority only grows up the ladder: a manager never holds less than an adjuster.
    for kind in ("reserve", "payout"):
        values = [float(sections["limits"][f"{r}_{kind}_limit"]) for r in AUTHORITY_ROLES]
        if values != sorted(values):
            problems.append(f"limits.*_{kind}_limit must not decrease up the authority ladder "
                            f"({' <= '.join(AUTHORITY_ROLES)})")
    if problems:
        raise ConfigError(problems)
    return ClaimsConfig(sections)
