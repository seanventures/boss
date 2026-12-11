"""The "Operations" project: one repo-less project per org that holds Vigil's tasks
(BOSSAPP-1675; BOSS inventory: workflow_definitions.project_id is NOT NULL).

It is a project of type `operations` (bootstrap.INTERNAL_PROJECT_TYPES): seeded exactly like any
other project (members, agents, workflows, budget policy — bootstrap.create_project) so workflows,
schedules and RBAC by project work unchanged, but no repository, app onboarding or captain
take-over runs for it. `ensure` is idempotent and safe to call from several processes at once (an
advisory lock per org). BOSS has no team entity yet, so it is one per org; an archived one is not
reused (an archived project takes no work) and a new live one is made.
"""
from __future__ import annotations

from typing import Any, Optional

from sqlalchemy import text

NAME = "Operations"
TYPE = "operations"


def find(connection: Any, org_id: str) -> Optional[dict[str, Any]]:
    r = connection.execute(text(
        "SELECT p.id, p.name, p.slug, p.workspace_id FROM projects p "
        "JOIN workspaces w ON w.id = p.workspace_id "
        "WHERE w.org_id = :o AND p.project_type = :t AND p.archived_at IS NULL "
        "ORDER BY p.created_at, p.id LIMIT 1"), {"o": org_id, "t": TYPE}).mappings().first()
    if r is None:
        return None
    return {"project_id": r["id"], "name": r["name"], "slug": r["slug"],
            "workspace_id": r["workspace_id"], "org_id": org_id, "project_type": TYPE,
            "created": False}


def _free_slug(connection: Any, org_id: str) -> str:
    from ..services.object_store import key_part

    candidates = ["operations", f"operations-{key_part(org_id).lower().replace('_', '-')}"[:60]]
    candidates += [f"{candidates[1]}-{n}" for n in range(2, 20)]
    for slug in candidates:
        taken = connection.execute(text("SELECT 1 FROM projects WHERE id = :s OR slug = :s"),
                                   {"s": slug}).first()
        if taken is None:
            return slug
    raise ValueError("no free slug for the Operations project")


def ensure(connection: Any, settings: Any, org_id: str, *, actor: str = "boss") -> dict[str, Any]:
    """The org's live Operations project, made when it has none."""
    from ..bootstrap import create_project
    from ..services.core import emit_event
    from ..services.entitlements import EntitlementBrokerService
    from ..services.members import MemberDirectoryService
    from ..services.specpack import SpecPackService

    connection.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"),
                       {"k": f"vigil.operations:{org_id}"})
    found = find(connection, org_id)
    if found is not None:
        return found
    if connection.execute(text("SELECT 1 FROM orgs WHERE id = :o"), {"o": org_id}).first() is None:
        raise ValueError("That organization does not exist.")
    made = create_project(
        connection, settings, org_id=org_id, name=NAME, slug=_free_slug(connection, org_id),
        description="Operation Vigil's scheduled health and anomaly reviews (no repository).",
        actor=actor, entitlements=EntitlementBrokerService(settings),
        members=MemberDirectoryService(settings), specpack=SpecPackService(settings),
        project_type=TYPE, internal_type=True)
    emit_event(connection, made["project_id"], "project.created", actor, "project",
               made["project_id"], {"name": made["name"], "slug": made["slug"], "org_id": org_id,
                                    "project_type": TYPE, "reason": "vigil.operations"})
    return {**{k: made[k] for k in ("project_id", "name", "slug", "workspace_id", "org_id",
                                    "project_type")}, "created": True}
