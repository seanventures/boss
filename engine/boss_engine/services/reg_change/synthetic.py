"""Synthetic register data for the Regulatory change → controls pack (Phase 3).

A fictional regulator's rulebook ("SPR", the Synthetic Prudential Rulebook) at two versions, a
small control library and its mapping. Nothing here names a real regulator, bank, person or
system. The data classes are tagged the way every pack's generator tags them (``data_class``):
the rulebook is public regulation text; the control library is confidential.

Version 2026.2 against 2026.1 exercises every outcome:

    SPR-1.1  unchanged                                   (counted, not listed)
    SPR-2.3  changed: retention 5 → 7 years               impacted  (CTL-RET-01; a number moved)
    SPR-3.4  changed: wording only, same requirement      satisfied (CTL-ACC-02)
    SPR-4.2  changed: payment approval threshold lowered  impacted  (CTL-PAY-01, payments: tier 3)
    SPR-5.1  new: customer complaint log within 2 days    missing   (no control mapped yet)
    SPR-6.0  removed; CTL-LEG-09 served only it           retired
"""
from __future__ import annotations

import copy
from typing import Any, Optional

DATA_CLASSES = {"versions": "public", "controls": "confidential", "mappings": "confidential"}

_V1 = [
    {"id": "SPR-1.1", "title": "Board oversight of risk appetite", "citation": "SPR Part 1.1",
     "severity": "medium",
     "text": "The board shall approve the firm's risk appetite statement at least annually."},
    {"id": "SPR-2.3", "title": "Retention of transaction records", "citation": "SPR Part 2.3",
     "severity": "medium",
     "text": "A firm shall retain records of every customer transaction for at least 5 years "
             "after the transaction date."},
    {"id": "SPR-3.4", "title": "Access reviews", "citation": "SPR Part 3.4", "severity": "low",
     "text": "Access rights to customer data shall be reviewed every quarter by the data owner."},
    {"id": "SPR-4.2", "title": "Approval of outgoing payments", "citation": "SPR Part 4.2",
     "severity": "high", "attrs": {"touches": ["payments", "approvals"]},
     "text": "Outgoing payments above 10000 shall be approved by a second person before they "
             "are released."},
    {"id": "SPR-6.0", "title": "Paper ledger reconciliation", "citation": "SPR Part 6.0",
     "severity": "low",
     "text": "Paper ledgers shall be reconciled with the core system every month."},
]

_V2_CHANGES = {
    "SPR-2.3": {"text": "A firm shall retain records of every customer transaction for at least "
                        "7 years after the transaction date."},
    "SPR-3.4": {"text": "Access rights to customer data shall be reviewed by the data owner "
                        "every quarter."},
    "SPR-4.2": {"text": "Outgoing payments above 5000 shall be approved by a second person "
                        "before they are released."},
}
_V2_NEW = [
    {"id": "SPR-5.1", "title": "Complaint logging", "citation": "SPR Part 5.1",
     "severity": "medium", "attrs": {"repo": "example-bank/complaints-service"},
     "text": "Every customer complaint shall be logged with its category and date within 2 "
             "business days of receipt."},
]

CONTROLS = [
    {"id": "CTL-GOV-01", "title": "Annual risk appetite approval", "owner": "risk-office",
     "category": "governance",
     "description": "The board approves the risk appetite statement at least annually; the "
                    "minutes record the approval.",
     "implementations": [{"repo": "example-bank/governance-portal", "path": "docs/risk.md",
                          "kind": "process"}]},
    {"id": "CTL-RET-01", "title": "Transaction record retention", "owner": "records-team",
     "category": "records",
     "description": "Transaction records are kept for 5 years after the transaction date, then "
                    "purged by the nightly retention job.",
     "implementations": [{"repo": "example-bank/ledger-service", "path": "src/retention.js",
                          "symbol": "retentionCutoff"}]},
    {"id": "CTL-ACC-02", "title": "Quarterly access review", "owner": "data-owners",
     "category": "access_review",
     "description": "Access rights to customer data are reviewed every quarter by the data "
                    "owner, and revocations are applied within a week.",
     "implementations": [{"repo": "example-bank/access-reviews", "path": "src/review.js"}]},
    {"id": "CTL-PAY-01", "title": "Four-eyes approval of outgoing payments", "owner": "payments",
     "category": "payments", "sensitive": True,
     "description": "Outgoing payments above 10000 need a second approver before release.",
     "implementations": [{"repo": "example-bank/payments-api", "path": "src/approvals.js",
                          "symbol": "needsSecondApprover"}]},
    {"id": "CTL-LEG-09", "title": "Monthly paper ledger reconciliation", "owner": "finance-ops",
     "category": "reconciliation",
     "description": "Paper ledgers are reconciled with the core system every month.",
     "implementations": []},
]

MAPPINGS = [
    {"obligation_id": "SPR-1.1", "control_id": "CTL-GOV-01"},
    {"obligation_id": "SPR-2.3", "control_id": "CTL-RET-01"},
    {"obligation_id": "SPR-3.4", "control_id": "CTL-ACC-02"},
    {"obligation_id": "SPR-4.2", "control_id": "CTL-PAY-01"},
    {"obligation_id": "SPR-6.0", "control_id": "CTL-LEG-09"},
]


def register(*, repo_for: Optional[dict[str, str]] = None) -> dict[str, Any]:
    """The synthetic register document (model.SnapshotRegister's shape). ``repo_for`` re-points
    controls' implementations ({control id: "owner/name"}), so a test can aim one control at a
    repository it really builds in."""
    v2 = []
    for ob in _V1:
        if ob["id"] == "SPR-6.0":
            continue
        v2.append({**copy.deepcopy(ob), **_V2_CHANGES.get(ob["id"], {})})
    v2 += copy.deepcopy(_V2_NEW)
    controls = copy.deepcopy(CONTROLS)
    for c in controls:
        if repo_for and c["id"] in repo_for:
            for imp in c["implementations"]:
                imp["repo"] = repo_for[c["id"]]
    return {"regime": "SPR", "data_classes": dict(DATA_CLASSES),
            "versions": [{"version": "2026.1", "obligations": copy.deepcopy(_V1)},
                         {"version": "2026.2", "obligations": v2}],
            "controls": controls, "mappings": copy.deepcopy(MAPPINGS)}
