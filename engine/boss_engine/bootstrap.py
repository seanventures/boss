import logging
import os
import re

from sqlalchemy import text

from .config import get_settings
from .db import ensure_schema, get_engine
from .services.core import emit_event, make_id
from .services.agent_studio import AgentStudioService
from .services.agent_bus import A2AService
from .services.entitlements import EntitlementBrokerService
from .services.event_subscription_service import seed_default_event_subscriptions
from .services.feature_catalog import FeatureCatalog
from .services.mcp_registry import ensure_mcp_server
from .services.members import MemberDirectoryService
from .services.skill_registry import seed_system_skills
from .services.specpack import SpecPackService
from .services.toolchain_registry import ToolchainRegistryService
from .services.workflows import seed_specpack_workflows
from .services.work_orchestration import WorkOrchestrationService

_log = logging.getLogger(__name__)


# Built-in MCP servers BOSS ships with — idempotently registered so they're always present in
# the capability catalog. They are SERVED by the `mcp-tools` compose service
# (tools/mcp_tools_mux.py, scripts/install/community-compose.yml), so the seeded address is that
# service's, never 127.0.0.1: inside the API container 127.0.0.1 is the API itself, and every
# install that seeded the loopback address opened on three dead servers (skills-mcp spec RC3).
# `BOSS_MCP_TOOLS_HOST` names the host for a BOSS run outside compose (a developer's machine).
# test_seeded_mcp_servers_are_in_compose keeps every seeded host a compose service.
MCP_TOOLS_HOST = os.environ.get("BOSS_MCP_TOOLS_HOST", "mcp-tools").strip() or "mcp-tools"


def mcp_tools_ports() -> tuple[int, int, int, int]:
    """(devops-reference, web-intel, doc-render, service-desk) ports; BOSS_MCP_TOOLS_PORTS overrides
    them for a machine where the defaults are taken. tools/mcp_tools_mux.py reads the same
    variable."""
    raw = os.environ.get("BOSS_MCP_TOOLS_PORTS", "").strip()
    try:
        ports = tuple(int(p) for p in raw.split(",")) if raw else (8765, 8770, 8771, 8772)
    except ValueError:
        ports = (8765, 8770, 8771, 8772)
    return ports if len(ports) == 4 else (8765, 8770, 8771, 8772)  # type: ignore[return-value]


_DEVOPS_PORT, _WEB_INTEL_PORT, _DOC_RENDER_PORT, _SERVICE_DESK_PORT = mcp_tools_ports()

#: The release's own review of the servers it ships, recorded as such (not as a person's).
FIRST_PARTY_REVIEW = "boss (first-party)"

#: Bumped when the seeded rows change; a row on an older version, untouched by any person, is
#: brought up to date on the next boot (`migrate_builtin_mcp_servers`).
BUILTIN_MCP_VERSION = "5"

BUILTIN_MCP_SERVERS = [
    {
        "name": "boss-devops-reference",
        "url": f"http://{MCP_TOOLS_HOST}:{_DEVOPS_PORT}/mcp",
        "risk_tier": 0,
        "data_boundary": "public",
        "description": "External DevOps reference data: cloud_reference_pricing, engineering_runbook",
    },
    {
        "name": "web-intel",
        "url": f"http://{MCP_TOOLS_HOST}:{_WEB_INTEL_PORT}/mcp",
        # READS ONLY: fetching, studying and searching public pages and rendering a mockup change
        # nothing anywhere. Tier 2 made every call wait for a person.
        "risk_tier": 0,
        "data_boundary": "public",
        "description": "Render, study and search external websites, and screenshot HTML mockups: "
                       "fetch_page, study_site, search_web, render_mockup",
    },
    {
        "name": "doc-render",
        "url": f"http://{MCP_TOOLS_HOST}:{_DOC_RENDER_PORT}/mcp",
        "risk_tier": 0,
        "data_boundary": "internal",
        "description": "Render Markdown to PDF: render_markdown_pdf",
    },
    {
        # KG P7b: the Service Desk mock (tools/mcp_service_desk_mock.py) Historical Pattern consults for prior
        # incidents correlated with a subject's connected code — a project's REAL connected
        # source once a real Service Desk integration ships; every project is seeded with this one so
        # the step's `contract.calls` can be enforced like any other MCP, not exempted from it.
        "name": "service-desk",
        "url": f"http://{MCP_TOOLS_HOST}:{_SERVICE_DESK_PORT}/mcp",
        "risk_tier": 0,
        "data_boundary": "internal",
        "description": ("Past and open incidents and tickets (Historical Pattern; the DQ "
                        "pipeline opens, attaches and updates its incidents here): "
                        "get_incident, list_incidents, list_teams, create_incident, "
                        "attach_to_incident, update_incident"),
    },
]


