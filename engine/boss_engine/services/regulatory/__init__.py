"""Regulatory change to controls (Phase 3): the obligation register.

STABLE INTERFACE for other Phase 3 streams (mapping, gap analysis, remediation, attestation,
report). Import from ``boss_engine.services.regulatory``:

``ingest_rulebook(connection, *, project_id, payload, filename, version=None, rulebook_id=None,
title=None, regulator=None, effective_date=None, actor_kind="person", actor_ref=None,
replace=False, synthetic=False, refiner=None) -> dict``
    Parse a PDF, HTML or text rulebook (scripted, no model) and store its obligations in the KG.
    Returns ``rulebook_id``, ``version``, ``rulebook_version_id``, ``obligation_count``,
    ``previous_version`` and ``diff`` (against the previous version, else None).

``list_obligations(connection, *, project_id, rulebook_id=None, version=None, status=None,
type=None, data_class=None, query=None, limit=200, offset=0) -> {"obligations": [...], "total": n}``
    Each obligation: ``id`` (KG node id), ``key``, ``obligation_key`` (stable across versions),
    ``rulebook_id``, ``version``, ``source`` (document, section, heading, page, version, sha256),
    ``text``, ``type``, ``applies_to``, ``effective_date``, ``status``, ``data_classes``.

``get_obligation(connection, *, project_id, obligation_id) -> dict``

``diff_versions(connection, *, project_id, rulebook_id, from_version, to_version) -> dict``
    ``{"added": [...], "removed": [...], "changed": [{key, fields, before, after}], "summary"}``.

``ensure_pack(connection, *, project_id)`` grants the ontology pack the kinds need;
``list_rulebooks`` lists ingested versions. Synthetic fixtures: ``regulatory.synthetic``.
"""
from __future__ import annotations

from .model import (KIND_OBLIGATION, KIND_RULEBOOK_VERSION, OBLIGATION_STATUSES, OBLIGATION_TYPES, PACK_ID,
                    Obligation, ObligationRefused, ParsedRulebook)
from .parse import parse_rulebook
from .register import (diff_obligation_sets, diff_versions, ensure_pack, get_obligation, ingest_rulebook,
                       latest_version, list_obligations, list_rulebooks)

__all__ = [
    "KIND_OBLIGATION", "KIND_RULEBOOK_VERSION", "OBLIGATION_STATUSES", "OBLIGATION_TYPES", "PACK_ID",
    "Obligation", "ObligationRefused", "ParsedRulebook", "parse_rulebook", "diff_obligation_sets",
    "diff_versions", "ensure_pack", "get_obligation", "ingest_rulebook", "latest_version",
    "list_obligations", "list_rulebooks",
]
