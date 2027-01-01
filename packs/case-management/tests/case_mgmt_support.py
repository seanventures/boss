"""Shared test fixtures: a core on a test clock, the seeded staff, helpers."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from case_mgmt import CaseCore, PackConfig
from case_mgmt.ingest import Ingester
from case_mgmt.model import Customer
from case_mgmt.store import MemoryStore

T0 = datetime(2026, 12, 30, 6, 0, tzinfo=timezone.utc)

STAFF = {
    "analyst-1": ("Analyst 1", ("analyst",)),
    "analyst-2": ("Analyst 2", ("analyst",)),
    "investigator-1": ("Investigator 1", ("investigator", "checker")),
    "investigator-2": ("Investigator 2", ("investigator",)),
    "checker-1": ("Checker 1", ("checker",)),
    "checker-2": ("Checker 2", ("checker",)),
    "mlro-1": ("MLRO 1", ("mlro",)),
    "qa-1": ("QA 1", ("qa",)),
    "auditor-1": ("Auditor 1", ("auditor",)),
    "admin-1": ("Admin 1", ("admin",)),
}
AGENT_ID = "agent:investigator-assistant"


class Clock:
    def __init__(self, at: datetime = T0):
        self.at = at

    def __call__(self) -> datetime:
        return self.at

    def advance(self, **kw) -> None:
        self.at = self.at + timedelta(**kw)


def make_core(overlay=None, clock=None) -> CaseCore:
    core = CaseCore(MemoryStore(), config=PackConfig.from_overlay(overlay),
                    clock=clock or Clock())
    for uid, (name, roles) in STAFF.items():
        core.upsert_user(uid, display_name=name, roles=roles)
    core.upsert_user(AGENT_ID, display_name="Investigator assistant", kind="agent")
    core.upsert_user("svc-ingest", display_name="Monitoring feed", kind="service")
    return core


def add_customer(core: CaseCore, cid: str, *, kyc="medium", pep="none", segment="retail",
                 name=None) -> Customer:
    c = Customer(customer_id=cid, display_name=name or f"Customer {cid}", kyc_risk_rating=kyc,
                 pep_status=pep, segment=segment, national_id="XX-000-1234")
    existing = core.customer(cid)
    if existing is not None:
        c.version, c.created_at = existing.version, existing.created_at
    return core._save(c, core.actor("system"))


def alert_row(ref: str, *, type_="aml_tm", subject="CUST-A", txns=None,
              amount="5000", raw=50, typologies="TYP-FANOUT", **extra):
    txns = txns if txns is not None else (f"{ref}-T1", f"{ref}-T2")
    row = {"source_system": "tm-sample", "source_ref": ref, "type": type_,
           "typology_ids": typologies, "subject_customer_id": subject,
           "flagged_txn_ids": ";".join(txns), "amount_total": amount, "raw_score": raw}
    row.update(extra)
    return row


def ingest_one(core: CaseCore, **kw):
    rep = Ingester(core).ingest_rows("sample-sftp", [alert_row(kw.pop("ref", "R-1"), **kw)])
    assert rep.created == 1, rep.errors
    return core.alert(rep.alert_ids[0])


def decimal(v) -> Decimal:
    return Decimal(str(v))