#: Built-in servers a release renamed: old name → new name. The row keeps its id (and so every
#: role's grant of it); only the name moves. A person's removal of the old name carries over.
RENAMED_BUILTIN_MCP_SERVERS = {"itsm": "service-desk"}


def rename_builtin_mcp_servers(connection, project_id) -> list[str]:
    """Rename the built-in servers a release renamed (RENAMED_BUILTIN_MCP_SERVERS), in place.
    Returns the new names given. A project that already has the new name keeps both rows as
    they are; an operator who removed the old one has the new one excluded too."""
    from .services import seed_exclusions

    renamed: list[str] = []
    for old, new in RENAMED_BUILTIN_MCP_SERVERS.items():
        if seed_exclusions.is_excluded(connection, project_id, "mcp_server", old):
            seed_exclusions.exclude(connection, project_id, "mcp_server", new,
                                    actor="bootstrap", reason=f"{old} was removed; renamed {new}")
        row = connection.execute(
            text("UPDATE mcp_servers SET name = :new, updated_at = now() "
                 "WHERE project_id = :p AND lower(name) = :old AND NOT EXISTS ("
                 "SELECT 1 FROM mcp_servers m WHERE m.project_id = :p AND lower(m.name) = :new) "
                 "RETURNING id"), {"p": project_id, "old": old, "new": new}).first()
        if row is not None:
            emit_event(connection, project_id, "mcp.builtin_server_renamed", "bootstrap",
                       "mcp_server", str(row[0]), {"from": old, "to": new})
            renamed.append(new)
    return renamed


def builtin_provenance() -> dict:
    return {"source": "builtin", "version": BUILTIN_MCP_VERSION, "trusted": True,
            "reviewed_by": FIRST_PARTY_REVIEW}


def migrate_builtin_mcp_servers(connection, project_id) -> list[str]:
    """Bring the servers BOSS seeded up to the current release: the `mcp-tools` address, the
    tier, and the first-party review. Returns the names moved.

    ONLY ROWS NO PERSON TOUCHED: provenance source "builtin" (an edit makes it
    "builtin_edited") and no `edited_by`. A server an operator re-pointed or removed stays as
    they left it (seed_exclusions is asked by ensure_mcp_server). The recorded reachability is
    cleared, because it described the old address."""
    import json as _json

    moved: list[str] = []
    rename_builtin_mcp_servers(connection, project_id)
    wanted = {s["name"].lower(): s for s in BUILTIN_MCP_SERVERS}
    rows = connection.execute(
        text("SELECT id, name, url, risk_tier, provenance FROM mcp_servers "
             "WHERE project_id = :p"), {"p": project_id}).mappings().all()
    for row in rows:
        srv = wanted.get(str(row["name"]).lower())
        if srv is None:
            continue
        provenance = row["provenance"] if isinstance(row["provenance"], dict) else \
            _json.loads(row["provenance"] or "{}")
        if provenance.get("source") != "builtin" or provenance.get("edited_by"):
            continue
        if (row["url"] == srv["url"] and int(row["risk_tier"]) == srv["risk_tier"]
                and provenance.get("version") == BUILTIN_MCP_VERSION):
            continue
        from .services.mcp_registry import migrate_seeded_server

        migrate_seeded_server(connection, project_id, str(row["id"]), url=srv["url"],
                              risk_tier=srv["risk_tier"], description=srv["description"],
                              provenance={**provenance, **builtin_provenance(),
                                          "seeded_url_before": row["url"]})
        emit_event(connection, project_id, "mcp.builtin_server_migrated", "bootstrap",
                   "mcp_server", str(row["id"]), {"name": row["name"], "from": row["url"],
                                                   "to": srv["url"]})
        moved.append(str(row["name"]))
    return moved


