"""Shared helpers: put the pack's API package on the path, and build a seeded service."""
from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

PACK_API = Path(__file__).resolve().parents[3] / "packs" / "regulatory-change" / "app" / "api"
if str(PACK_API) not in sys.path:
    sys.path.insert(0, str(PACK_API))

from reg_attest import samples  # noqa: E402
from reg_attest.attestation import Actor, AttestationService  # noqa: E402
from reg_attest.config import load  # noqa: E402

#: 2027-01-05: quarterly controls attest for 2026-Q4, due 2027-01-15 (15 days after the quarter).
NOW = datetime(2027, 1, 5, 9, 0, tzinfo=timezone.utc)
ADMIN = Actor("admin-1", frozenset({"compliance_admin"}))
LEAD = Actor("lead-1", frozenset({"compliance_lead"}))
REVIEWER = Actor("reviewer-1", frozenset({"compliance_reviewer"}))
OWNER1 = Actor("owner-1", frozenset({"control_owner"}))
OWNER2 = Actor("owner-2", frozenset({"control_owner", "compliance_reviewer"}))
OWNER3 = Actor("owner-3", frozenset({"control_owner"}))


def at(y: int, m: int, d: int) -> datetime:
    return datetime(y, m, d, 9, 0, tzinfo=timezone.utc)


def seeded(overlay=None, *, owners=True) -> AttestationService:
    reg = samples.register()
    svc = AttestationService(register=reg, directory=samples.directory(), cfg=load(overlay))
    if owners:
        for control_id, owner in samples.OWNERS.items():
            svc.assign_owner(control_id, owner, by=ADMIN, now=NOW)
    return svc


def item_for(svc: AttestationService, control_id: str):
    return next(a for a in svc.all() if a.control_id == control_id)
