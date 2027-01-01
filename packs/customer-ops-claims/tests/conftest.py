"""Shared fixtures for the claims pack's tests. The app imports the framework's public pack
interfaces (boss_engine.packs, boss_engine.connectors.packs), so the engine is on the path."""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

PACK = Path(__file__).resolve().parents[1]
ROOT = PACK.parents[1]
for p in (ROOT / "engine", PACK / "app"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from claims_app.config import build_config  # noqa: E402
from claims_app.fraud import ScriptedAssessor  # noqa: E402
from claims_app.service import ClaimsService  # noqa: E402
from claims_app.store import MemoryStore  # noqa: E402
from claims_app.synthetic import sandbox_date, staff  # noqa: E402
from boss_engine.connectors.packs import SyntheticDataset  # noqa: E402

SEED = 42


class Clock:
    """A settable clock: tests move time explicitly (no wall clock)."""

    def __init__(self, start: datetime):
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta) -> None:
        self.now = self.now + timedelta(**delta)


@pytest.fixture
def clock():
    return Clock(sandbox_date(SyntheticDataset(SEED)))


def make_service(clock, overlay=None, *, assessor=None, store=None):
    service = ClaimsService(store or MemoryStore(), build_config(overlay), assessor=assessor,
                            clock=clock)
    with service.store.transaction():
        for person in staff(SEED):
            service.store.put("staff", person)
    return service


@pytest.fixture
def service(clock):
    return make_service(clock, {"rules": {"auto_assign": False,
                                          "ai_assessment_enabled": True}},
                        assessor=ScriptedAssessor())


def person(service, staff_id):
    s = service.store.get("staff", staff_id)
    return {"id": s["id"], "name": s["name"], "role": s["role"], "kind": s["kind"]}


@pytest.fixture
def people(service):
    ids = ["stf_intake_agent_1", "stf_adjuster_1", "stf_adjuster_2", "stf_senior_adjuster_1",
           "stf_claims_manager_1", "stf_claims_director_1", "stf_siu_investigator_1",
           "stf_auditor_1", "svc_ai_assessor"]
    short = ["intake", "adjuster", "adjuster2", "senior", "manager", "director", "siu",
             "auditor", "ai"]
    return {k: person(service, i) for k, i in zip(short, ids)}


def live_policy(service, clock, product=None):
    """An active policy in force on the clock's date, from the policy-admin mock."""
    from claims_app.triage import parse_ts
    for p in service.policy_admin.policies():
        if p["status"] == "active" and parse_ts(p["start_at"]) + timedelta(days=45) <= clock() \
                <= parse_ts(p["end_at"]) and (product is None or p["product"] == product):
            return p
    raise AssertionError("the seeded book has no live policy on the sandbox date")


def fnol_payload(policy, clock, **over):
    from claims_app.coverage import COVERED_CAUSES
    loss = {"date": (clock() - timedelta(days=2)).date().isoformat(),
            "cause": COVERED_CAUSES[policy["product"]][0],
            "description": "A synthetic loss reported in a test.",
            "amount_claimed_minor": 120_037, "injury": False}
    loss.update(over.pop("loss", {}))
    payload = {"policy_id": policy["id"], "channel": "agent", "loss": loss,
               "reporter": {"name": policy["holder_name"], "email": "reporter@example.com"},
               "payee": {"name": policy["holder_name"], "account": "ZZ00EXAMPLE00001111"}}
    payload.update(over)
    return payload


__all__ = ["Clock", "fnol_payload", "live_policy", "make_service", "person", "SEED",
           "timezone", "datetime"]