def seed_project_defaults(
    connection,
    settings,
    project_id,
    *,
    entitlements,
    members,
    specpack,
    actor="bootstrap",
    budget_policy_id=None,
    later=False,
):
    """Seed the COMMON per-project defaults every org/project gets: a budget
    policy, default members, the core pack + default agent modules, entitlement
    sources, and the built-in MCP servers. Idempotent. Shared by bootstrap and
    by onboarding a new organization so every org starts from the same template.

    EVERY AGENT IT TOUCHES IS SEALED ONCE, at the end (agent_identity.sealing_once): a role
    installed and then given eight skills and two MCP servers is v1, not v11.

    `later=True` seeds what a first run needs NOW and leaves the rest (LATER_PARTS) to
    `seed_project_later`, run by the `project.seed` job: Create and start waited 8.9 s on CI
    (minutes on a loaded laptop) for 33 governance workflows, the Agent Studio catalog and the
    connector MCP grants nobody needs in the first minute (first-run walk 2027-01-01).
    """
    from .services.agent_identity import sealing_once

    with sealing_once():
        _seed_project_defaults(
            connection, settings, project_id, entitlements=entitlements, members=members,
            specpack=specpack, actor=actor, budget_policy_id=budget_policy_id, later=later)


#: What `seed_project_later` seeds (and `seed_project_defaults(later=True)` leaves to it): the
#: shipped cast's archetypes and their grants, the spec pack's governance workflows, the Agent
#: Studio catalog and the agents' templates. Never the MCP and connector grants: those are in
#: Create itself (a run started at once reaches its agents' tools). The job repeats them first,
#: in the whole seed's order; each part is idempotent, so running it twice changes nothing.
LATER_PARTS = ("shipped_cast", "specpack_workflows", "agent_studio", "agent_templates")


def seed_project_later(connection, settings, project_id, *, specpack=None, actor="bootstrap"):
    """The rest of a project's seed (LATER_PARTS), run by the `project.seed` job after Create
    answered. Idempotent; sealed once like the seed itself."""
    from .services.agent_identity import sealing_once

    specpack = specpack or SpecPackService(settings)
    with sealing_once():
        _seed_connected(connection, settings, project_id, actor=actor)
        _seed_shipped_cast(connection, settings, project_id, specpack=specpack, actor=actor)
        _seed_catalogues(connection, settings, project_id, actor=actor)
    return {"project_id": project_id, "seeded": list(LATER_PARTS)}


def execute_seed_job(engine, settings, *, job_id, worker_id, lease_token):
    """The worker's leased `project.seed` job, run here: seed_project_later for its project, in
    one transaction. {status: succeeded|failed, retry}; a project that is gone is done."""
    from .services.jobs import JobLeaseService, LeaseNotFoundError

    with engine.begin() as connection:
        try:
            job = JobLeaseService(settings).require_active_lease(connection, worker_id, job_id,
                                                                 lease_token)
        except LeaseNotFoundError:
            return {"status": "failed", "retry": False, "error": "the job's lease is not held"}
    project_id = str(job.get("project_id") or "")
    try:
        with engine.begin() as connection:
            if connection.execute(text("SELECT 1 FROM projects WHERE id = :p"),
                                  {"p": project_id}).first() is None:
                return {"status": "succeeded", "project_id": project_id, "seeded": []}
            done = seed_project_later(connection, settings, project_id, actor="boss")
            emit_event(connection, project_id, "project.seed_finished", "boss", "project",
                       project_id, {"parts": list(LATER_PARTS)})
        return {"status": "succeeded", **done}
    except Exception as error:  # noqa: BLE001 — the queue retries; the project works meanwhile
        # The cause is in the log; the answer names only its kind (never a trace to a caller).
        _log.warning("project seed job failed", exc_info=True)
        return {"status": "failed", "retry": True,
                "error": f"the project seed failed ({type(error).__name__})"}


