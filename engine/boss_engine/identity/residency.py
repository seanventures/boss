"""The org data-residency setting (enterprise basics, P1): one region TAG per org, stored in
`identity_org_residency`, surfaced by the API and recorded on every audit export and evidence
bundle (identity/audit_export.py puts it in the manifest).

WHAT IT IS TODAY — A LABEL, NOT A FENCE. Setting `region = 'eu'` records where this install's
data is SUPPOSED to live, stamps that claim into exports and evidence bundles (so a bundle made
from the wrong install is visibly wrong), and shows it to operators. It does NOT move data, pick
storage locations, route model traffic, or refuse a request from another region: BOSS is
self-hosted, so WHERE the data lives is decided by where the operator runs Postgres and the API.
docs/enterprise/AUDIT-EXPORT.md states this contract; enforcement (regional pinning of outbound
services) is future work and must not be implied by this tag.

Every change is audited as `policy.changed` with `details.setting = "data_residency"` (an
org-wide setting; the event and the change commit together, A76).
"""
from __future__ import annotations

import re
from typing import Any, Optional

from sqlalchemy import text

from .audit import Outcome
from .authn_support import emit
from .principal import AuthContext

#: A region tag: short, lowercase, starts with a letter ('us', 'eu', 'uk', 'apac', 'us-gov', ...).
REGION_TAG = re.compile(r"^[a-z][a-z0-9-]{1,31}$")
#: Shown by the console as suggestions; any tag matching REGION_TAG is accepted.
SUGGESTED_REGIONS = ("us", "eu", "uk", "apac", "au", "ca", "ch", "in", "jp", "us-gov")
#: One sentence every surface shows next to the tag, so nobody reads it as enforcement.
DISCLOSURE = ("A declared residency tag: recorded on exports and evidence bundles; "
              "it does not move or fence data by itself.")


class ResidencyError(ValueError):
    """A residency write that does not validate. `code` is safe to show."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def get_residency(db: Any, org_id: str) -> dict[str, Any]:
    """The org's residency setting: {region, note, set_by, set_at} with region None when unset,
    plus the suggestions and the disclosure sentence (every surface repeats it)."""
    row = db.execute(text("SELECT region, note, set_by, set_at FROM identity_org_residency "
                          "WHERE org_id = :o"), {"o": org_id}).mappings().first()
    return {
        "org_id": org_id,
        "region": row["region"] if row else None,
        "note": row["note"] if row else None,
        "set_by": row["set_by"] if row else None,
        "set_at": row["set_at"].isoformat() if row and row["set_at"] else None,
        "suggested_regions": list(SUGGESTED_REGIONS),
        "disclosure": DISCLOSURE,
    }


def set_residency(db: Any, ctx: AuthContext, *, region: Optional[str],
                  note: Optional[str] = None) -> dict[str, Any]:
    """Set (or, with region=None, clear) the org's residency tag, audited. The route checks
    org:update (step-up); this only validates and writes."""
    org_id = ctx.principal.org_id
    if region is not None:
        region = region.strip().lower()
        if not REGION_TAG.match(region):
            raise ResidencyError("invalid_region",
                                 "a region is a short lowercase tag such as 'us' or 'eu'")
    if note is not None:
        note = note.strip() or None
        if note and len(note) > 500:
            raise ResidencyError("invalid_note", "the note is at most 500 characters")
    before = db.execute(text("SELECT region FROM identity_org_residency WHERE org_id = :o"),
                        {"o": org_id}).scalar()
    if region is None:
        db.execute(text("DELETE FROM identity_org_residency WHERE org_id = :o"), {"o": org_id})
    else:
        db.execute(text(
            "INSERT INTO identity_org_residency (org_id, region, note, set_by) "
            "VALUES (:o, :r, :n, :by) ON CONFLICT (org_id) DO UPDATE SET region = EXCLUDED.region, "
            "note = EXCLUDED.note, set_by = EXCLUDED.set_by, set_at = now()"),
            {"o": org_id, "r": region, "n": note, "by": ctx.principal.id})
    if (before or None) != region:
        emit(db, org_id=org_id, event_type="policy.changed", outcome=Outcome.SUCCESS, ctx=ctx,
             target_type="org", target_id=org_id,
             details={"setting": "data_residency", "from": before, "to": region})
    return get_residency(db, org_id)
