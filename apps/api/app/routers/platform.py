"""Platform Ops epic routers — identity, on-call, security, release, etc.

Agents add routers here and register them in ``mount_platform_routers``.
Keep domain logic in ``engine/boss_engine/services/*``; routes stay thin.
"""
from __future__ import annotations

from fastapi import FastAPI


def mount_platform_routers(app: FastAPI) -> None:
    """Include optional platform domain routers when present."""
    # Run tags, run search and bulk stop / run again / purge (BOSSAPP-1519). Unguarded: the
    # console's filter chips and `boss runs` read it, and a purge's audit rule lives behind it.
    # BEFORE the test runs' router: its `/runs/{run_id}/rerun` would otherwise take
    # `/runs/bulk/rerun` as a run called "bulk".
    from .workflow_run_bulk import router as workflow_run_bulk_router

    app.include_router(workflow_run_bulk_router)
    # Workflow test runs with pinned data, and re-running a run from a step (#512). Imported
    # unguarded: a test run's safety rules live behind it, and a route that silently vanished
    # on an ImportError would leave the designer's Test run button pointing at nothing.
    from .workflow_test_runs import router as workflow_test_runs_router

    app.include_router(workflow_test_runs_router)
    # boss-runner's outbox pushes (BOSSAPP-828). Unguarded for the same reason: a runner whose
    # pushes 404 would look dead to the reclaim path while its turn is alive.
    from .runner import router as runner_router

    app.include_router(runner_router)
    # System health: deploy readiness, the system doctor's findings and actions (stability).
    try:
        from .system_health import router as system_health_router

        app.include_router(system_health_router)
    except ImportError:
        pass
    # The Infra Agent's storage self-healing (BOSSAPP-1157): incidents, summary, rules, hold,
    # the host helper's samples and signed jobs. Unguarded: the strip polls it on every area.
    from .infra_storage import router as infra_storage_router

    app.include_router(infra_storage_router)
    # Identity IdP catalog + setup blueprints
    try:
        from .idp_catalog import router as identity_router

        app.include_router(identity_router)
    except ImportError:
        pass

    # On-call schedules, escalations, SRE automation
    try:
        from .oncall_sre import router as oncall_router

        app.include_router(oncall_router)
    except ImportError:
        pass

    # AI SRE capability ledger (awesome-ai-sre map)
    try:
        from .ai_sre import router as ai_sre_router

        app.include_router(ai_sre_router)
    except ImportError:
        pass

    # AI SRE observe-only overwatch tick (do not fold into ai_sre.py)
    try:
        from .ai_sre_overwatch import router as ai_sre_overwatch_router

        app.include_router(ai_sre_overwatch_router)
    except ImportError:
        pass

    # First-class incident runbooks (validate + Decision; not GA)
    try:
        from .sre_runbooks import router as sre_runbooks_router

        app.include_router(sre_runbooks_router)
    except ImportError:
        pass

    # AIOps noise report + NL observability query plan (not live PromQL)
    try:
        from .sre_noise import router as sre_noise_router

        app.include_router(sre_noise_router)
    except ImportError:
        pass

    # Evidence-only SRE incident postmortems (not break-glass, not GA)
    try:
        from .sre_postmortem import router as sre_postmortem_router

        app.include_router(sre_postmortem_router)
    except ImportError:
        pass

    # Incident response: an app's own signals door, the incident card, the report export.
    # Imported unguarded: a door that silently fails to mount is an app that cannot report.
    from .incident_response import router as incident_response_router

    app.include_router(incident_response_router)

    # Deterministic SRE bench (no vendors)
    try:
        from .sre_bench import router as sre_bench_router

        app.include_router(sre_bench_router)
    except ImportError:
        pass

    # Security vulnerability scanning (Semgrep/Trivy/OSV)
    try:
        from .security_scan import router as security_router

        app.include_router(security_router)
    except ImportError:
        pass

    # Project release planning + status board
    try:
        from .release_planning import router as release_router

        app.include_router(release_router)
    except ImportError:
        pass

    # Community v1 lock summary (in / out / cloud counts only)
    try:
        from .v1_lock import router as v1_lock_router

        app.include_router(v1_lock_router)
    except ImportError:
        pass

    # Token efficiency / packing optimization
    try:
        from .token_efficiency import router as token_router

        app.include_router(token_router)
    except ImportError:
        pass

    # Distributed worker autoscaling control plane
    try:
        from .worker_autoscaling import router as worker_as_router

        app.include_router(worker_as_router)
    except ImportError:
        pass

    # Observability suite expansions
    try:
        from .observability_suite import router as obs_router

        app.include_router(obs_router)
    except ImportError:
        pass

    # CI/CD pipeline provenance & multi-vendor generate
    try:
        from .cicd_pipelines import router as cicd_router

        app.include_router(cicd_router)
    except ImportError:
        pass

    try:
        from .provider_conformance import router as provider_conf_router
        app.include_router(provider_conf_router)
    except ImportError:
        pass

    # Concurrency & scheduling governance (BOSS-100)
    try:
        from .concurrency import router as concurrency_router

        app.include_router(concurrency_router)
    except ImportError:
        pass

    # Safety gates: branch protection / live-demo ready (BOSS-324)
    try:
        from .safety_gates import router as safety_router

        app.include_router(safety_router)
    except ImportError:
        pass

    # Native Work Plane — initiatives / modules / cycles / roadmaps (BOSS-331/358)
    try:
        from .work_plane import router as work_plane_router

        app.include_router(work_plane_router)
    except ImportError:
        pass

    # BOSSAPP-622 — knowledge graph read and manage surface
    try:
        from .knowledge import router as knowledge_router

        app.include_router(knowledge_router)
    except ImportError:
        pass
    # BOSSAPP-768 — the Graph area's read path (overview, neighbourhood, node, tree, search)
    try:
        from .knowledge_view import router as knowledge_view_router

        app.include_router(knowledge_view_router)
    except ImportError:
        pass

    # BOSSAPP-768 S5 — archive / restore a project. Unguarded: a broken import fails the boot.
    from .projects_archive import router as projects_archive_router

    app.include_router(projects_archive_router)

    # Delete a project with a full cleanup (services/projects_delete.py).
    from .projects_delete import router as projects_delete_router

    app.include_router(projects_delete_router)

    # BOSSAPP-810 — New project: the project page's view and Import's repository facts (reads).
    from .start_project import router as start_project_router

    app.include_router(start_project_router)

    # BOSSAPP-913/914 — the Project experience: one read per Project-page tab, the captain, the
    # onboarding agent, ⌘K and Project › Settings. Unguarded: a broken import fails the boot.
    from .project_experience import router as project_experience_router

    app.include_router(project_experience_router)
    # Add a project › Folder on host (screen 03): read-only folder probe + the source record.
    from .host_folders import router as host_folders_router

    app.include_router(host_folders_router)
    # Local-first projects (BOSSAPP-915): the local repository, its change sets and Merge,
    # import, the machine checks, Publish to GitHub, and work waiting for GitHub.
    from .local_projects import router as local_projects_router

    app.include_router(local_projects_router)
    # The test plan's ledger (`boss qa report`): one row per attempt at a fault case, read-only.
    from .qa_ledger import router as qa_ledger_router

    app.include_router(qa_ledger_router)
    # The change page as a git-style review, local and GitHub alike (BOSSAPP-954).
    from .change_review import router as change_review_router

    app.include_router(change_review_router)
    # A project's repository at any ref: tree, file, history, blame, compare (BOSSAPP-1576).
    from .repo_browse import router as repo_browse_router

    app.include_router(repo_browse_router)
    # The local git remote (BOSSAPP-948): /git/<project>.git over git's smart HTTP.
    from .local_git import router as local_git_router

    app.include_router(local_git_router)
    # Infra › Add a server (agentic-factory 3): read + probe, Add and set up, the setup page.
    from .add_server import router as add_server_router

    app.include_router(add_server_router)
    # Project › Health › Watch this app (agentic-factory 2): the SRE agent's read, Start
    # watching, the landing and its one gate — over Observability's rules and contact points.
    from .watch_app import router as watch_app_router

    app.include_router(watch_app_router)
    # Add a project v2 (new-project-v2): Helm's understanding, the preview, Create and start.
    from .add_project import router as add_project_router

    app.include_router(add_project_router)
    # Sample projects from the console (BOSSAPP-1592): the gallery, one-button setup, Try it.
    from .samples import router as samples_router

    app.include_router(samples_router)
    # Easy Mode (BOSSAPP-1274): launch a project, with attachments (BOSSAPP-1275).
    from .factory_launch import router as factory_launch_router

    app.include_router(factory_launch_router)

    # BOSSAPP-768 — Rules review: the business rules agents propose, approved by a person
    try:
        from .knowledge_rules import router as knowledge_rules_router

        app.include_router(knowledge_rules_router)
    except ImportError:
        pass

    # Agent design review and lock, per workflow stage (design §4.6)
    try:
        from .workflow_designs import router as workflow_designs_router

        app.include_router(workflow_designs_router)
    except ImportError:
        pass

    # Solution Pack 2 (regulatory change to controls): control library, obligation -> control -> code
    try:
        from .regulatory_mapping import router as regulatory_mapping_router

        app.include_router(regulatory_mapping_router)
    except ImportError:
        pass

    # KG P7a — a regulation document and its project's ontology pack
    try:
        from .knowledge_documents import router as knowledge_documents_router

        app.include_router(knowledge_documents_router)
    except ImportError:
        pass

    # Phase 3 — the regulatory obligation register (rulebook ingestion, versions, diff)
    try:
        from .regulatory_obligations import router as regulatory_obligations_router

        app.include_router(regulatory_obligations_router)
    except ImportError:
        pass

    # BOSSAPP-768 — a knowledge-graph project's guided setup (import, team, first scan, review)
    try:
        from .knowledge_setup import router as knowledge_setup_router

        app.include_router(knowledge_setup_router)
    except ImportError:
        pass

    # BOSSAPP-768 — learning while executing: the live feed and the before/after proof
    try:
        from .knowledge_learning import router as knowledge_learning_router

        app.include_router(knowledge_learning_router)
    except ImportError:
        pass

    # BOSS-348 — earned autonomy score + value-based schedule preference
    try:
        from .earned_autonomy import router as earned_autonomy_router

        app.include_router(earned_autonomy_router)
    except ImportError:
        pass

    # BOSS-11 — persistent preview sandboxes (Workload B)
    try:
        from .preview_sandboxes import router as preview_sandbox_router

        app.include_router(preview_sandbox_router)
    except ImportError:
        pass

    # BOSSAPP-824 — pluggable execution environments (CRUD + probe)
    try:
        from .environments import router as environments_router

        app.include_router(environments_router)
    except ImportError:
        pass

    # BOSSAPP-855 — hosted remote agents as harnesses (org-level profiles)
    from .remote_agents import router as remote_agents_router

    app.include_router(remote_agents_router)

    # BOSSAPP-825 — per-project toolchain images (setup session, capture)
    try:
        from .toolchain_images import router as toolchain_images_router

        app.include_router(toolchain_images_router)
    except ImportError:
        pass
    # BOSSAPP-837 — project and org export / import (secrets as placeholders)
    from .portability import router as portability_router

    app.include_router(portability_router)
    # G2 — one workflow as a portable boss-workflow.v1 document (roles by key, secrets as
    # vault ref names, checksum; import preview, idempotent import)
    from .workflow_io import router as workflow_io_router

    app.include_router(workflow_io_router)
    # Validation and review (SPEC docs/design/validation-review §3): overrides + re-runs
    from .validation_review import router as validation_review_router

    app.include_router(validation_review_router)

    # Agent-wide OSS key management (KMS)
    try:
        from .agent_kms import router as agent_kms_router

        app.include_router(agent_kms_router)
    except ImportError:
        pass

    # Community meetings simulated E2E + evidence
    try:
        from .meetings_e2e import router as meetings_e2e_router

        app.include_router(meetings_e2e_router)
    except ImportError:
        pass

    # Community assurance demo seed (W4.5)
    try:
        from .assurance_seed import router as assurance_seed_router

        app.include_router(assurance_seed_router)
    except ImportError:
        pass

    # Local OpenAI-compatible entitlement source
    try:
        from .local_model_source import router as local_model_router

        app.include_router(local_model_router)
    except ImportError:
        pass

    # Community BYOK paste-and-connect (local_vault write-through)
    try:
        from .provider_easy_connect import router as provider_easy_connect_router

        app.include_router(provider_easy_connect_router)
    except ImportError:
        pass

    # No-spend preview fixture (View HTML without microVM)
    try:
        from .preview_fixture import router as preview_fixture_router

        app.include_router(preview_fixture_router)
    except ImportError:
        pass

    # Freeze-safe Firecracker echo exercise
    try:
        from .sandbox_echo import router as sandbox_echo_router

        app.include_router(sandbox_echo_router)
    except ImportError:
        pass

    # Community comms dry-run close-the-loop (no Slack/email send)
    try:
        from .comms_dry_run import router as comms_dry_run_router

        app.include_router(comms_dry_run_router)
    except ImportError:
        pass

    # DLQ operator remediations (list/create/retry) — do not add these to main.py
    try:
        from .deadletter_ops import router as deadletter_ops_router

        app.include_router(deadletter_ops_router)
    except ImportError:
        pass

    # The person takes part in a PRD panel: messages, Continue, pacing (meeting_discussion)
    try:
        from .meeting_discussion import router as meeting_discussion_router

        app.include_router(meeting_discussion_router)
    except ImportError:
        pass

    # Community go/no-go meeting fixture (no LLM)
    try:
        from .meetings_go_no_go import router as meetings_go_no_go_router

        app.include_router(meetings_go_no_go_router)
    except ImportError:
        pass

    # Agent Studio catalog seed (no spend / no live launch)
    try:
        from .agent_studio_seed import router as agent_studio_seed_router

        app.include_router(agent_studio_seed_router)
    except ImportError:
        pass

    # Metatron captain: persistent session, goals, watch, validated drive, overwatch
    try:
        from .metatron_captain import router as metatron_captain_router

        app.include_router(metatron_captain_router)
    except ImportError:
        pass

    # Metatron CLI v1 protocol (MT-10): streaming turns, signed policy, reviewer, grants, audit, hosts
    from .metatron_turns import router as metatron_turns_router
    from .metatron_v1 import router as metatron_v1_router

    app.include_router(metatron_turns_router)
    app.include_router(metatron_v1_router)

    try:
        from .captain import router as captain_router

        app.include_router(captain_router)
    except ImportError:
        pass

    # Focused always-on agents: builder + validated duty loop
    try:
        from .focused_agents import router as focused_agents_router

        app.include_router(focused_agents_router)
    except ImportError:
        pass

    # Agent process / handoff workflows (PRD → review → build → certify → accept)
    try:
        from .agent_processes import router as agent_processes_router

        app.include_router(agent_processes_router)
    except ImportError:
        pass

    # Project Manager steward: operate / test / validate / propose
    try:
        from .process_manager import router as process_manager_router

        app.include_router(process_manager_router)
    except ImportError:
        pass

    # Global searchable activity log (BOSS-379)
    try:
        from .activity import router as activity_router

        app.include_router(activity_router)
    except ImportError:
        pass

    # Run data encryption's background migration and re-wrap (BOSSAPP-1522): the worker's call.
    from .run_data import router as run_data_router

    app.include_router(run_data_router)

    # Govern: the Limits board and its tabs (one read each; writes stay on their own routes).
    from .govern import router as govern_router

    app.include_router(govern_router)

    # Govern › Where people decide: the ONE compliance list (services/decide_list.py).
    # Imported unguarded: the list is the boundary every gate reads; a broken import fails boot.
    from .decide_list import router as decide_list_router

    app.include_router(decide_list_router)

    # Dev autonomy (BOSSAPP-1441): the policy, the production resolver, "decided for you".
    from .autonomy import router as autonomy_router

    app.include_router(autonomy_router)

    try:
        from .factory_flow import router as factory_flow_router

        app.include_router(factory_flow_router)
    except ImportError:
        pass

    # Webhook triggers for workflows (#512): owner routes and the signed public door.
    # Imported unguarded: a broken import must fail the boot, not quietly drop the door.
    from .workflow_webhooks import router as workflow_webhooks_router

    app.include_router(workflow_webhooks_router)

    # Run hooks (BOSSAPP-1516): a waiting run resumed by a signed sender or an authenticated
    # person or service account. Unguarded, like the above.
    from .run_hooks import router as run_hooks_router

    app.include_router(run_hooks_router)

    # Decide from Slack and phone (BOSSAPP-834): chat endpoints, links, the signed public door;
    # and realtime event push authorized per event (BOSSAPP-835). Unguarded, like the above.
    from .chat_channels import router as chat_channels_router
    from .event_stream import router as event_stream_router

    app.include_router(chat_channels_router)
    app.include_router(event_stream_router)

    # Ticket systems (BOSSAPP-1047): connections, browse, import and start-from-a-ticket.
    # Imported unguarded, like the above: a broken import must fail the boot.
    from .ticket_systems import router as ticket_systems_router

    app.include_router(ticket_systems_router)

    # Document systems (BOSSAPP-1384): Confluence, connected once for the org. Unguarded, too.
    from .docs_connections import router as docs_connections_router

    app.include_router(docs_connections_router)

    # Swarm gap routers. Every include already above stays, including factory_launch_router.
    from .gap_1241 import router as gap_1241_router
    from .gap_1242 import router as gap_1242_router
    from .gap_1243 import router as gap_1243_router
    from .gap_1244 import router as gap_1244_router
    from .gap_1245 import router as gap_1245_router
    from .gap_1246 import router as gap_1246_router
    from .gap_1248 import router as gap_1248_router
    from .gap_1249 import router as gap_1249_router
    from .gap_1250 import router as gap_1250_router
    from .gap_1251 import router as gap_1251_router
    from .gap_1252 import router as gap_1252_router
    from .gap_1253 import router as gap_1253_router
    from .gap_1254 import router as gap_1254_router
    from .gap_1255 import router as gap_1255_router
    from .gap_1256 import router as gap_1256_router
    from .gap_1257 import router as gap_1257_router
    from .gap_1258 import router as gap_1258_router
    from .gap_1259 import router as gap_1259_router
    from .gap_1261 import router as gap_1261_router
    from .gap_1262 import router as gap_1262_router
    from .gap_1263 import router as gap_1263_router
    from .gap_1264 import router as gap_1264_router
    from .gap_1265 import router as gap_1265_router
    from .gap_1266 import router as gap_1266_router
    from .gap_1268 import router as gap_1268_router
    from .gap_1269 import router as gap_1269_router
    from .gap_1270 import router as gap_1270_router
    from .gap_1271 import router as gap_1271_router
    from .gap_primary_agent import router as gap_primary_agent_router
    from .gap_roster_bulk import router as gap_roster_bulk_router
    from .gap_task_voice import router as gap_task_voice_router
    from .gap_trace_export import router as gap_trace_export_router

    app.include_router(gap_1241_router)
    app.include_router(gap_1242_router)
    app.include_router(gap_1243_router)
    app.include_router(gap_1244_router)
    app.include_router(gap_1245_router)
    app.include_router(gap_1246_router)
    app.include_router(gap_1248_router)
    app.include_router(gap_1249_router)
    app.include_router(gap_1250_router)
    app.include_router(gap_1251_router)
    app.include_router(gap_1252_router)
    app.include_router(gap_1253_router)
    app.include_router(gap_1254_router)
    app.include_router(gap_1255_router)
    app.include_router(gap_1256_router)
    app.include_router(gap_1257_router)
    app.include_router(gap_1258_router)
    app.include_router(gap_1259_router)
    app.include_router(gap_1261_router)
    app.include_router(gap_1262_router)
    app.include_router(gap_1263_router)
    app.include_router(gap_1264_router)
    app.include_router(gap_1265_router)
    app.include_router(gap_1266_router)
    app.include_router(gap_1268_router)
    app.include_router(gap_1269_router)
    app.include_router(gap_1270_router)
    app.include_router(gap_1271_router)
    app.include_router(gap_primary_agent_router)
    app.include_router(gap_roster_bulk_router)
    app.include_router(gap_task_voice_router)
    app.include_router(gap_trace_export_router)
    # Regulatory change → controls: gap analysis and remediation (Phase 3, p3-gaps).
    from .reg_change import router as reg_change_router

    app.include_router(reg_change_router)

    # Solution Packs (G1): the boss-pack.yaml install surface — install, upgrade (3-way overlay
    # merge with reported conflicts), uninstall with a retention choice (docs/packs/FORMAT.md).
    # Unguarded import: a tampered pack's refusal rules live behind it.
    from .solution_packs import router as solution_packs_router

    app.include_router(solution_packs_router)

    # PRD iteration: discuss a PRD with its author agent, redraft it, compare versions, approve
    # one version (services/prd_iteration.py).
    from .prd_iteration import router as prd_iteration_router

    app.include_router(prd_iteration_router)

    # The build conversation (stream build-chat): ask the building agent a question or give it
    # guidance while it builds; its answers land in the build's thread (services/build_conversation.py).
    from .build_conversation import router as build_conversation_router

    app.include_router(build_conversation_router)