def _seed_connected(connection, settings, project_id, *, actor):
    # THE CONNECTOR CATALOG (BOSSAPP-849): a project made after boot gets the definitions now,
    # not at the next restart. Idempotent; its own savepoints.
    try:
        from .services.connector_catalog import sync_project as sync_connectors

        sync_connectors(connection, settings, project_id, actor=actor)
    except Exception:  # noqa: BLE001 — a fresh project must still come up
        _log.warning("connector_catalog_sync_failed", exc_info=True)
    # AND THE MCP SERVERS THEIR ROLES NAME (permissions.mcp_servers), now that the built-in
    # servers exist. The seed's half of the MCP grant: additive, and a server an operator took
    # off an agent stays off (agents.sync_role_mcp asks seed_exclusions).
    from .services.agents import sync_role_mcp
    from .services.skill_definitions import granting_once

    try:
        # Every grant here reads the roles, servers, skills and rules once (no role, server or
        # skill is made meanwhile): ~0.7 s of Create's blocking seed was per-grant reads.
        with connection.begin_nested(), granting_once():
            sync_role_mcp(connection, project_id=project_id, actor=actor)
    except Exception:  # noqa: BLE001 — a fresh project must still come up
        _log.warning("role_mcp_sync_failed", exc_info=True)


def _seed_shipped_cast(connection, settings, project_id, *, specpack, actor):
    # THE WHOLE SHIPPED CAST, AND EVERY AGENT IS SOMEBODY: the archetypes and any role of a
    # baked pack this project has that the core install did not cover, their grants, and an
    # agt_ id, a birth and a version for any role that predates Agent World. The same function
    # the API runs on every boot for every project (shipped_cast.sync_project; idempotent).
    from .services.shipped_cast import sync_project as sync_shipped_cast

    try:
        with connection.begin_nested():
            sync_shipped_cast(connection, settings, project_id, specpack=specpack, actor=actor)
    except Exception:  # noqa: BLE001
        _log.warning("shipped_cast_sync_failed", exc_info=True)


def _seed_catalogues(connection, settings, project_id, *, actor):
    from .services.step_agents import agents_read_once

    with agents_read_once():
        seed_specpack_workflows(
            connection,
            project_id=project_id,
            workflow_root=settings.specpack_root / "workflows",
            actor=actor,
        )
    AgentStudioService(settings).seed_catalog(connection, project_id, actor)
    # EVERY AGENT KNOWS ITS TEMPLATE (BOSSAPP-1564): the rule's pass, no spend; the decision
    # model settles the ambiguous ones at boot (agent_templates.decide_all).
    try:
        from .services import agent_templates

        with connection.begin_nested():
            agent_templates.map_agents(connection, settings, project_id, actor=actor)
    except Exception:  # noqa: BLE001 — a fresh project must still come up
        _log.warning("agent_template_mapping_failed", exc_info=True)


