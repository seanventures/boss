"""Shared setup for the case-investigator tests: the pack's API package on the path, a
synthetic case, an investigator wired to an in-memory SQLite store, and the scripted engine with
its ledger writes stubbed out (no database, no model, no spend)."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
API = ROOT / "packs" / "case-management" / "app" / "api"
for p in (str(ROOT / "engine"), str(API)):
    if p not in sys.path:
        sys.path.insert(0, p)

from case_investigator import (Actor, EngineContractModel, InvestigatorStore,  # noqa: E402
                               MemoryAudit, build_investigator)
from case_investigator.facts import SyntheticCaseFacts  # noqa: E402
from case_investigator.store import memory_engine  # noqa: E402

INVESTIGATOR = Actor("investigator-1", "user", frozenset({"investigator"}))
ANALYST = Actor("analyst-1", "user", frozenset({"analyst"}))
CHECKER = Actor("checker-2", "user", frozenset({"checker"}))
MLRO = Actor("mlro-1", "user", frozenset({"mlro"}))
ADMIN = Actor("admin-1", "user", frozenset({"admin"}))
AGENT = Actor("sar_narrator", "agent", frozenset({"investigator"}))


def quiet_ledger(monkeypatch) -> None:
    """The scripted engine records its calls in BOSS's ledger; these tests have no BOSS DB."""
    from boss_engine.services import llm_telemetry

    monkeypatch.setattr(llm_telemetry, "record_llm_call", lambda *a, **k: None)
    monkeypatch.setattr(llm_telemetry, "record_agent_turns", lambda *a, **k: None)


def scripted_model(faults=()):
    from boss_engine.services.scripted_engine import ScriptedEngine

    return EngineContractModel(ScriptedEngine(faults=set(faults), caps=set()))


def pep_case(facts: SyntheticCaseFacts):
    """A case on the synthetic bank's PEP customer, its first two transactions flagged."""
    pep = next(c for c in facts.customers.values() if c.pep_status != "none")
    txns = facts.subject_transactions(pep.customer_id)
    return facts.open_case(pep.customer_id, flagged=[t.txn_id for t in txns[:2]])


def world(*, model=None, provider=None, config=None, notify=None, seed: int = 42):
    facts = SyntheticCaseFacts(seed)
    case = pep_case(facts)
    audit = MemoryAudit()
    inv = build_investigator(facts, InvestigatorStore(memory_engine()), audit, model=model,
                             provider=provider, screening_config=config, notify=notify)
    return facts, case, inv, audit


class FixedProvider:
    """A screening provider answering a fixed table: name -> [(entry_id, list, matched, score)]."""

    key = "fixed"
    lists = ("sanctions", "pep")

    def __init__(self, table):
        self.table = table

    def screen(self, name, *, floor):
        return [{"entry_id": e, "list": lst, "matched_name": m, "kind": "person",
                 "country": "ZZ", "score": s, "synthetic": True}
                for e, lst, m, s in self.table.get(name, []) if s >= floor]
