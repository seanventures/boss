"""Solution Packs (G1): one installable, versioned bundle (docs/packs/FORMAT.md).

A Solution Pack is a `boss-pack.yaml` manifest plus the files it names: an app starter, a
domain model with synthetic seed data, exportable BOSS workflows, role agents with skills and
MCP grants, guardrails, integrations with mock providers, an ops pack, evidence, docs and
acceptance tests. Customers customize only through a configuration overlay (roles, limits,
fields, forms, rules, branding, integrations) — they never fork, so pack upgrades keep their
customizations through a reported (never silent) 3-way merge.

This package owns:
  schema.py     the JSON Schema for boss-pack.yaml and for a customer overlay
  validator.py  manifest and overlay validation (PackValidationError lists every finding)
  integrity.py  the content checksum and the optional signature (tampered packs are refused)
  overlay.py    the overlay model and the 3-way merge (base pack, new pack, customer overlay)
  service.py    install / upgrade / uninstall / status against solution_pack_installs, audited
"""
from __future__ import annotations

from .integrity import PackIntegrityError, compute_checksum, seal, sign, verify
from .overlay import OVERLAY_SECTIONS, OverlayError, effective_config, three_way_merge, validate_overlay
from .schema import MANIFEST_SCHEMA, OVERLAY_DOCUMENT_SCHEMA
from .service import (
    PackAlreadyInstalledError,
    PackNotInstalledError,
    RETENTION_CHOICES,
    get_status,
    install,
    list_installs,
    uninstall,
    upgrade,
)
from .validator import PackValidationError, load_manifest_yaml, validate_manifest

__all__ = [
    "MANIFEST_SCHEMA",
    "OVERLAY_DOCUMENT_SCHEMA",
    "OVERLAY_SECTIONS",
    "RETENTION_CHOICES",
    "OverlayError",
    "PackAlreadyInstalledError",
    "PackIntegrityError",
    "PackNotInstalledError",
    "PackValidationError",
    "compute_checksum",
    "effective_config",
    "get_status",
    "install",
    "list_installs",
    "load_manifest_yaml",
    "seal",
    "sign",
    "three_way_merge",
    "uninstall",
    "upgrade",
    "validate_manifest",
    "validate_overlay",
    "verify",
]