def _seed_project_defaults(
    connection,
    settings,
    project_id,
    *,
    entitlements,
    members,
    specpack,
    actor="bootstrap",
    budget_policy_id=None,
    later=False,
):
    bp_id = budget_policy_id or f"bp_{project_id}"
    connection.execute(
        text(
            """
            INSERT INTO budget_policies (
                id, scope_type, scope_id, daily_cap_usd_micros, monthly_cap_usd_micros,
                burst_cap_usd_micros_per_min, max_concurrent_jobs, max_workers_total,
                allowed_model_tiers, soft_cap_pct, auto_lite_mode_pct,
                freeze_provisioning_pct, freeze_tier2_pct
            )
            VALUES (
                :bp_id, 'project', :scope_id, :daily_cap, :monthly_cap, :burst_cap,
                3, 2, '["gpt-5.2-codex"]'::jsonb, 0.70, 0.85, 0.90, 0.95
            )
            ON CONFLICT (id) DO NOTHING
            """
        ),
        {
            "bp_id": bp_id,
            "scope_id": project_id,
            "daily_cap": settings.daily_cap_usd_micros,
            "monthly_cap": settings.monthly_cap_usd_micros,
            "burst_cap": settings.burst_cap_usd_micros_per_min,
        },
    )
    members.seed_default_members(connection, project_id, actor)
    specpack.install_pack(connection, project_id, settings.core_pack_id, actor)
    specpack.install_default_agent_modules(connection, project_id, actor)
    # THE WORKFLOWS A DIRECTIVE IS ROUTED TO. Without them `Build` answers 409 "No approved
    # workflow mapping matched this class of work" — the core feature failing on a clean
    # install, which is exactly what happened here. The API also seeds at boot for the default
    # project; doing it HERE means any project that is ever seeded gets it, rather than only
    # the one the container was told about.
    try:
        from .services.step_agents import agents_read_once
        from .services.workflow_catalogue import seed as seed_workflows

        # ONE READ OF THE PROJECT'S AGENTS for every workflow it publishes (nothing here changes
        # an agent or a grant): each publish re-read and re-linted them all.
        with agents_read_once():
            seed_workflows(connection, project_id, actor=actor)
    except Exception as exc:  # noqa: BLE001 — a project must still be created without it
        _log.warning("delivery catalogue not seeded for %s: %s", project_id, exc)
    diagnostics = []
    for module_id in specpack.DEFAULT_AGENT_MODULE_IDS:
        module = specpack.load_agent_module_spec(module_id)
        role_key, module_diagnostics = (
            specpack.skill_reference_diagnostics_for_module(module)
        )
        diagnostics.extend(
            {
                **item,
                "module_id": module_id,
                "role_key": role_key,
            }
            for item in module_diagnostics
        )
    if diagnostics:
        emit_event(
            connection,
            project_id,
            "rolespec.skill_reference_diagnostics",
            actor,
            "project",
            project_id,
            {
                "count": len(diagnostics),
                "unresolved": sum(
                    item["status"] == "unresolved" for item in diagnostics
                ),
                "legacy_aliases": sum(
                    item["status"] == "legacy_alias" for item in diagnostics
                ),
                "items": diagnostics,
            },
        )
    entitlements.seed_default_sources(connection, project_id, actor)
    seed_system_skills(
        connection,
        project_id,
        entitlements.list_skills(),
        actor,
    )
    # AND GIVE THE AGENTS THEIR SKILLS. Roles declare `allowed_skills`; the runtime grants on
    # `role_skills`; nothing joined them, so every install had agents holding nothing. Runs
    # after seed_system_skills because it can only assign skills the project actually has.
    from .services.skill_definitions import drop_unrunnable_grants, sync_role_skills

    try:
        # A GRANT NOTHING CAN RUN, made before BOSSAPP-1366, comes off first (audited).
        drop_unrunnable_grants(connection, project_id, actor=actor)
        sync_role_skills(connection, project_id=project_id, actor=actor)
    except Exception:  # noqa: BLE001 — a fresh project must still come up
        _log.warning("role_skill_sync_failed", exc_info=True)

    ToolchainRegistryService(settings).seed_sources(connection, project_id, actor)
    # seed the meeting role-agent template so a new org's panel isn't empty
    from .services.meeting_service import seed_roles
    seed_roles(connection, project_id)
    for srv in BUILTIN_MCP_SERVERS:
        ensure_mcp_server(
            connection,
            project_id,
            srv["name"],
            srv["url"],
            risk_tier=srv["risk_tier"],
            data_boundary=srv["data_boundary"],
            description=srv["description"],
            publisher={"id": "boss", "name": "BOSS", "kind": "system"},
            provenance=builtin_provenance(),
            # A re-seed must not undo the operator: a server they edited keeps their URL and
            # tier, and one they removed stays removed. See ensure_mcp_server.
            respect_operator=True, _seed=True,
        )
    # THE MCP AND CONNECTOR GRANTS ARE NEVER LATER: a run started the moment Create answers
    # reaches its agents' tools, so the servers and the grants exist before the project does.
    _seed_connected(connection, settings, project_id, actor=actor)
    if not later:
        # (Later, the shipped cast's archetypes and their grants: the roles a first run staffs
        # were born with the core pack above.)
        _seed_shipped_cast(connection, settings, project_id, specpack=specpack, actor=actor)
    seed_default_event_subscriptions(connection, project_id)
    FeatureCatalog(settings).seed_from_traceability(connection, project_id)
    if not later:
        _seed_catalogues(connection, settings, project_id, actor=actor)
    WorkOrchestrationService(settings).seed_defaults(connection, project_id, actor)
    a2a = A2AService(settings)
    for channel in (
        {
            "channel_key": "coordination",
            "name": "Work coordination",
            "description": "Instructions, status, questions, answers, task offers, and resource coordination.",
            "allowed_message_kinds": [
                "instruction", "status", "question", "answer", "task_offer",
                "task_accept", "resource_request", "resource_grant", "cancel", "error",
            ],
        },
        {
            "channel_key": "evidence",
            "name": "Evidence and decisions",
            "description": "Artifacts, evidence, and explicit decision handoffs.",
            "allowed_message_kinds": [
                "artifact", "evidence", "decision_request", "decision_result", "error",
            ],
        },
        {
            "channel_key": "telemetry",
            "name": "Runtime telemetry",
            "description": "Job, agent, panel, worker, and transport status for operations visibility.",
            "allowed_message_kinds": ["status", "metric", "heartbeat", "error"],
        },
    ):
        a2a.create_channel(
            connection,
            project_id=project_id,
            description=channel["description"],
            allowed_message_kinds=channel["allowed_message_kinds"],
            allowed_schema_versions={"boss.a2a": [1]},
            retention_seconds=604800,
            max_payload_bytes=settings.a2a_max_payload_bytes,
            actor=actor,
            channel_key=channel["channel_key"],
            name=channel["name"],
        )


