"""case-investigator: the Case Management pack's investigation tools (SPEC §6).

  * ``screening``  name screening of a case's parties against the sanctions/PEP mock, scored
                   hits, and each hit's audited disposition by a person;
  * ``graph``      the linked-entities graph (parties, accounts, counterparties) with depth
                   limits, for the UI;
  * ``narrative``  the AI investigator assistant: a narrative draft in which every claim cites
                   its source record, checked server-side; a person edits and accepts it;
  * ``api``        the HTTP routes the pack app mounts.

The case models, the audit chain and the decision flow are the case-core stream's; this package
reads them through the seams in ``facts`` and ``common`` and never moves a case's state.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Mapping, Optional

from .common import Actor, AuditSink, MemoryAudit, Refused
from .facts import CaseFacts
from .graph import LinkedEntities
from .model_port import EngineContractModel, ModelPort, ModelUnavailable
from .narrative import NarrativeAssistant
from .screening import MockScreeningProvider, ScreeningProvider, ScreeningService
from .store import InvestigatorStore


@dataclass
class Investigator:
    screening: ScreeningService
    graph: LinkedEntities
    narrative: NarrativeAssistant
    audit: AuditSink
    store: InvestigatorStore


def build_investigator(facts: CaseFacts, store: InvestigatorStore, audit: AuditSink, *,
                       model: Optional[ModelPort] = None,
                       provider: Optional[ScreeningProvider] = None,
                       screening_config: Optional[Mapping[str, Any]] = None,
                       ai_enabled: bool = True,
                       notify: Optional[Callable[[str, Mapping[str, Any]], None]] = None
                       ) -> Investigator:
    """Wire the three tools over one facts source, store and audit sink. ``screening_config``
    is the overlay's ``screening.*`` keys (``min_score``, ``lists``, ``linked_party_depth``)."""
    screening = ScreeningService(facts, store, audit, provider, config=screening_config,
                                 notify=notify)
    return Investigator(
        screening=screening, graph=LinkedEntities(facts, audit),
        narrative=NarrativeAssistant(facts, store, audit, screening, model,
                                     enabled=ai_enabled),
        audit=audit, store=store)


__all__ = ["Actor", "AuditSink", "EngineContractModel", "Investigator", "InvestigatorStore",
           "LinkedEntities", "MemoryAudit", "MockScreeningProvider", "ModelPort",
           "ModelUnavailable", "NarrativeAssistant", "Refused", "ScreeningService",
           "build_investigator"]
