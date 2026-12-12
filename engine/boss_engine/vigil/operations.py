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

import uuid
from typing import Any, Optional

from sqlalchemy import text

NAME = "Operations"
TYPE = "operations"
DEMO_KEY = "vigil_demo_fleet"      # = catalogue.DEMO_KEY (kept here so the API needs no numpy)
MAX_WEEKS = 8                      # = demo.load.MAX_WEEKS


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


# ── getting started (the console's empty state; POST /v1/vigil/demo-fleet) ──────────────────────

def demo_state(connection: Any, project_id: str) -> dict[str, Any]:
    """Whether the demo fleet is in the project's metric floor, and its latest load run."""
    loaded = connection.execute(text(
        "SELECT count(*), max(s.last_at) FROM metric_series s JOIN monitored_services m "
        "ON m.id = s.service_id WHERE s.project_id = :p AND s.labels->>'vigil_demo' = '1' "
        "AND m.onboarding->>'vigil_demo' = 'true'"), {"p": project_id}).first()
    run = connection.execute(text(
        "SELECT r.id, r.status, r.created_at, r.updated_at FROM workflow_runs r "
        "JOIN workflow_definitions d ON d.id = r.workflow_definition_id "
        "WHERE r.project_id = :p AND d.workflow_key = :k ORDER BY r.created_at DESC LIMIT 1"),
        {"p": project_id, "k": DEMO_KEY}).mappings().first()
    return {"loaded": bool(loaded and loaded[0]), "series": int(loaded[0] or 0) if loaded else 0,
            "end": loaded[1].isoformat() if loaded and loaded[1] else None,
            "load_run": None if run is None else {
                "workflow_run_id": run["id"], "status": run["status"],
                "started_at": run["created_at"].isoformat() if run["created_at"] else None,
                "updated_at": run["updated_at"].isoformat() if run["updated_at"] else None}}


def getting_started(connection: Any, org_id: str) -> dict[str, Any]:
    """What the console's empty state needs: the Operations project (or none yet), whether the
    demo fleet is loaded, and the counts that say what is set up."""
    project = find(connection, org_id)
    counts = {k: int(connection.execute(text(f"SELECT count(*) FROM {t} WHERE org_id = :o"),
                                        {"o": org_id}).scalar() or 0)
              for k, t in (("regions", "vigil_regions"), ("sources", "vigil_sources"),
                           ("signal_sets", "vigil_signal_sets"), ("tasks", "vigil_tasks"))}
    return {"project": project, "demo": demo_state(connection, project["project_id"])
            if project else {"loaded": False, "series": 0, "end": None, "load_run": None},
            "counts": counts}


ACTIVE = ("queued", "validating", "running", "waiting", "paused", "blocked")


def load_demo_fleet(connection: Any, settings: Any, org_id: str, *, actor: str,
                    weeks: int = 5) -> dict[str, Any]:
    """Ensure the Operations project and start its demo-fleet load (the ``vigil_demo_fleet``
    workflow, on the worker under a lease). A load already under way is returned, not doubled."""
    from ..services import workflows
    from . import tasks

    if isinstance(weeks, bool) or not isinstance(weeks, int) or not 1 <= weeks <= MAX_WEEKS:
        raise ValueError(f"weeks is a whole number from 1 to {MAX_WEEKS}")
    project = ensure(connection, settings, org_id, actor=actor)
    state = demo_state(connection, project["project_id"])
    run = state["load_run"]
    if run is not None and run["status"] in ACTIVE:
        return {"project": project, "workflow_run_id": run["workflow_run_id"],
                "status": run["status"], "duplicate": True}
    active = tasks.ensure_workflow(connection, project["project_id"], DEMO_KEY)
    started = workflows.start_run(connection, project_id=project["project_id"], actor=actor,
                                  input_data={"weeks": int(weeks)},
                                  dedupe_key=f"vigil:demo:{project['project_id']}:"
                                             f"{uuid.uuid4().hex}",
                                  workflow_version_id=active)
    return {"project": project, "workflow_run_id": started["id"],
            "status": started.get("status") or "queued", "duplicate": False}