def _install_builtin_templates(connection, org_id: str) -> None:
    """An org gets the shipped templates when it is CREATED, so reading its template list later
    writes nothing (a GET stays a GET). Never fails the seed: a template that cannot be read is
    the template validator's report, not a broken install."""
    try:
        from .templates.service import sync_builtins

        with connection.begin_nested():
            sync_builtins(connection, org_id)
    except Exception as exc:  # noqa: BLE001
        print(f"[seed] built-in templates not installed for {org_id}: {type(exc).__name__}")


def onboard_org(connection, settings, name, *, entitlements, members, specpack, slug=None):
    """Create a new organization (org → workspace → project) and seed it with the
    common defaults. Returns the new ids. Used by the admin onboarding endpoint."""
    org_id = make_id("org")
    workspace_id = make_id("ws")
    project_id = make_id("proj")
    base_slug = re.sub(r"[^a-z0-9]+", "-", (slug or name or "org").lower()).strip("-") or "org"
    project_slug = f"{base_slug}-main"
    connection.execute(
        text("INSERT INTO orgs (id, name) VALUES (:id, :name)"),
        {"id": org_id, "name": name},
    )
    connection.execute(
        text("INSERT INTO workspaces (id, org_id, name) VALUES (:id, :org, :name)"),
        {"id": workspace_id, "org": org_id, "name": "Default workspace"},
    )
    connection.execute(
        text("INSERT INTO projects (id, workspace_id, name, slug) VALUES (:id, :ws, :name, :slug)"),
        {"id": project_id, "ws": workspace_id, "name": f"{name} workspace", "slug": project_slug},
    )
    seed_project_defaults(
        connection, settings, project_id,
        entitlements=entitlements, members=members, specpack=specpack, actor="onboarding",
    )
    _install_builtin_templates(connection, org_id)
    return {"org_id": org_id, "workspace_id": workspace_id, "project_id": project_id, "name": name}


#: A project slug: kebab-case, 2-63 characters (it is also the project's id, as `boss-dogfood` is).
PROJECT_SLUG = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


class ProjectExists(Exception):
    """The slug is taken. `project_id` names the existing project when it is in the caller's org
    (None when the id is used elsewhere: another org's project is not disclosed)."""

    def __init__(self, slug: str, project_id: str | None):
        super().__init__(slug)
        self.slug = slug
        self.project_id = project_id


def project_slug_for(name: str, slug: str | None) -> str:
    """The slug asked for, or one made from the name. Raises ValueError with what to do."""
    if slug is not None and str(slug).strip():
        candidate = str(slug).strip()
        if candidate != candidate.lower() or not PROJECT_SLUG.match(candidate) \
                or not 2 <= len(candidate) <= 63:
            raise ValueError(
                "The slug must be kebab-case: 2-63 lowercase letters, digits and single hyphens, "
                "starting and ending with a letter or digit (for example northpeak-bank-a).")
        return candidate
    derived = re.sub(r"[^a-z0-9]+", "-", str(name or "").lower()).strip("-")[:63].strip("-")
    if len(derived) < 2:
        raise ValueError("Give the project a slug: its name has too few letters or digits to make one.")
    return derived


