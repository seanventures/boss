"""CREATING A PROJECT IS THE CONSENT (operator decision, 2027-01-01).

A person who makes a project through Add project ("Create and start") has just asked BOSS's team to
build it. Asking them straight after "Let your BOSS team act for you on this project?" only
stranded projects as "Not started yet". So when that start meets `409 consent_required`, the
person's own consent is recorded from the create itself:

  * a standing grant (the org's default days) for exactly what the consent body named — its
    agents, its permissions, THIS project, its repositories — made by `grants.create_grant`, so
    every rule a sheet's grant meets (a person in a human session, delegation:grant, the agents'
    ceilings, the person's own live access, GitHub access) still applies;
  * an audited `delegation.consent_by_creation` event, "consent given by creating the project",
    with the person as the actor, beside the grant's own `delegation.created`.

Only the person's OWN authority is ever granted this way. The consent step stays — inline on the
project page, never a dead end — where someone else's authority is at stake: on a multi-person
install, a member starting a project another person made, unless both are Owners or Admins (the
projects stuck as "Not started yet" before this change, made by an Owner, start with no prompt).
"""
from __future__ import annotations

from datetime import timedelta
from typing import Any, Mapping, Optional

#: The audit event (identity/audit.py) and the words the audit log and the grant carry.
EVENT = "delegation.consent_by_creation"
WORDS = "Consent given by creating the project"

#: The org roles whose Start on a project another Owner or Admin made needs no prompt.
_TRUSTED_ROLES = ("arl_owner", "arl_admin")


def is_consent_request(body: Any) -> bool:
    return isinstance(body, Mapping) and body.get("error") == "consent_required"


def _owner_or_admin(db: Any, org_id: str, principal_id: Optional[str]) -> bool:
    """An active Owner or Admin at org scope (directly bound; the binding not expired)."""
    from sqlalchemy import text

    if not principal_id:
        return False
    try:
        with db.begin_nested():
            return db.execute(text(
                "SELECT 1 FROM identity_role_bindings b "
                "JOIN identity_principals p ON p.id = b.subject_id AND p.org_id = b.org_id "
                "WHERE b.subject_type = 'principal' AND b.subject_id = :p AND b.org_id = :o "
                "AND b.role_id = ANY(:roles) AND b.scope_type = 'org' AND p.status = 'active' "
                "AND (b.expires_at IS NULL OR b.expires_at > now()) LIMIT 1"),
                {"p": principal_id, "o": org_id, "roles": list(_TRUSTED_ROLES)}).first() is not None
    except Exception:  # noqa: BLE001 — unknown: no shortcut, the inline consent asks
        return False


def _creator_principal(db: Any, creator: Optional[str]) -> Optional[str]:
    """The principal id the stored `created_by` names (a legacy member id resolves to its principal)."""
    from .principal_ids import names_of

    for name in sorted(names_of(db, creator)):
        if name.startswith("usr_"):
            return name
    return None


def project_creator(db: Any, project_id: str) -> Optional[str]:
    """Who made the project: the actor of its `project.created` event (projects.create), or None."""
    from sqlalchemy import text

    try:
        with db.begin_nested():
            return db.execute(text(
                "SELECT actor FROM events WHERE project_id = :p AND event_type = 'project.created' "
                "ORDER BY created_at LIMIT 1"), {"p": project_id}).scalar()
    except Exception:  # noqa: BLE001 — unknown maker: only the one-person and Owner rules apply
        return None


def consent_from_start(engine: Any, ctx: Any, body: Mapping[str, Any], *, project_id: str,
                       creator: Optional[str] = None, just_created: bool = False) -> bool:
    """THE ONE ENTRY for a start that met consent_required: when this start is the person's own
    consent, record it (grant + audit, in its own transaction) and say True so the caller sends
    the same start once more; False (nothing written) when they must still be asked inline."""
    from ..db import begin
    from .grants import GrantRefused

    if not is_consent_request(body):
        return False
    try:
        with begin(engine) as db:
            if creator is None and not just_created:
                creator = project_creator(db, project_id)
            if not may_consent_by_creating(db, ctx, creator=creator, just_created=just_created):
                return False
            grant_from_creation(db, ctx, body, project_id=project_id)
    except GrantRefused:
        return False
    return True


def may_consent_by_creating(db: Any, ctx: Any, *, creator: Optional[str], just_created: bool) -> bool:
    """Is this start the person's own consent? Yes for the person who just made the project, for
    its creator starting it again, on a one-person install, and for an Owner or Admin starting a
    project another Owner or Admin made. No (the inline consent asks) for anyone else."""
    from . import grants
    from .principal_ids import is_principal

    if ctx is None or not getattr(ctx, "is_human_session", False):
        return False                       # a key or an agent cannot consent mid-request
    if just_created or is_principal(db, ctx, creator):
        return True
    org_id = ctx.principal.org_id
    if not grants.multi_person_install(org_id, db=db):
        return True
    return _owner_or_admin(db, org_id, ctx.principal.id) and _owner_or_admin(
        db, org_id, _creator_principal(db, creator))


def grant_from_creation(db: Any, ctx: Any, body: Mapping[str, Any], *, project_id: str) -> str:
    """Record the person's consent from the project's creation: the grant a sheet's "For N days"
    would have made for this body, scoped to this project, and the audit event. The grant's id.
    Raises grants.GrantRefused exactly as the sheet's grant would (the start then asks inline)."""
    from . import grants, lineage
    from .delegation import GrantRequest

    pol = grants.policy_for(ctx.principal.org_id, db=db)
    resources: dict[str, Any] = {}
    github = body.get("github") or {}
    if isinstance(github, Mapping) and github.get("repos"):
        resources["github"] = {"repos": list(github["repos"]), **dict(github.get("permissions") or {})}
    local = body.get("local") or {}
    if isinstance(local, Mapping) and local.get("repos"):
        resources["local"] = {"repos": list(local["repos"])}
    request = GrantRequest(
        agent_ids=tuple(str(a.get("id")) for a in body.get("agents") or () if isinstance(a, Mapping) and a.get("id")),
        permissions=frozenset(str(p) for p in body.get("permissions") or ()),
        project_ids=(project_id,),
        resources=resources,
        expires_at=grants._now() + timedelta(days=int(pol.delegation_default_days or grants.GRANT_DEFAULT_DAYS)),  # noqa: SLF001
        purpose=f"{WORDS}: {str(body.get('task') or project_id)[:200]}")
    grant = grants.create_grant(ctx, request, db=db)
    lineage.grant_event(db, grant, EVENT, ctx=ctx, details={
        "project": project_id, "reason": WORDS, "agents": list(grant.agent_ids),
        "permissions": sorted(grant.permissions)})
    return grant.id
