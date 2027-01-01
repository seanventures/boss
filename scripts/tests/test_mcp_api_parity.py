"""Operation-level MCP accounting against the mounted edition compositions."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

import yaml

ROOT = Path(__file__).resolve().parents[2]
MATRIX = ROOT / "docs/operations/mcp-api-capability-matrix.private.json"
COMMUNITY_MATRIX = ROOT / "docs/community/mcp-api-capability-matrix.json"


def test_mcp_capability_matrix_matches_both_live_openapi_compositions():
    paid_source_available = (ROOT / "apps/api/app/enterprise_extensions").is_dir()
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts/audit_mcp_api_parity.py"),
         "--check" if paid_source_available else "--check-community"],
        cwd=ROOT, capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stderr
    community = json.loads(COMMUNITY_MATRIX.read_text())
    assert community["edition"] == "community"
    assert community["operation_count"] == len(community["operations"])
    assert len({(row["method"], row["path"]) for row in community["operations"]}) == len(
        community["operations"]
    )
    if not paid_source_available:
        operations = community["operations"]
    else:
        matrix = json.loads(MATRIX.read_text())
        operations = matrix["operations"]
        assert matrix["community_operation_count"] == community["operation_count"]
        assert matrix["community_operation_count"] == sum(
            row["edition"] == "community_and_paid" for row in operations
        )
        assert matrix["enterprise_operation_count"] == len(operations)
        assert {(row["method"], row["path"]) for row in community["operations"]} == {
            (row["method"], row["path"]) for row in operations
            if row["edition"] == "community_and_paid"
        }
    assert len({(row["method"], row["path"]) for row in operations}) == len(operations)
    assert len({row["alias"] for row in operations}) == len(operations)
    for row in operations:
        if row["mcp_status"] == "excluded":
            assert row["reason"]
            assert not row["domain_scoped_direct_tool"]
        elif row["mcp_status"] == "operator_only_unavailable":
            assert row["reason"] == "trusted_operator_confirmation_unavailable"
            assert not row["domain_scoped_direct_tool"]
        elif row["mcp_status"] == "human_confirmation_gated":
            assert row["reason"] == "fresh_human_confirmation_required"
            assert row["domain_scoped_direct_tool"]
        else:
            assert row["typed_input_schema"] == (
                row["input_schema_quality"] != "loose_json_body"
            )


def test_community_curated_request_fields_are_audited_and_never_paid_only():
    overlay = json.loads((ROOT / "engine/boss_engine/mcp/curated_request_bodies.json").read_text())
    assert overlay["version"] == 1
    assert len(overlay["operations"]) == 14
    community = json.loads(COMMUNITY_MATRIX.read_text())
    rows = {(row["method"], row["path"]): row for row in community["operations"]}
    assert sum(row["mounted_input_schema_quality"] == "loose_json_body"
               for row in rows.values()) <= 84
    assert sum(row["input_schema_quality"] == "loose_json_body"
               for row in rows.values()) <= 66
    for key, body in overlay["operations"].items():
        method, path = key.split(" ", 1)
        row = rows[(method, path)]
        if row["mounted_input_schema_quality"] == "loose_json_body":
            assert row["input_schema_quality"] == "curated_json_body"
            assert row["curated_input_fields"] is True
            assert row["runtime_validated_input_schema"] is False
        else:
            assert row["input_schema_quality"] == "typed_json_body"
            assert row["curated_input_fields"] is False
            assert row["runtime_validated_input_schema"] is True
        assert body["type"] == "object" and body["additionalProperties"] is True
        assert body["properties"]
    assert not {
        "POST /v1/qa/benchmark-apps/{benchmark_id}/runs",
        "POST /v1/previews/{preview_id}/feedback",
    } & overlay["operations"].keys()
    # The private source contains the original curated field maps. The public
    # export replaces this file with the Community contract; its operation
    # inventory check above still protects the published overlay boundary.
    if (ROOT / "api/openapi.community.yaml").exists():
        private = yaml.safe_load((ROOT / "api/openapi.yaml").read_text())
        for key, body in overlay["operations"].items():
            method, path = key.split(" ", 1)
            documented = private["paths"][path][method.lower()]["requestBody"]["content"][
                "application/json"
            ]["schema"]
            if rows[(method, path)]["mounted_input_schema_quality"] == "loose_json_body":
                assert documented == body, key
            else:
                assert "$ref" in documented, key


def test_operator_boundary_preserves_human_and_api_policy_gates():
    community = json.loads(COMMUNITY_MATRIX.read_text())
    rows = {(row["method"], row["path"]): row for row in community["operations"]}
    allowed = {
        ("DELETE", "/v1/tasks/{task_id}"),
        ("POST", "/v1/workflow-runs/{run_id}/migrations/rollback"),
    }
    for key in allowed:
        row = rows[key]
        assert row["mcp_status"] == "api_policy_gated"
        assert row["typed_input_schema"] is True
    for key in {
        ("POST", "/v1/members"),
        ("DELETE", "/v1/meeting-roles/{role_key}"),
        ("DELETE", "/v1/console/v2/org/{agent_id}"),
        ("POST", "/v1/improvement-programs/trials/{trial_id}/promote"),
        ("POST", "/v1/decisions/{decision_id}/reject"),
        ("POST", "/v1/decisions/{decision_id}/revise"),
        ("POST", "/v1/decisions/{decision_id}/delegate"),
        ("POST", "/v1/decisions/{decision_id}/execute"),
        ("POST", "/v1/changesets/{changeset_id}/approve"),
        ("POST", "/v1/github/merge-authorizations/{authorization_id}/authorize"),
        ("POST", "/v1/github/resolution-plans/{plan_id}/approve"),
        ("POST", "/v1/decisions/{decision_id}/approve"),
        ("POST", "/v1/decisions/{decision_id}/settle"),
        ("POST", "/v1/previews/{preview_id}/approve"),
        ("POST", "/v1/console/v2/autonomy"),
        ("POST", "/v1/console/v2/autonomy/apply"),
    }:
        assert rows[key]["mcp_status"] == "human_confirmation_gated"
    assert rows[("POST", "/v1/delivery/deploy")]["mcp_status"] == (
        "human_confirmation_gated"
    )
    assert rows[("POST", "/v1/activity/retention/prune")]["mcp_status"] == "excluded"
    assert rows[("POST", "/v1/platform-standards/apply")]["mcp_status"] == (
        "api_policy_gated"
    )
    # Counts of the matrix regenerated 2026-10-22 (it had been stale since well before rc10.9:
    # 992 of 1,622 operations). +7 confirmation-gated are main's agent and role-skill routes.
    # The 68 operator-only are DELETEs and revoke/rotate/promote/reject tails: 65 from main, and
    # from the knowledge graph POST facts/{id}/promote and /reject (a person's step-up) and
    # DELETE /v1/setup/embedding-model, kept out of MCP on purpose. +1 confirmation-gated is
    # POST /v1/projects: held for a non-human caller like POST /v1/orgs, a person confirms it.
    # +1 is POST /v1/decisions/{id}/settle: the same human step-up as approve.
    # +5 (AP-P1a) are the boss.agent/v1 roster writes — POST /v1/agent-specs, .../import,
    # PUT /v1/agents/{role_key}/spec, .../versions/{version}/publish and .../spec/rollback —
    # held for a non-human caller like POST/PATCH /v1/agents (ROSTER_AUTHORITY_WRITES).
    assert rows[("POST", "/v1/projects")]["mcp_status"] == "human_confirmation_gated"
    assert rows[("PUT", "/v1/agents/{role_key}/spec")]["mcp_status"] == "human_confirmation_gated"
    assert sum(row["mcp_status"] == "human_confirmation_gated"
               for row in community["operations"]) == 78
    # +3 operator-only: Rules review's approve / edit / reject (BOSSAPP-768), a person's step-up.
    for action in ("approve", "edit", "reject"):
        assert rows[("POST", f"/v1/knowledge/view/rules/{{rule_id}}/{action}")]["mcp_status"] == (
            "operator_only_unavailable")
    # +1 operator-only: DELETE /v1/setup/sign-in/{sign_in_id} (cancel an in-container
    # subscription sign-in, BOSSAPP-769); starting and polling one stay api_policy_gated.
    assert rows[("DELETE", "/v1/setup/sign-in/{sign_in_id}")]["mcp_status"] == (
        "operator_only_unavailable")
    # +8 operator-only (the 2026-11-08 regeneration's person's acts, without the worker
    # push): Delete project, merging a local change set (BOSSAPP-919: Merge is a person's
    # approval), decide/apply, a design revise, a roadmap reject, removing an external
    # agent, revoking an approval delegation and rotating demo logins.
    for key in (("POST", "/v1/projects/{project_id}/delete"),
                ("POST", "/v1/projects/{project_id}/local-changes/{number}/merge")):
        assert rows[key]["mcp_status"] == "operator_only_unavailable"
    # Pushing work that waited for GitHub is the worker's leased job (BOSSAPP-922), not a
    # person's act. Held as execute, the API answered that worker 409.
    push_pending = rows[("POST", "/v1/repos/push-pending/execute")]
    assert push_pending["mcp_status"] == "excluded"
    assert push_pending["reason"] == "push_pending_worker_lease_protocol"
    # +1 operator-only: POST /v1/chat/links/{link_id}/revoke (BOSSAPP-834: a person revokes
    # their own chat link). main was already at 81 when this landed (an unrecorded +1).
    assert rows[("POST", "/v1/chat/links/{link_id}/revoke")]["mcp_status"] == (
        "operator_only_unavailable")
    # +5 operator-only: main's p1 merges (#61-#66) left the matrix stale; regenerated with
    # BOSSAPP-819 it holds their DELETE/remove tails: DELETE /v1/environments/{id}, DELETE
    # /v1/skill-definitions/{key}/tests/cases/{id}, DELETE /v1/work-items/{id} and the work
    # item's labels/remove and relations/remove. (/v1/tool-calls* are reads: api_policy_gated.)
    # +2 (BOSSAPP-880/883): DELETE a work item's watchdog and DELETE a status card, DELETE
    # tails like the work item's own.
    for key in (("DELETE", "/v1/environments/{environment_id}"),
                ("DELETE", "/v1/work-items/{work_item_id}"),
                ("DELETE", "/v1/work-items/{work_item_id}/watchdogs/{watchdog_id}"),
                ("DELETE", "/v1/status-cards/{card_id}")):
        assert rows[key]["mcp_status"] == "operator_only_unavailable"
    # +2 (BOSSAPP-1572, d0dbb0b16, merged without regenerating): a person approves or rejects a
    # BOSS-designed workflow into the library; an agent never approves its own design.
    for action in ("approve", "reject"):
        assert rows[("POST", f"/v1/workflow-designs/{{draft_id}}/{action}")]["mcp_status"] == (
            "operator_only_unavailable")
    assert sum(row["mcp_status"] == "operator_only_unavailable"
               for row in community["operations"]) == 145  # +4 (Phase 3 mapping): DELETE /v1/regulatory/controls/{control_id}, POST /v1/regulatory/mappings (a person maps by hand), and .../mappings/{mapping_id}/confirm and /reject (a person signs a control mapping off or refuses it); +1 (v1.5.3 security review, 7a9311018): POST /v1/mcp/servers/{server_id}/auto-review/revert (a person undoes an annotation auto-review; merged without updating this count); +1 (BOSSAPP-1676): DELETE /v1/vigil/sources/{source_id} (a person removes a metric source from Operation Vigil); +2 (BOSSAPP-1675): DELETE /v1/vigil/regions/{key} and DELETE /v1/vigil/groups/{name} (a person removes a region or a region group from Operation Vigil's catalogue); +1 (BOSSAPP-1564): DELETE /v1/agents/{role_key}/template (a person unlinks an agent's template; remembered so BOSS never re-links it); +4 merged to main without regenerating (read from the matrix regenerated with BOSSAPP-1522, 2026-11-29): DELETE /v1/metatron/grants/{grant_id}, POST /v1/auth/revoke, POST /v1/learned-skills/{decision_id}/approve, POST /v1/self-improvement/proposals/{proposal_id}/rollback; +1 (BOSSAPP-1519): POST /v1/delivery-workflows/runs/bulk/purge (a person purges runs by filter; read from the regenerated matrix, 2026-11-28); +8 added since 2026-11-14 (DELETE /v1/docs-connections, POST /v1/element-select/apply, DELETE /v1/projects/{project_id}/residency-pins/{app_key}, POST /v1/projects/{project_id}/task-copies/{copy_id}/apply, POST /v1/projects/{project_id}/visitor-snapshots/{snapshot_id}/approve, POST /v1/prompts/{prompt_id}/promote, DELETE /v1/security/siem, DELETE /v1/trace-export/destination) +1 earlier unrecorded route (121 -> 129); +3 (P8b-10/9/11, BOSSAPP-1077/1076, merged without regenerating; read from the matrix regenerated by P8b-5, 2026-11-14): DELETE /v1/vips/{vip}/members/{replica_id}, POST /v1/fleet/directors/{director_id}/retire and POST /v1/fleet/agent-certs/{serial}/revoke (an operator withdraws a VIP member, retires a director, revokes an agent certificate); +1 (P9a-2, BOSSAPP-1094): DELETE /v1/intake/connections/{connection_id}/sso-attestation (an identity-provider admin withdraws an SSO attestation; read from the regenerated matrix, 2026-11-14); +1 (P9a, BOSSAPP-1093): DELETE /v1/intake/connections/{connection_id} (a person disconnects an event source; read from the regenerated matrix, 2026-11-14); +2 (P8a, BOSSAPP-1063): POST /v1/fleet/hosts/{agent_host_id}/revoke and DELETE /v1/fleet/join-tokens/{token_id} (a person revokes an agent host or an unused join token; read from the regenerated matrix, 2026-11-14); +3 (AP-P3, BOSSAPP-1054): DELETE /v1/agent-triggers/{trigger_id}, POST /v1/agents/{role_key}/promote and /rollback (a person moves a live agent version or removes what starts it); +1 (BOSSAPP-1047 B1, PR #90): DELETE /v1/ticket-systems/{connection_id} (a person disconnects a ticket system); +1 (BOSSAPP-1047 B2, PR #89): DELETE /v1/ticket-systems/{connection_id}/oauth/me (a person disconnects their own ticket-system account; both read from the regenerated matrix after merging B1 into B2, 2026-11-13); +1: DELETE /v1/decision-examples/{id} (BOSSAPP-893, a person drops an example); +1: POST .../signing-keys/{kid}/revoke (BOSSAPP-859, a person revokes an agent key); +8: the P0-P2 Paperclip wave (PRs #68-#74) — tool-policy writes, MCP credential/template/gateway writes, extensions install, org-chain takeover; +3: w4 ops set 1 (BOSSAPP-886/887/890) — the DELETEs of a pool account, an LLM gateway and a skill-access rule; +5 the w4 governance set: DELETE /v1/instance/admins/{id} (872), DELETE /v1/budget-policies/scoped/{id} (863), and 862's person-only OAuth acts (approve a device code, revoke a token, revoke a connected app); +2 work UX set 2 (BOSSAPP-880/882 DELETEs); +1 (BOSSAPP-1042a): DELETE /v1/subscription-pools/{pool_id} (an empty pool; read from the regenerated matrix, 2026-11-13)