def slug_taken(connection, org_id: str, slug: str) -> bool:
    """Whether create_project would refuse this slug (ProjectExists): the same query."""
    return connection.execute(text(
        "SELECT 1 FROM projects p JOIN workspaces w ON w.id = p.workspace_id "
        "WHERE p.id = :s OR (p.slug = :s AND w.org_id = :o) LIMIT 1"),
        {"s": slug, "o": org_id}).first() is not None


def free_project_name(connection, org_id: str, name: str) -> str:
    """THE NAME ADD PROJECT OFFERS (BOSSAPP-946): `name` when no project has it, else "name 2",
    "name 3" … — the first create_project would accept. Add project pre-filled "HelpDesk AI",
    already taken, and Create was refused for it."""
    base = str(name or "").strip()[:110]
    try:
        if not slug_taken(connection, org_id, project_slug_for(base, None)):
            return base
    except ValueError:
        return base          # too few letters for a slug: the create says so in words
    for n in range(2, 100):
        candidate = f"{base} {n}"
        if not slug_taken(connection, org_id, project_slug_for(candidate, None)):
            return candidate
    return base


#: What a project is for (projects.project_type): `app` builds apps; `knowledge_graph` maps an
#: existing codebase into a knowledge graph (services/knowledge/project_setup.py guides it).
PROJECT_TYPES = ("app", "knowledge_graph")
#: Types BOSS makes itself, never asked for through POST /v1/projects: `operations` is the
#: repo-less project per org that holds Operation Vigil's tasks (vigil/operations.py).
INTERNAL_PROJECT_TYPES = ("operations",)


def project_type_for(value, *, internal: bool = False) -> str:
    """The type asked for, `app` when none was. Raises ValueError naming the types."""
    chosen = str(value or "").strip().lower().replace("-", "_") or "app"
    if internal and chosen in INTERNAL_PROJECT_TYPES:
        return chosen
    if chosen not in PROJECT_TYPES:
        raise ValueError("The project type is app (build apps) or knowledge_graph (a knowledge "
                         "graph for an existing codebase).")
    return chosen


#: The job that finishes a new project's seed (seed_project_later), leased by the worker and run
#: in the API (POST /v1/projects/seed/execute).
PROJECT_SEED_JOB = "project.seed"


