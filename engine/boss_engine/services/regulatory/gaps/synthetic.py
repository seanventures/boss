"""Synthetic rule change: a fictional regulator's rulebook v1 -> v2. Fictional, no real rules.

Expected analysis: 1 UNCOVERED (FRB-7.2 added), 1 IMPACTED (FRB-3.1 changed),
1 STALE (FRB-5.4 removed). FRB-1.1 is unchanged and covered.
"""
from __future__ import annotations

from typing import Any

FROM_VERSION = "2026.1"
TO_VERSION = "2027.1"

_O = {
    "FRB-1.1": {"id": "FRB-1.1", "title": "Keep a register of all customer accounts", "modality": "must"},
    "FRB-3.1": {"id": "FRB-3.1", "title": "Report incidents within 72 hours", "modality": "must"},
    "FRB-5.4": {"id": "FRB-5.4", "title": "File a quarterly paper summary", "modality": "should"},
    "FRB-7.2": {"id": "FRB-7.2", "title": "Approve payment limit changes by two people", "modality": "must"},
}


def obligations_v2() -> list[dict[str, Any]]:
    return [dict(_O[k]) for k in ("FRB-1.1", "FRB-3.1", "FRB-7.2")]


def diff() -> dict[str, Any]:
    changed_before = dict(_O["FRB-3.1"], title="Report incidents within 5 days")
    return {
        "from_version": FROM_VERSION, "to_version": TO_VERSION,
        "added": [dict(_O["FRB-7.2"])],
        "changed": [{"before": changed_before, "after": dict(_O["FRB-3.1"])}],
        "removed": [dict(_O["FRB-5.4"])],
    }


def controls() -> list[dict[str, Any]]:
    return [
        {"id": "CTL-ACCT-REG", "title": "Customer account register", "owner": "owner-a",
         "code_links": ["services/accounts/register.py"]},
        {"id": "CTL-INCIDENT", "title": "Incident reporting workflow", "owner": "owner-b",
         "code_links": ["services/incidents/report.py"]},
        {"id": "CTL-PAPER", "title": "Quarterly paper summary", "owner": "owner-c", "code_links": []},
    ]


def mappings() -> list[dict[str, Any]]:
    return [
        {"obligation_id": "FRB-1.1", "control_id": "CTL-ACCT-REG", "status": "confirmed"},
        {"obligation_id": "FRB-3.1", "control_id": "CTL-INCIDENT", "status": "confirmed"},
        {"obligation_id": "FRB-5.4", "control_id": "CTL-PAPER", "status": "confirmed"},
        {"obligation_id": "FRB-7.2", "control_id": "CTL-ACCT-REG", "status": "proposed"},
    ]


def analysis_inputs() -> dict[str, Any]:
    return {"obligations": obligations_v2(), "diff": diff(), "mappings": mappings(),
            "controls": controls()}
