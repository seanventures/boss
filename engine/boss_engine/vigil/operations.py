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


def _prepare_read_agents(connection: Any, project_id: str, actor: str) -> None:
    # Connector grants are picked before the first dashboard import. Make the
    # two read roles selectable without granting a server or a person's account.
    from .agents import ROLES, ensure_role

    existing = set(connection.execute(text(
        "SELECT role_key FROM roles WHERE project_id = :p AND role_key IN "
        "('vigil_validator', 'vigil_root_cause')"), {"p": project_id}).scalars())
    for role in ("validator", "root_cause"):
        if ROLES[role]["key"] not in existing:
            ensure_role(connection, project_id, role, actor=actor)


def prepare_read_agents(connection: Any, org_id: str, *, actor: str = "boss") -> bool:
    """The connector set-up's step: the Operations project's two read roles exist (so a person
    can grant the connector to them). A write; never run from a read path. False when the org
    has no Operations project yet."""
    found = find(connection, org_id)
    if found is None:
        return False
    _prepare_read_agents(connection, found["project_id"], actor)
    return True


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
        # A READ: an existing project is returned as it is (no role writes on every ensure);
        # its read agents are prepared when it was made, or by the connector set-up
        # (prepare_read_agents, from an MCP source's creation or Set up Operations).
        return found
    if connection.execute(text("SELECT 1 FROM orgs WHERE id = :o"), {"o": org_id}).first() is None:
        raise ValueError("That organization does not exist.")
    made = create_project(
        connection, settings, org_id=org_id, name=NAME, slug=_free_slug(connection, org_id),
        description="Operation Vigil's scheduled health and anomaly reviews (no repository).",
        actor=actor, entitlements=EntitlementBrokerService(settings),
        members=MemberDirectoryService(settings), specpack=SpecPackService(settings),
        project_type=TYPE, internal_type=True)
    _prepare_read_agents(connection, made["project_id"], actor)
    emit_event(connection, made["project_id"], "project.created", actor, "project",
               made["project_id"], {"name": made["name"], "slug": made["slug"], "org_id": org_id,
                                    "project_type": TYPE, "reason": "vigil.operations"})
    return {**{k: made[k] for k in ("project_id", "name", "slug", "workspace_id", "org_id",
                                    "project_type")}, "created": True}


# ── getting started (the console's empty state; POST /v1/vigil/demo-fleet) ──────────────────────

def demo_state(connection: Any, project_id: str) -> dict[str, Any]:
    """Whether the demo fleet is in the project's metric floor, its latest load run, and a load
    under way (``reloading``, with ``progress`` from the load's own checkpoints). A load that was
    cut short and then finished by a later run reads as that later run, never as the stale
    failure: the run shown is the newest one that is still going or that completed, unless the
    newest of all failed after them."""
    loaded = connection.execute(text(
        "SELECT count(*), max(s.last_at) FROM metric_series s JOIN monitored_services m "
        "ON m.id = s.service_id WHERE s.project_id = :p AND s.labels->>'vigil_demo' = '1' "
        "AND m.onboarding->>'vigil_demo' = 'true'"), {"p": project_id}).first()
    runs = connection.execute(text(
        "SELECT r.id, r.status, r.created_at, r.updated_at FROM workflow_runs r "
        "JOIN workflow_definitions d ON d.id = r.workflow_definition_id "
        "WHERE r.project_id = :p AND d.workflow_key = :k ORDER BY r.created_at DESC LIMIT 20"),
        {"p": project_id, "k": DEMO_KEY}).mappings().all()
    active = [r for r in runs if r["status"] in ACTIVE]
    good = [r for r in runs if r["status"] == "completed"]
    run = active[0] if active else (runs[0] if runs else None)
    if run is not None and not active and run["status"] != "completed" and good \
            and good[0]["updated_at"] and run["created_at"] and \
            good[0]["updated_at"] >= run["created_at"]:
        run = good[0]           # a later (or overlapping) load finished what this one started
    marks = connection.execute(text(
        "SELECT onboarding->'vigil_demo_load' FROM monitored_services WHERE project_id = :p "
        "AND onboarding->>'vigil_demo' = 'true' AND onboarding ? 'vigil_demo_load'"),
        {"p": project_id}).scalars().all()
    written, of = 0, 0
    # Only the newest load counts (the highest `end`): a stale mark from an earlier, cut-short
    # load would read as progress the reload has not made.
    newest = max((int(m.get("end") or 0) for m in marks if isinstance(m, dict)), default=0)
    for m in marks:
        if isinstance(m, dict) and int(m.get("end") or 0) == newest:
            written += len(m.get("done") or [])
            parts = str(m.get("sig") or "").split(":")
            if len(parts) == 3:
                of = max(of, len([x for x in parts[1].split(",") if x])
                         * len([x for x in parts[2].split(",") if x]))
    is_loaded = bool(loaded and loaded[0])
    return {"loaded": is_loaded, "series": int(loaded[0] or 0) if loaded else 0,
            "end": loaded[1].isoformat() if loaded and loaded[1] else None,
            "reloading": bool(active) and is_loaded, "loading": bool(active),
            "progress": {"written": written, "of": of} if marks else None,
            "load_run": None if run is None else {
                "workflow_run_id": run["id"], "status": run["status"],
                "started_at": run["created_at"].isoformat() if run["created_at"] else None,
                "updated_at": run["updated_at"].isoformat() if run["updated_at"] else None}}