def create_project(connection, settings, *, org_id, name, slug=None, description=None,
                   actor="boss", entitlements, members, specpack, project_type=None,
                   internal_type: bool = False, background: bool | None = None):
    """A new project in an existing org, SEEDED EXACTLY LIKE THE DEFAULT ONE: the same
    `seed_project_defaults` that bootstrap runs for `boss-dogfood` and onboarding runs for a new
    org (budget policy, members, packs and agents, skills and their grants, MCP servers and their
    grants, the shipped cast, workflows, the delivery catalogue, trackers, A2A channels). Identity
    needs nothing per project: Owner/Admin bindings are org-scoped and cover it at once.

    The slug is the project's id too (as `boss-dogfood` is). Raises ProjectExists for a slug in use
    and ValueError for a bad name or slug."""
    name = str(name or "").strip()
    if not name:
        raise ValueError("Give the project a name.")
    if len(name) > 120:
        raise ValueError("The project name is longer than 120 characters.")
    description = (str(description).strip() or None) if description is not None else None
    if description and len(description) > 2000:
        raise ValueError("The description is longer than 2000 characters.")
    project_slug = project_slug_for(name, slug)
    kind = project_type_for(project_type, internal=internal_type)
    # One creator per slug at a time: two presses of Create make one project.
    connection.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"),
                       {"k": f"project.create:{project_slug}"})
    clash = connection.execute(text(
        "SELECT p.id, w.org_id FROM projects p JOIN workspaces w ON w.id = p.workspace_id "
        "WHERE p.id = :s OR (p.slug = :s AND w.org_id = :o) "
        "ORDER BY (w.org_id = :o) DESC LIMIT 1"), {"s": project_slug, "o": org_id}).first()
    if clash is not None:
        raise ProjectExists(project_slug, str(clash[0]) if str(clash[1]) == org_id else None)
    workspace = connection.execute(text(
        "SELECT id, name FROM workspaces WHERE org_id = :o ORDER BY created_at, id LIMIT 1"),
        {"o": org_id}).first()
    if workspace is None:
        if connection.execute(text("SELECT 1 FROM orgs WHERE id = :o"), {"o": org_id}).first() is None:
            raise ValueError("That organization does not exist.")
        workspace_id = make_id("ws")
        connection.execute(text("INSERT INTO workspaces (id, org_id, name) VALUES (:id, :o, :n)"),
                           {"id": workspace_id, "o": org_id, "n": "Default workspace"})
    else:
        workspace_id = str(workspace[0])
    connection.execute(text(
        "INSERT INTO projects (id, workspace_id, name, slug, description, project_type) "
        "VALUES (:id, :ws, :name, :slug, :description, :kind)"),
        {"id": project_slug, "ws": workspace_id, "name": name, "slug": project_slug,
         "description": description, "kind": kind})
    # WHAT A FIRST RUN NEEDS NOW, THE REST IN THE BACKGROUND (`project_seed_in_background`): the
    # `project.seed` job runs seed_project_later; it is queued in this transaction, so it exists
    # exactly when the project does. `background=False` seeds everything here.
    later = bool(getattr(settings, "project_seed_in_background", False)) if background is None \
        else bool(background)
    seed_project_defaults(
        connection, settings, project_slug,
        entitlements=entitlements, members=members, specpack=specpack, actor=actor, later=later,
    )
    if later:
        from .services.jobs import enqueue_job

        enqueue_job(connection, project_slug, PROJECT_SEED_JOB, {"project_id": project_slug},
                    priority=10, dedupe_key=f"{PROJECT_SEED_JOB}:{project_slug}",
                    role_key=None)
    # THE ORG'S MODELS FROM THE FIRST MINUTE (org_models): its connections are mirrored into
    # the new project; the model choices are read from the org already.
    from .services import org_models

    org_models.sync_for(connection, project_slug, actor=actor)
    # THE PROJECT'S CAPTAIN AUTHORITY (identity/captain_authority.py), sponsored by its Owner, so
    # always-on builds here start without a person's grant. Created later (at boot, or on first
    # use) when the project has no Owner person or no Captain Passport yet.
    try:
        from .identity import captain_authority

        with connection.begin_nested():
            captain_authority.ensure_for_project(connection, project_slug)
    except Exception:  # noqa: BLE001 — never fails a project's creation
        pass
    return {"project_id": project_slug, "workspace_id": workspace_id, "org_id": org_id,
            "name": name, "slug": project_slug, "description": description,
            "project_type": kind, "seed": "background" if later else "done"}


def seed() -> None:
    settings = get_settings()
    settings.artifact_root.mkdir(parents=True, exist_ok=True)
    engine = get_engine(settings)
    entitlements = EntitlementBrokerService(settings)
    members = MemberDirectoryService(settings)
    specpack = SpecPackService(settings)
    ensure_schema(engine, settings)

    with engine.begin() as connection:
        connection.execute(
            text(
                """
                INSERT INTO orgs (id, name)
                VALUES (:id, 'BOSS')
                ON CONFLICT (id) DO NOTHING
                """
            ),
            {"id": settings.default_org_id},
        )
        _install_builtin_templates(connection, settings.default_org_id)
        connection.execute(
            text(
                """
                INSERT INTO workspaces (id, org_id, name)
                VALUES (:id, :org_id, 'Default workspace')
                ON CONFLICT (id) DO NOTHING
                """
            ),
            {"id": settings.default_workspace_id, "org_id": settings.default_org_id},
        )
        connection.execute(
            text(
                """
                INSERT INTO projects (id, workspace_id, name, slug)
                VALUES (:id, :workspace_id, 'Default project', 'boss-dogfood')
                ON CONFLICT (id) DO NOTHING
                """
            ),
            {
                "id": settings.default_project_id,
                "workspace_id": settings.default_workspace_id,
            },
        )
        seed_project_defaults(
            connection, settings, settings.default_project_id,
            entitlements=entitlements, members=members, specpack=specpack,
            budget_policy_id="bp_boss_default",
        )
        try:
            from .services.deployment_fleet import ensure_local_host

            with connection.begin_nested():
                ensure_local_host(connection, settings.default_project_id, actor="bootstrap")
        except Exception:  # noqa: BLE001 — schema-partial unit tests or remote installs
            _log.debug("local_host_ensure_skipped", exc_info=True)


def main() -> None:
    seed()
    print("BOSS bootstrap seed complete.")


if __name__ == "__main__":
    main()
