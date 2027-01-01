"""Shared synthetic fixtures for the case-decisions tests (app/api/case_decisions).

Synthetic only (SPEC.md): the sample bank is "Northbank (sample)", customers are "Customer A",
staff are named by role. IPs are 192.0.2.x.
"""
from __future__ import annotations

import hashlib
import sys
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

PACK_API = Path(__file__).resolve().parents[1] / "app" / "api"
if str(PACK_API) not in sys.path:
    sys.path.insert(0, str(PACK_API))

from case_decisions.audit import ChainedLog  # noqa: E402
from case_decisions.limits import LimitsPolicy  # noqa: E402
from case_decisions.model import (  # noqa: E402
    Actor, ActorKind, Attachment, Band, CaseFacts, Narrative, Note, ScreeningHit, StateChange,
    Transaction)

T0 = datetime(2026, 12, 30, 6, 0, tzinfo=timezone.utc)
TENANT = "tenant-northbank-sample"
ORG = {"name": "Northbank (sample)"}


def at(hours: float = 0) -> datetime:
    return T0 + timedelta(hours=hours)


def user(uid: str, *roles: str, groups: tuple[str, ...] = ()) -> Actor:
    return Actor(id=uid, roles=frozenset(roles), groups=frozenset(groups))


ANALYST_1 = user("analyst-1", "analyst")
INVESTIGATOR_1 = user("investigator-1", "investigator", "checker")   # also holds checker (AT-10)
CHECKER_1 = user("checker-1", "checker")
CHECKER_2 = user("checker-2", "checker")
MLRO_1 = user("mlro-1", "mlro")
MLRO_2 = user("mlro-2", "mlro")
ADMIN_1 = user("admin-1", "admin", "checker")   # an admin who also (wrongly) holds checker
AUDITOR_1 = user("auditor-1", "auditor")
ANALYST_2 = user("analyst-2", "analyst")
AGENT = Actor(id="agent:sar-narrator", kind=ActorKind.AGENT, roles=frozenset({"investigator",
                                                                            "checker", "mlro"}))
SYSTEM = Actor(id="system", kind=ActorKind.SYSTEM)

ATTACHMENT_BODY = b"synthetic statement for Customer A, account ending 4821\n"


def attachment() -> Attachment:
    return Attachment(attachment_id="ATT-0001", filename="statement-oct.txt", mime="text/plain",
                      sha256=hashlib.sha256(ATTACHMENT_BODY).hexdigest(),
                      size=len(ATTACHMENT_BODY), data_class="C", uploaded_by="investigator-1",
                      content=ATTACHMENT_BODY)


def case_facts(**overrides) -> CaseFacts:
    """CASE-2026-0042: Customer A, rapid fan-out, ready to propose."""
    txns = (
        Transaction("TXN-9001", "ACC-A-01", at(-240), Decimal("16000.00"), "USD", "out", "wire",
                    "CP-0001", "US", flagged=True),
        Transaction("TXN-9002", "ACC-A-01", at(-200), Decimal("16000.00"), "USD", "out", "wire",
                    "CP-0002", "US", flagged=True),
        Transaction("TXN-9003", "ACC-A-01", at(-150), Decimal("16000.00"), "USD", "out", "wire",
                    "CP-0007", "US", flagged=True),
        Transaction("TXN-9004", "ACC-A-01", at(-100), Decimal("120.00"), "USD", "in", "card"),
    )
    base = CaseFacts(
        case_id="CASE-2026-0042", tenant_id=TENANT, case_type="aml", state="investigating",
        risk_band=Band.HIGH, exposure_amount=Decimal("48000.00"), currency="USD",
        owner_id="investigator-1", subject_customer_ids=("CUST-A",),
        linked_alert_ids=("ALR-000123",), typology_ids=("TYP-FANOUT",), priority="P2",
        opened_at=at(-24), detected_at=at(-20),
        kyc_snapshot={"customer_id": "CUST-A", "kyc_risk_rating": "high", "pep_status": "none",
                      "segment": "SME", "last_kyc_review": "2026-03-01"},
        transactions=txns,
        graph_edges=({"id": "E-1", "source": "CUST-A", "target": "CP-0001", "kind": "sent"},
                     {"id": "E-2", "source": "CUST-A", "target": "CP-0002", "kind": "sent"},
                     {"id": "E-3", "source": "CUST-A", "target": "CP-0007", "kind": "sent"}),
        screening_hits=(ScreeningHit("HIT-1", "pep", 82, "false_match", "different birth year",
                                     "investigator-1", "CUST-A"),),
        narrative=Narrative(version=2, body="Customer A sent three wires of 16,000 USD [1][2][3].",
                            citations=({"n": 1, "source_type": "txn", "source_id": "TXN-9001",
                                        "excerpt": "16000.00"},),
                            produced_by="agent:sar-narrator", model_id="configured-model",
                            prompt_hash="ph-1", editors=frozenset({"investigator-1"})),
        notes=(Note("NOTE-1", "investigator-1", "Called the branch; no business reason.", at(-10)),
               Note("NOTE-2", "mlro-1", "Tipping-off sensitive: prior SAR context.", at(-9),
                    visibility="mlro_only")),
        attachments=(attachment(),),
        checklist={"evidence_attached": True, "screening_dispositioned": True,
                   "kyc_reviewed": True, "sar_fields_reviewed": True},
        timeline=(StateChange(at(-24), None, "open", "system", "create"),
                  StateChange(at(-23), "open", "investigating", "investigator-1", "start")),
        config_version="overlay-v3", config_hash="sha256:" + "ab" * 32,
    )
    return replace(base, **overrides)


def policy(limits=None) -> LimitsPolicy:
    return LimitsPolicy.from_overlay(limits)


def log() -> ChainedLog:
    return ChainedLog()