def _count(connection: Any, sql: str, org_id: str) -> int:
    return int(connection.execute(text(sql), {"o": org_id}).scalar() or 0)


def getting_started(connection: Any, org_id: str) -> dict[str, Any]:
    """Where an org is in setting Vigil up, for the console's first screen AND later: each step
    (sources, regions, signals, health skills, task, first run) with its status and count, and
    what to do next. Archived tasks do not count. Nothing in it is ever null: a missing project
    is ``{"exists": false}``, a missing demo ``{"loaded": false}``."""
    project = find(connection, org_id)
    project_out = ({**project, "exists": True} if project is not None else
                   {"exists": False, "project_id": "", "name": NAME, "project_type": TYPE,
                    "org_id": org_id, "created": False})
    demo = demo_state(connection, project["project_id"]) if project else \
        {"loaded": False, "series": 0, "end": "", "load_run": {}}
    demo = {"reloading": False, "loading": False, **demo, "end": demo.get("end") or "",
            "load_run": demo.get("load_run") or {},
            "progress": demo.get("progress") or {"written": 0, "of": 0}}
    counts = {
        "sources": _count(connection, "SELECT count(*) FROM vigil_sources WHERE org_id = :o "
                          "AND archived_at IS NULL",
                          org_id),
        "regions": _count(connection, "SELECT count(*) FROM vigil_regions WHERE org_id = :o "
                                      "AND status <> 'retired'", org_id),
        "groups": _count(connection, "SELECT count(*) FROM vigil_region_groups "
                                     "WHERE org_id = :o", org_id),
        "signal_sets": _count(connection, "SELECT count(*) FROM vigil_signal_sets "
                                          "WHERE org_id = :o", org_id),
        "tasks": _count(connection, "SELECT count(*) FROM vigil_tasks WHERE org_id = :o "
                                    "AND status <> 'archived'", org_id),
        "tasks_archived": _count(connection, "SELECT count(*) FROM vigil_tasks WHERE "
                                             "org_id = :o AND status = 'archived'", org_id),
        "reports": _count(connection, "SELECT count(*) FROM vigil_runs r JOIN vigil_tasks t "
                                      "ON t.id = r.task_id WHERE r.org_id = :o AND "
                                      "r.status = 'complete' AND r.deleted_at IS NULL AND "
                                      "t.status <> 'archived'", org_id),
    }
    skills = 0
    if project is not None:
        from . import skills as sk

        try:
            with connection.begin_nested():
                skills = sum(1 for x in sk.list_skills(connection, project["project_id"])
                             if x.get("enabled"))
        except Exception:  # noqa: BLE001 — a skill store problem never blanks the screen
            skills = 0
    counts["skills"] = skills

    def step(key: str, label: str, done: bool, count: int, todo: str, where: str,
             optional: bool = False) -> dict[str, Any]:
        return {"key": key, "label": label, "count": count,
                "status": "done" if done else ("optional" if optional else "todo"),
                "next": "" if done else todo, "where": where}

    steps = [
        step("sources", "Metric source", counts["sources"] > 0, counts["sources"],
             "Add a metric source (Prometheus, Grafana or BOSS metrics), or load the demo fleet.",
             "/vigil?tab=signals"),
        step("regions", "Regions and fleets", counts["regions"] > 0, counts["regions"],
             "Discover the regions from the source, then add fleets from the samples.",
             "/vigil?tab=regions"),
        step("signals", "Signals", counts["signal_sets"] > 0, counts["signal_sets"],
             "Import a Grafana dashboard as the signal set.", "/vigil?tab=signals"),
        step("skills", "Health model", counts["skills"] > 0, counts["skills"],
             "Optional: add a health skill (objectives, repos, runbooks); the standard model "
             "works without one.", "/vigil?tab=models", optional=True),
        step("task", "Task", counts["tasks"] > 0, counts["tasks"],
             "Create a task: which regions, which signals, how often.", "/vigil?tab=tasks"),
        step("first_run", "First report", counts["reports"] > 0, counts["reports"],
             "Run the task (Run now) for its first report.", "/vigil?tab=tasks"),
    ]
    if counts["regions"] > 0 and counts["groups"] == 0:
        steps[1]["next"] = "Add fleets from the samples (Highest traffic, Newest regions, ...)."
    required = [s for s in steps if s["status"] != "optional"]
    done = sum(1 for s in required if s["status"] == "done")
    suggestions = [s["next"] for s in steps if s["next"]]
    if not project_out["exists"] or (counts["sources"] == 0 and not demo["loaded"]):
        suggestions.insert(0, "Load the demo fleet to try Vigil on known incidents "
                              "(POST /v1/vigil/demo-fleet).")
    if done == len(required):
        suggestions = ["Everything is set up. Open the latest report, or add another task."] + \
            [s["next"] for s in steps if s["status"] == "optional" and s["next"]]
    return {"project": project_out, "demo": demo, "counts": counts, "steps": steps,
            "progress": {"done": done, "of": len(required)},
            "complete": done == len(required), "next": suggestions}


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
