"""Document common console request bodies at the mounted API boundary.

These handlers historically accept dictionaries and enforce their business rules
inside the service.  Keep every field optional and preserve extension keys so
adding OpenAPI field types does not move those rules or drop existing inputs.
"""

from __future__ import annotations

import difflib
from typing import Any, ClassVar

from pydantic import BaseModel, ConfigDict, Field, SkipValidation, model_validator


class OpenRequestBody(BaseModel):
    model_config = ConfigDict(extra="allow")

    def payload(self) -> dict[str, Any]:
        return self.model_dump(by_alias=True, exclude_unset=True, warnings=False)


class StrictRequestBody(OpenRequestBody):
    """A body whose unknown fields are REFUSED, naming the field the caller meant (422).

    G28 (marquee-retail 2026-12-27): `POST /v1/code-tasks/{id}/retry` took a free dict and read
    `fix_note`; a caller's `note` was silently ignored on two retries (crun_75eba294,
    crun_37d160e3), so the operator's fix never reached the build. A guidance field that is
    misspelt is a dropped instruction, so these bodies refuse it out loud."""

    model_config = ConfigDict(extra="forbid")
    #: A field callers send by mistake -> the field this endpoint takes.
    FIELD_HINTS: ClassVar[dict[str, str]] = {}

    @model_validator(mode="before")
    @classmethod
    def _refuse_unknown_fields(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        known: set[str] = set()
        for name, field in cls.model_fields.items():
            known.add(name)
            if field.alias:
                known.add(field.alias)
        unknown = [str(k) for k in data if k not in known]
        if unknown:
            raise ValueError("; ".join(unknown_field_words(cls, k, known) for k in unknown))
        return data


def unknown_field_words(cls: type, key: str, known: set[str]) -> str:
    """"unknown field 'note': this endpoint takes 'fix_note'" — the expected name, always."""
    meant = getattr(cls, "FIELD_HINTS", {}).get(key)
    if not meant:
        close = difflib.get_close_matches(key, sorted(known), n=1, cutoff=0.6)
        meant = close[0] if close else None
    if meant:
        return f"unknown field '{key}': this endpoint takes '{meant}' (nothing was done)"
    return (f"unknown field '{key}': this endpoint takes only "
            + ", ".join(f"'{k}'" for k in sorted(known)) + " (nothing was done)")


class ProjectBody(OpenRequestBody):
    model_config = ConfigDict(json_schema_extra={"required": ["project_id"]})

    project_id: str | None = None
    actor: str | None = None


class CodeTaskStartBody(ProjectBody):
    model_config = ConfigDict(json_schema_extra={"required": ["project_id"]})

    task_id: str | None = None
    title: str | None = None
    instructions: str | None = None
    acceptance_criteria: list[str] | None = None
    test_commands: list[str] | None = None
    owner: str | None = None
    repo: str | None = None
    base_branch: str | None = None
    workflow_version_id: str | None = None
    finalize_ctx: dict[str, Any] | None = None
    profile: str | None = None
    risk_tier: int | None = None
    model_configuration: dict[str, Any] | None = Field(default=None, alias="model_config")
    open_pr: bool | None = None
    repair_retries: int | None = None
    review_panel_size: int | None = None
    simulated: bool | None = None
    official: bool | None = None
    #: Run the task AS this agent: its held MCP servers reach the coding harness.
    role_key: str | None = None


class CodeTaskFollowUpBody(OpenRequestBody):
    model_config = ConfigDict(json_schema_extra={"required": ["instructions"]})

    instructions: str | None = None
    title: str | None = None
    profile: str | None = None
    actor: str | None = None
    engine: str | None = None
    review_panel_size: int | None = None
    #: Contract item ids (AC-n) this change replaces — a picker's, checked as the person's.
    replaces: list[str] | None = None


class CodeTaskSteerBody(StrictRequestBody):
    model_config = ConfigDict(extra="forbid", json_schema_extra={"required": ["guidance", "actor"]})
    FIELD_HINTS: ClassVar[dict[str, str]] = {
        "message": "guidance", "note": "guidance", "fix_note": "guidance", "text": "guidance",
        "steer": "guidance", "instructions": "guidance"}

    guidance: str | None = None
    actor: str | None = None


class CodeTaskRetryBody(StrictRequestBody):
    """POST /v1/code-tasks/{id}/retry. `continue_as_new` continues a lineage that reached its
    retry ceiling as a new build on the same branch, its history carried over."""

    model_config = ConfigDict(extra="forbid", json_schema_extra={"required": ["actor"]})
    FIELD_HINTS: ClassVar[dict[str, str]] = {
        "note": "fix_note", "guidance": "fix_note", "message": "fix_note", "steer": "fix_note",
        "instructions": "fix_note", "fixnote": "fix_note", "ceiling": "attempt_ceiling",
        "continue": "continue_as_new"}

    actor: str | None = None
    fix_note: str | None = None
    profile: str | None = None
    repair_retries: int | None = None
    attempt_ceiling: int | None = None
    continue_as_new: bool | None = None


class CodeTaskFeedbackBody(OpenRequestBody):
    model_config = ConfigDict(json_schema_extra={"required": ["message"]})

    message: str | None = None
    expected: str | None = None
    anchor: str | None = None
    severity: str | None = None
    selected_element: str | None = None
    screenshot_url: str | None = None
    #: The path the person chose (a workflow version), and the profile the change runs on
    #: (lean | balanced | strict; empty = the lineage's own, AR-22).
    workflow_version_id: str | None = None
    profile: str | None = None


class PrdDecomposeBody(ProjectBody):
    model_config = ConfigDict(json_schema_extra={"required": ["project_id"]})

    prd: str | None = None
    directive: str | None = None
    owner: str | None = None
    repo: str | None = None
    base_branch: str | None = None
    task_id: str | None = None
    profile: str | None = None
    risk_tier: int | None = None
    max_tasks: int | None = None
    plan_only: bool | None = None


class WebAppBuildBody(ProjectBody):
    model_config = ConfigDict(json_schema_extra={"required": ["project_id"]})

    directive: str | None = None
    prd: str | None = None
    owner: str | None = None
    repo: str | None = None
    task_id: str | None = None
    review: bool | None = None


class WorkflowCreateBody(ProjectBody):
    model_config = ConfigDict(json_schema_extra={"required": ["project_id", "name"]})

    name: str | None = None
    description: str | None = None


class WorkflowForkBody(ProjectBody):
    model_config = ConfigDict(json_schema_extra={"required": ["project_id", "workflow_key"]})

    workflow_key: str | None = None
    new_key: str | None = None
    new_name: str | None = None


class WorkflowSaveBody(ProjectBody):
    model_config = ConfigDict(
        json_schema_extra={"required": ["project_id", "definition_id", "spec"]}
    )

    definition_id: str | None = None
    spec: dict[str, Any] | None = None


class WorkflowApplyBody(ProjectBody):
    model_config = ConfigDict(
        json_schema_extra={"required": ["project_id", "workflow_key", "work_class"]}
    )

    workflow_key: str | None = None
    work_class: str | None = None
    priority: int | None = None


class WorkflowStartBody(ProjectBody):
    model_config = ConfigDict(json_schema_extra={"required": ["project_id"]})

    workflow_key: str | None = None
    work_class: str | None = None
    input: dict[str, Any] | None = None
    #: Integrity of a displayed work agreement, never permission or financial authority.
    agreement_content_hash: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    agreement_binding_token: str | None = Field(default=None, max_length=200,
                                               pattern=r"^\d+\.[0-9a-f]{64}\.[0-9a-f]{32}\.[0-9a-f]{64}$")
    from_run: str | None = None
    from_discovery: str | None = None
    dedupe_key: str | None = None
    sample: bool | None = None
    #: Try it on the API partner onboarding sample (BOSSAPP-1592): the shipped partner file
    #: attached as the run's input (services/sample_projects.try_input).
    sample_input: str | None = Field(default=None, pattern=r"^partner-(bad|corrected|unsafe)$")
    #: Readiness keys the operator was shown missing and chose to start without — "I will add
    #: the deployment host before the release". Anything missing that is not named still
    #: refuses (see workflow_readiness.refuse_unless_ready).
    start_anyway: list[str] | None = None
    #: "Run this again": the run this one repeats. What the operator accepted starting that run
    #: without carries over; anything newly missing still refuses.
    rerun_of: str | None = None
    #: "Stop and run again": the live run this one replaces. Checked FIRST, then stopped, then
    #: started — one transaction — so a refused re-run leaves the original running. The
    #: console stopped first and started second, and a refused start left no run at all.
    replaces_run: str | None = None
    #: Start a building workflow whose brief asks for a stack BOSS cannot build (services.stacks)
    #: anyway: the refusal `stack_unsupported` was shown and the person chose to go on.
    allow_unsupported_stack: bool | None = None
    #: THE PRE-CHECK'S CHOICES (services.workflow_precheck.gate_start). `accept`: will_fail
    #: checks the operator was shown and starts anyway (`<step>:<check>` or a check id);
    #: `skip_steps`: steps to skip, each `{step_id, reason}` or a step id — never a gate that
    #: protects a deploy. Both are recorded on the run with the actor and `precheck_reason`.
    accept: list[str] | None = None
    skip_steps: list[Any] | None = None
    precheck_reason: str | None = None
    #: key=value labels for the run (services/run_tags.py): searched by the runs list, the bulk
    #: actions and `boss runs`. Bounded: 32 tags, keys [a-z][a-z0-9_.:-]* up to 64, values 256.
    tags: dict[str, Any] | None = None


class WorkflowScheduleBody(ProjectBody):
    model_config = ConfigDict(
        json_schema_extra={"required": ["project_id", "workflow_key", "name", "cadence"]}
    )

    workflow_key: str | None = None
    name: str | None = None
    cadence: str | None = None
    minute: int | None = None
    hour: int | None = None
    weekday: int | None = None
    timezone: str | None = None
    input: dict[str, Any] | None = None
    enabled: bool | None = None
    # Present only when the caller is replacing the inputs of a schedule that already
    # exists. Absent means create. The same body stays one operation, so the mounted
    # count does not grow for an edit of values the create call already accepted.
    schedule_id: str | None = None
    #: Readiness keys this schedule may start without — the unattended form of Start anyway.
    #: Omitted on an edit, the stored choice stays.
    start_anyway: list[str] | None = None
    #: BOSSAPP-877 routines: a five-field cron (cadence "cron"), what a firing does while the
    #: last run is still going, how missed firings are caught up, and the activity gate.
    #: Omitted on an edit, each stays as stored.
    cron_expr: str | None = None
    concurrency_policy: str | None = None
    catch_up: str | None = None
    catch_up_max: int | None = None
    activity_gate: dict[str, Any] | None = None


class WorkflowScheduleEnabledBody(ProjectBody):
    model_config = ConfigDict(json_schema_extra={"required": ["project_id"]})

    enabled: bool | None = None


class WorkflowRetryStepBody(ProjectBody):
    model_config = ConfigDict(json_schema_extra={"required": ["project_id", "step_id"]})

    step_id: str | None = None
    #: "Retry with a note": what should change this time. Handed verbatim to a retried build.
    note: str | None = Field(default=None, max_length=4000)


class WorkflowSkipStepBody(ProjectBody):
    model_config = ConfigDict(
        json_schema_extra={"required": ["project_id", "step_id", "reason"]}
    )

    step_id: str | None = None
    # Required, because "why did this run go on without research?" must be answerable from the
    # run's record rather than from somebody's memory.
    reason: str | None = None


class WorkflowRecheckBody(ProjectBody):
    model_config = ConfigDict(json_schema_extra={"required": ["project_id"]})

    requeue: bool | None = None


class WorkflowRunInputBody(ProjectBody):
    model_config = ConfigDict(json_schema_extra={"required": ["project_id", "values"]})

    values: dict[str, Any] | None = None


class WorkflowDeployTargetBody(ProjectBody):
    model_config = ConfigDict(json_schema_extra={"required": ["project_id", "host_id"]})

    host_id: str | None = None
    environment: str | None = None


class WorkflowCustomStepBody(ProjectBody):
    model_config = ConfigDict(
        json_schema_extra={"required": ["project_id", "label", "binding_kind"]}
    )

    label: str | None = None
    summary: str | None = None
    binding_kind: str | None = None
    skill_id: str | None = None
    mcp_server_id: str | None = None
    mcp_tool_name: str | None = None
    inputs: Any = None
    knowledge: str | None = None
    produces: Any = None
    step_key: str | None = None


class WorkflowCustomStepUpdateBody(ProjectBody):
    model_config = ConfigDict(json_schema_extra={"required": ["project_id"]})

    label: str | None = None
    summary: str | None = None
    binding_kind: str | None = None
    skill_id: str | None = None
    mcp_server_id: str | None = None
    mcp_tool_name: str | None = None
    inputs: Any = None
    knowledge: str | None = None
    produces: Any = None


class ProjectAgentsBody(OpenRequestBody):
    app: str | None = None
    app_name: str | None = None
    actor: str | None = None
    action: str | None = None
    role_key: str | None = None
    role_keys: list[str] | None = None


class RoleSkillBody(ProjectBody):
    model_config = ConfigDict(
        json_schema_extra={"required": ["project_id", "role_key", "skill_id"]}
    )

    role_key: str | None = None
    skill_id: str | None = None


class OpenProjectBody(OpenRequestBody):
    """Document project fields without changing handlers' input coercion."""

    model_config = ConfigDict(json_schema_extra={"required": ["project_id"]})

    project_id: SkipValidation[str | None] = None
    actor: SkipValidation[str | None] = None


class OrgOnboardBody(OpenRequestBody):
    model_config = ConfigDict(json_schema_extra={"required": ["name"]})

    name: SkipValidation[str | None] = None


class ProjectCreateBody(OpenRequestBody):
    """POST /v1/projects. The handler checks the fields (bootstrap.create_project) and says
    what to fix; the slug, when given, is kebab-case and becomes the project's id."""
    model_config = ConfigDict(json_schema_extra={"required": ["name"]})

    name: str | None = None
    slug: str | None = None
    description: str | None = None
    #: `app` (default: it builds apps) or `knowledge_graph` (a knowledge graph for an existing
    #: codebase). Checked by bootstrap.project_type_for, which names the types on a bad one.
    project_type: str | None = None
    #: Try a sample: find the live project in this org with this key, or create it and stamp it.
    #: One Hello World (`hello-world`) per organization, across sheets and sessions.
    sample_key: str | None = None


class DeploymentTargetCreateBody(OpenProjectBody):
    model_config = ConfigDict(json_schema_extra={"required": [
        "project_id", "app_name", "repo", "environment", "target_kind", "target_ref", "actor"
    ]})

    id: SkipValidation[str | None] = None
    app_name: SkipValidation[str | None] = None
    repo: SkipValidation[str | None] = None
    environment: SkipValidation[str | None] = None
    target_kind: SkipValidation[str | None] = None
    target_ref: SkipValidation[str | None] = None
    app_port: SkipValidation[int | str | None] = None
    app_entry: SkipValidation[str | None] = None
    repo_owner: SkipValidation[str | None] = None
    publishable_ports: SkipValidation[str | int | list[int] | None] = None
    domains: SkipValidation[list[str] | None] = None
    secret_refs: SkipValidation[list[Any] | None] = None
    health_checks: SkipValidation[list[dict[str, Any]] | None] = None
    scheme: SkipValidation[str | None] = None
    status: SkipValidation[str | None] = None
    # With host_id, target_ref is derived from the host and may be omitted.
    host_id: SkipValidation[str | None] = None


class ConfigTargetCreateBody(OpenRequestBody):
    """Where a system's CONFIGURATION deploys: a config directory, its reload and health URL
    (config_deploy.create_config_target). The project is the path's."""

    model_config = ConfigDict(json_schema_extra={"required": ["app_name", "directory", "health_url"]})

    actor: SkipValidation[str | None] = None
    app_name: SkipValidation[str | None] = None
    environment: SkipValidation[str | None] = None
    directory: SkipValidation[str | None] = None
    host_id: SkipValidation[str | None] = None
    reload_command: SkipValidation[str | None] = None
    reload_url: SkipValidation[str | None] = None
    health_url: SkipValidation[str | None] = None
    health_expected_status: SkipValidation[int | str | None] = None


class DeploymentTargetUpdateBody(OpenRequestBody):
    model_config = ConfigDict(json_schema_extra={"required": ["actor"]})

    actor: SkipValidation[str | None] = None
    target_ref: SkipValidation[str | None] = None
    status: SkipValidation[str | None] = None
    environment: SkipValidation[str | None] = None
    app_name: SkipValidation[str | None] = None
    domains: SkipValidation[list[str] | None] = None
    health_checks: SkipValidation[list[dict[str, Any]] | None] = None
    secret_refs: SkipValidation[list[Any] | None] = None
    required_resources: SkipValidation[list[dict[str, Any]] | None] = None
    app_port: SkipValidation[int | str | None] = None
    app_entry: SkipValidation[str | None] = None
    repo_owner: SkipValidation[str | None] = None
    publishable_ports: SkipValidation[str | int | list[int] | None] = None


class DeploymentTargetTeardownBody(OpenRequestBody):
    model_config = ConfigDict(json_schema_extra={"required": ["actor"]})

    actor: SkipValidation[str | None] = None
    stop_only: SkipValidation[bool | None] = None
    confirm: SkipValidation[str | None] = None
    include_data: SkipValidation[bool | None] = None


class DeploymentTargetRemoveBody(OpenRequestBody):
    model_config = ConfigDict(json_schema_extra={"required": ["actor"]})

    actor: SkipValidation[str | None] = None
    delete_data: SkipValidation[bool | None] = None
    reason: SkipValidation[str | None] = None


class DeploymentTargetPurgeBody(OpenRequestBody):
    model_config = ConfigDict(json_schema_extra={"required": ["actor", "confirm"]})

    actor: SkipValidation[str | None] = None
    confirm: SkipValidation[str | None] = None


class SecretPutBody(OpenProjectBody):
    model_config = ConfigDict(json_schema_extra={"required": ["project_id", "name", "value"]})

    name: SkipValidation[str | None] = None
    value: SkipValidation[str | None] = Field(default=None, json_schema_extra={"writeOnly": True})
    secret_kind: SkipValidation[str | None] = None
    backend: SkipValidation[str | None] = None
    scope_type: SkipValidation[str | None] = None
    scope_id: SkipValidation[str | None] = None
    http_auth: SkipValidation[bool | None] = None
    #: The one server (http(s) URL) a secret used as an HTTP auth header is sent to.
    http_auth_origin: SkipValidation[str | None] = None


class SecretProposalStoreBody(OpenRequestBody):
    """BOSSAPP-871: the value a PERSON typed on an agent's proposed-secret card. Write only."""
    model_config = ConfigDict(json_schema_extra={"required": ["value"]})

    value: SkipValidation[str | None] = Field(default=None, json_schema_extra={"writeOnly": True})
    note: SkipValidation[str | None] = None
    actor: SkipValidation[str | None] = None


class SecretKeypairBody(OpenProjectBody):
    model_config = ConfigDict(json_schema_extra={"required": ["project_id", "name"]})

    name: SkipValidation[str | None] = None
    algorithm: SkipValidation[str | None] = None
    backend: SkipValidation[str | None] = None
    scope_type: SkipValidation[str | None] = None
    scope_id: SkipValidation[str | None] = None
    comment: SkipValidation[str | None] = None


class TargetSecretBindBody(OpenProjectBody):
    model_config = ConfigDict(json_schema_extra={
        "required": ["project_id", "name", "secret_ref_id"]
    })

    name: SkipValidation[str | None] = None
    secret_ref_id: SkipValidation[str | None] = None


class ObservabilityStackDeployBody(OpenProjectBody):
    model_config = ConfigDict(json_schema_extra={
        "required": ["project_id", "host_target_id"]
    })

    host_target_id: SkipValidation[str | None] = None
    ports: SkipValidation[dict[str, Any] | None] = None


class ManualDeployBody(OpenRequestBody):
    model_config = ConfigDict(json_schema_extra={"required": ["target_id", "actor"]})

    target_id: SkipValidation[str | None] = None
    actor: SkipValidation[str | None] = None
    code_task_run_id: SkipValidation[str | None] = None
    ref: SkipValidation[str | None] = None
    commit_ref: SkipValidation[str | None] = None
    expected_cost_usd_micros: SkipValidation[int | str | None] = None
    reservation_id: SkipValidation[str | None] = None
    plan_only: SkipValidation[bool | None] = None
    wait: SkipValidation[bool | None] = None


class DeploymentHostUpdateBody(OpenRequestBody):
    model_config = ConfigDict(json_schema_extra={"required": ["actor"]})

    actor: SkipValidation[str | None] = None
    address: SkipValidation[str | None] = None
    ssh_user: SkipValidation[str | None] = None
    ssh_port: SkipValidation[int | str | None] = None
    arch: SkipValidation[str | None] = None
    notes: SkipValidation[str | None] = None
    admin_identity_file: SkipValidation[str | None] = None
    max_apps: SkipValidation[int | None] = None


class DeploymentHostRegisterBody(OpenProjectBody):
    model_config = ConfigDict(json_schema_extra={
        "required": ["project_id", "name", "address", "actor"]
    })

    name: SkipValidation[str | None] = None
    address: SkipValidation[str | None] = None
    ssh_user: SkipValidation[str | None] = None
    ssh_port: SkipValidation[int | str | None] = None
    arch: SkipValidation[str | None] = None
    labels: SkipValidation[dict[str, Any] | None] = None
    port_min: SkipValidation[int | str | None] = None
    port_max: SkipValidation[int | str | None] = None
    max_apps: SkipValidation[int | None] = None
    notes: SkipValidation[str | None] = None
    admin_identity_file: SkipValidation[str | None] = None


class DeploymentHostAdoptKeyBody(OpenRequestBody):
    model_config = ConfigDict(json_schema_extra={"required": ["actor", "private_key"]})

    actor: SkipValidation[str | None] = None
    private_key: SkipValidation[str | None] = Field(default=None, json_schema_extra={"writeOnly": True})
    backend: SkipValidation[str | None] = None


class DeploymentHostAttachBody(OpenRequestBody):
    model_config = ConfigDict(json_schema_extra={"required": ["target_id", "actor"]})

    target_id: SkipValidation[str | None] = None
    actor: SkipValidation[str | None] = None


class DeploymentHostBackfillBody(OpenProjectBody):
    model_config = ConfigDict(json_schema_extra={"required": ["project_id", "actor"]})


class AutoDeployBody(OpenRequestBody):
    model_config = ConfigDict(json_schema_extra={"required": ["actor"]})

    actor: SkipValidation[str | None] = None
    auto_deploy: SkipValidation[bool | None] = None
    paused: SkipValidation[bool | None] = None


class DeploymentPromoteBody(OpenRequestBody):
    model_config = ConfigDict(json_schema_extra={"required": ["actor"]})

    actor: SkipValidation[str | None] = None
    note: SkipValidation[str | None] = None


class FirstDeployBody(OpenProjectBody):
    model_config = ConfigDict(json_schema_extra={
        "required": ["project_id", "run_id", "actor"]
    })

    run_id: SkipValidation[str | None] = None
    environment: SkipValidation[str | None] = None
    target_id: SkipValidation[str | None] = None
    expected_cost_usd_micros: SkipValidation[int | str | None] = None
    reservation_id: SkipValidation[str | None] = None


class DecisionModelKeyBody(OpenProjectBody):
    model_config = ConfigDict(json_schema_extra={"required": ["project_id"]})

    api_key: SkipValidation[str | None] = Field(default=None, json_schema_extra={"writeOnly": True})
    accept_database_fallback: SkipValidation[bool | None] = None


class EmbeddingModelBody(OpenProjectBody):
    """Setup › Embedding model, the org's (knowledge/embedding_slot.py). The key
    is write-only. `url` is one pasted URL (for Azure the whole Target URI); the dimension is
    learned from the check unless one is given."""

    model_config = ConfigDict(json_schema_extra={"required": ["project_id", "provider"]})

    provider: SkipValidation[str | None] = None
    url: SkipValidation[str | None] = None
    model: SkipValidation[str | None] = None
    dimension: SkipValidation[int | str | None] = None
    base_url: SkipValidation[str | None] = None
    endpoint: SkipValidation[str | None] = None
    deployment: SkipValidation[str | None] = None
    api_version: SkipValidation[str | None] = None
    api_key: SkipValidation[str | None] = Field(default=None, json_schema_extra={"writeOnly": True})
    accept_database_fallback: SkipValidation[bool | None] = None


class ProviderUsageIngestBody(OpenProjectBody):
    model_config = ConfigDict(json_schema_extra={
        "required": ["project_id", "provider", "operation"]
    })

    provider: SkipValidation[str | None] = None
    operation: SkipValidation[str | None] = None
    category: SkipValidation[str | None] = None
    quantity: SkipValidation[float | str | None] = None
    unit: SkipValidation[str | None] = None
    provider_account_id: SkipValidation[str | None] = None
    cost_usd_micros: SkipValidation[int | str | None] = None
    resource_ref: SkipValidation[str | None] = None
    worker_instance_id: SkipValidation[str | None] = None
    receipt_id: SkipValidation[str | None] = None
    source: SkipValidation[str | None] = None
    metadata: SkipValidation[dict[str, Any] | None] = None


class ProviderUsageSyncBody(OpenProjectBody):
    model_config = ConfigDict(json_schema_extra={
        "required": ["project_id", "provider_account_id"]
    })

    provider_account_id: SkipValidation[str | None] = None


class ProjectSettingBody(OpenProjectBody):
    model_config = ConfigDict(json_schema_extra={"required": ["project_id"]})

    value: SkipValidation[str | int | None] = None
    #: A model knob (org_models.MODEL_KNOBS): 'org' (the default — every project of the org) or
    #: 'project' (pin this project only; clearing with 'project' removes only the pin).
    scope: SkipValidation[str | None] = None


# Remaining Community operations retain their handler validation and pass-through inputs.

class ResumeAgentRunBody(OpenRequestBody):
    model_config = ConfigDict(json_schema_extra={"required": ['worker_id', 'job_id', 'lease_token']})

    worker_id: SkipValidation[str | None] = None
    job_id: SkipValidation[str | None] = None
    lease_token: SkipValidation[str | None] = Field(default=None, json_schema_extra={"writeOnly": True})

class PlaneSyncBody(OpenRequestBody):
    model_config = ConfigDict(json_schema_extra={"required": ['run_id', 'event']})

    run_id: SkipValidation[str | None] = None
    event: SkipValidation[str | None] = None
    actor: SkipValidation[str | None] = None

class MeetingRoleUpsertBody(OpenRequestBody):
    model_config = ConfigDict(json_schema_extra={"required": ['project_id', 'title', 'lens']})

    project_id: SkipValidation[str | None] = None
    actor: SkipValidation[str | None] = None
    title: SkipValidation[str | None] = None
    lens: SkipValidation[str | None] = None
    key: SkipValidation[str | None] = None
    risk_tier: SkipValidation[int | None] = None
    is_default: SkipValidation[bool | None] = None
    enabled: SkipValidation[bool | None] = None

class MeetingStepBody(OpenRequestBody):
    model_config = ConfigDict(json_schema_extra={"required": ['run_id']})

    run_id: SkipValidation[str | None] = None
    actor: SkipValidation[str | None] = None

class BenchmarkAppLaunchBody(OpenRequestBody):
    model_config = ConfigDict(json_schema_extra={"required": ['project_id']})

    project_id: SkipValidation[str | None] = None
    actor: SkipValidation[str | None] = None
    simulated: SkipValidation[bool | None] = None
    official: SkipValidation[bool | None] = None
    engine: SkipValidation[str | None] = None
    route: SkipValidation[str | None] = None
    open_pr: SkipValidation[bool | None] = None
    force: SkipValidation[bool | None] = None
    task_id: SkipValidation[str | None] = None
    owner: SkipValidation[str | None] = None
    repo: SkipValidation[str | None] = None
    base_branch: SkipValidation[str | None] = None
    profile: SkipValidation[str | None] = None
    risk_tier: SkipValidation[int | None] = None
    repair_retries: SkipValidation[int | None] = None

class PipelineProfileCreateBody(OpenRequestBody):
    model_config = ConfigDict(json_schema_extra={"required": ['project_id', 'name']})

    project_id: SkipValidation[str | None] = None
    name: SkipValidation[str | None] = None
    actor: SkipValidation[str | None] = None
    label: SkipValidation[str | None] = None
    tier_floor: SkipValidation[int | None] = None
    tier_cap: SkipValidation[int | None] = None
    model: SkipValidation[dict[str, Any] | None] = None
    model_routing: SkipValidation[dict[str, Any] | None] = None
    caching: SkipValidation[bool | None] = None
    parallel_checks: SkipValidation[bool | None] = None

class PipelineProfileDefaultBody(OpenRequestBody):
    model_config = ConfigDict(json_schema_extra={"required": ['project_id', 'name']})

    project_id: SkipValidation[str | None] = None
    name: SkipValidation[str | None] = None
    actor: SkipValidation[str | None] = None

class CodeTaskStepBody(OpenRequestBody):
    model_config = ConfigDict(json_schema_extra={"required": ['run_id']})

    run_id: SkipValidation[str | None] = None
    actor: SkipValidation[str | None] = None
    fencing_token: SkipValidation[str | None] = Field(default=None, json_schema_extra={"writeOnly": True})
    job_id: SkipValidation[str | None] = None

class InvestigationDbBody(OpenRequestBody):
    sql: SkipValidation[str | None] = None

class InvestigationHostBody(OpenRequestBody):
    host: SkipValidation[str | None] = None
    command: SkipValidation[str | None] = None

class InvestigationOperationBody(OpenRequestBody):
    list: SkipValidation[bool | None] = None
    tool: SkipValidation[str | None] = None
    args: SkipValidation[dict[str, Any] | None] = None

class HostStallBody(OpenRequestBody):
    stalled_seconds: SkipValidation[float | None] = None

class CodeTaskRedeliveredBody(OpenRequestBody):
    model_config = ConfigDict(json_schema_extra={"required": ['worker_id', 'job_id', 'lease_token', 'attempt']})

    worker_id: SkipValidation[str | None] = None
    job_id: SkipValidation[str | None] = None
    lease_token: SkipValidation[str | None] = Field(default=None, json_schema_extra={"writeOnly": True})
    attempt: SkipValidation[int | None] = None

class ShepherdProposeBody(OpenRequestBody):
    model_config = ConfigDict(json_schema_extra={"required": ['run_id']})

    run_id: SkipValidation[str | None] = None

class ShepherdSweepBody(OpenRequestBody):
    model_config = ConfigDict(json_schema_extra={"required": ['project_id']})

    project_id: SkipValidation[str | None] = None
    limit: SkipValidation[int | None] = None

class ShepherdAutopilotBody(OpenRequestBody):
    model_config = ConfigDict(json_schema_extra={"required": ['project_id']})

    project_id: SkipValidation[str | None] = None
    limit: SkipValidation[int | None] = None
    actor: SkipValidation[str | None] = None

class ShepherdAnswerBody(OpenRequestBody):
    answer: SkipValidation[str | None] = None
    actor: SkipValidation[str | None] = None

class CodeTaskSetupDeploymentBody(OpenRequestBody):
    model_config = ConfigDict(json_schema_extra={"required": ['actor', 'host_id', 'app_name']})

    actor: SkipValidation[str | None] = None
    host_id: SkipValidation[str | None] = None
    app_name: SkipValidation[str | None] = None
    repo: SkipValidation[str | None] = None
    environment: SkipValidation[str | None] = None
    app_port: SkipValidation[int | str | None] = None
    app_entry: SkipValidation[str | None] = None
    repo_owner: SkipValidation[str | None] = None
    auto_deploy: SkipValidation[bool | None] = None

class PreviewFeedbackBody(OpenRequestBody):
    model_config = ConfigDict(json_schema_extra={"required": ["message"]})

    message: SkipValidation[str | None] = None
    expected: SkipValidation[str | None] = None
    anchor: SkipValidation[str | None] = None
    severity: SkipValidation[str | None] = None
    selected_element: SkipValidation[str | None] = None
    screenshot_url: SkipValidation[str | None] = None

class PreviewApproveBody(OpenRequestBody):
    model_config = ConfigDict(json_schema_extra={"required": ['actor']})

    actor: SkipValidation[str | None] = None
    note: SkipValidation[str | None] = None

class CodeTaskOriginBody(OpenRequestBody):
    model_config = ConfigDict(json_schema_extra={"required": ['kind', 'actor']})

    kind: SkipValidation[str | None] = None
    actor: SkipValidation[str | None] = None
    meeting_run_id: SkipValidation[str | None] = None
    task_id: SkipValidation[str | None] = None
    discovery_run_id: SkipValidation[str | None] = None

class VerifierRatchetCaptureBody(OpenRequestBody):
    model_config = ConfigDict(json_schema_extra={"required": ['run_id', 'label']})

    run_id: SkipValidation[str | None] = None
    label: SkipValidation[str | None] = None
    source: SkipValidation[str | None] = None
    bug_class: SkipValidation[str | None] = None
    files: SkipValidation[list[dict[str, Any]] | None] = None
    reason: SkipValidation[str | None] = None

class MutationGateBody(OpenRequestBody):
    model_config = ConfigDict(json_schema_extra={"required": ['files', 'target_file']})

    files: SkipValidation[dict[str, str] | None] = None
    target_file: SkipValidation[str | None] = None
    test_command: SkipValidation[list[str] | None] = None
    min_score: SkipValidation[float | None] = None
    max_mutants: SkipValidation[int | None] = None
    timeout: SkipValidation[float | None] = None
    require_property_tests: SkipValidation[bool | None] = None

class VisualGateBody(OpenRequestBody):
    evidence: SkipValidation[dict[str, Any] | None] = None

class DiscoveryStartBody(OpenRequestBody):
    seed: SkipValidation[str | None] = None
    scope: SkipValidation[str | None] = None
    title: SkipValidation[str | None] = None
    project_id: SkipValidation[str | None] = None
    actor: SkipValidation[str | None] = None
    context: SkipValidation[str | None] = None
    # The Research hero's Deep toggle: the multi-source scout sweep from the first pass.
    deep: SkipValidation[bool | None] = None

class DiscoveryExecuteBody(BaseModel):
    """The worker's lease of a discovery.run job. All three are required: every research stage
    spends only under this lease, so a call without one must not reach the pipeline."""
    job_id: str = Field(min_length=1)
    worker_id: str = Field(min_length=1)
    lease_token: str = Field(min_length=1)

class DiscoveryPromoteBody(OpenRequestBody):
    outcome_index: SkipValidation[int | None] = None
    actor: SkipValidation[str | None] = None

class SandboxExecBody(OpenRequestBody):
    actor: SkipValidation[str | None] = None
    command: SkipValidation[str | None] = None
    break_glass: SkipValidation[bool | None] = None
    reason: SkipValidation[str | None] = None

class SandboxPreserveBody(OpenRequestBody):
    actor: SkipValidation[str | None] = None

class AgentWakeupsTickBody(OpenRequestBody):
    limit: SkipValidation[int | None] = None
    project_id: SkipValidation[str | None] = None

class MemoryReviewBody(OpenRequestBody):
    model_config = ConfigDict(json_schema_extra={"required": ['project_id', 'actor']})

    project_id: SkipValidation[str | None] = None
    actor: SkipValidation[str | None] = None
    decision: SkipValidation[str | None] = None

class MemoryForgetBody(OpenRequestBody):
    model_config = ConfigDict(json_schema_extra={"required": ['project_id', 'actor']})

    project_id: SkipValidation[str | None] = None
    actor: SkipValidation[str | None] = None
    #: Why it is wrong — required when the id is a knowledge-graph lesson (kgn_…), recorded
    #: in kg_audit with the retirement.
    reason: SkipValidation[str | None] = None

class AgentThreadEnsureBody(OpenRequestBody):
    model_config = ConfigDict(json_schema_extra={"required": ['project_id', 'actor']})

    project_id: SkipValidation[str | None] = None
    actor: SkipValidation[str | None] = None
    surface: SkipValidation[str | None] = None
    external_ref: SkipValidation[str | None] = None
    #: Start a new thread for this same project+actor+surface+role rather than resuming the
    #: current one — see AgentChatRequest.new_thread.
    new_thread: SkipValidation[bool | None] = None

class OrgAssignmentBody(OpenRequestBody):
    model_config = ConfigDict(json_schema_extra={"required": ['project_id']})

    project_id: SkipValidation[str | None] = None
    reports_to: SkipValidation[str | None] = None
    display_name: SkipValidation[str | None] = None
    sort: SkipValidation[int | None] = None
    actor: SkipValidation[str | None] = None

class OrgTakeoverBody(OpenRequestBody):
    """BOSSAPP-885: a manager (agent:<role> or person:<id>) takes a report's work over."""
    model_config = ConfigDict(json_schema_extra={"required": ['project_id', 'taker']})

    project_id: SkipValidation[str | None] = None
    taker: SkipValidation[str | None] = None
    run_id: SkipValidation[str | None] = None
    work_item_id: SkipValidation[str | None] = None
    note: SkipValidation[str | None] = None
    actor: SkipValidation[str | None] = None

class AutonomySetBody(OpenRequestBody):
    model_config = ConfigDict(json_schema_extra={"required": ['project_id', 'actor']})

    project_id: SkipValidation[str | None] = None
    actor: SkipValidation[str | None] = None
    mode: SkipValidation[str | None] = None
    threshold_usd: SkipValidation[float | str | None] = None
    max_risk_tier: SkipValidation[int | None] = None

class AutonomyApplyBody(OpenRequestBody):
    model_config = ConfigDict(json_schema_extra={"required": ['project_id']})

    project_id: SkipValidation[str | None] = None
    actor: SkipValidation[str | None] = None
    limit: SkipValidation[int | None] = None

class ArtifactRebuildBody(OpenRequestBody):
    model_config = ConfigDict(json_schema_extra={"required": ['project_id']})

    project_id: SkipValidation[str | None] = None

class SkillDefinitionSaveBody(OpenRequestBody):
    model_config = ConfigDict(json_schema_extra={"required": ['project_id']})

    project_id: SkipValidation[str | None] = None
    actor: SkipValidation[str | None] = None
    skill_key: SkipValidation[str | None] = None
    label: SkipValidation[str | None] = None
    behaviour_kind: SkipValidation[str | None] = None
    summary: SkipValidation[str | None] = None
    knowledge: SkipValidation[str | None] = None
    inputs: SkipValidation[list[Any] | None] = None
    produces: SkipValidation[list[Any] | None] = None
    config: SkipValidation[dict[str, Any] | None] = None
    risk_tier: SkipValidation[int | None] = None
    trusted: SkipValidation[bool | None] = None
    enabled: SkipValidation[bool | None] = None
    #: create | update | upsert (the default, for scripts written before the distinction).
    mode: SkipValidation[str | None] = None

class SkillDefinitionSwitchBody(OpenRequestBody):
    model_config = ConfigDict(json_schema_extra={"required": ['project_id', 'enabled']})

    project_id: SkipValidation[str | None] = None
    actor: SkipValidation[str | None] = None
    enabled: SkipValidation[bool | None] = None

class ChannelOAuthClientBody(OpenRequestBody):
    model_config = ConfigDict(json_schema_extra={"required": ['project_id']})

    project_id: SkipValidation[str | None] = None
    actor: SkipValidation[str | None] = None
    client_id: SkipValidation[str | None] = None
    client_secret: SkipValidation[str | None] = Field(default=None, json_schema_extra={"writeOnly": True})
    redirect_uri: SkipValidation[str | None] = None

class ChannelConnectBody(OpenRequestBody):
    model_config = ConfigDict(json_schema_extra={"required": ['project_id']})

    project_id: SkipValidation[str | None] = None
    actor: SkipValidation[str | None] = None
    connection_key: SkipValidation[str | None] = None

class CodingAgentConnectBody(OpenRequestBody):
    model_config = ConfigDict(json_schema_extra={"required": ['project_id', 'provider']})

    project_id: SkipValidation[str | None] = None
    actor: SkipValidation[str | None] = None
    provider: SkipValidation[str | None] = None
    prove: SkipValidation[bool | None] = None

class ModelSetupBody(OpenRequestBody):
    model_config = ConfigDict(json_schema_extra={"required": ['project_id', 'provider']})

    project_id: SkipValidation[str | None] = None
    actor: SkipValidation[str | None] = None
    provider: SkipValidation[str | None] = None
    api_key: SkipValidation[str | None] = Field(default=None, json_schema_extra={"writeOnly": True})
    base_url: SkipValidation[str | None] = None
    model: SkipValidation[str | None] = None

class ElasticCapacityBody(OpenRequestBody):
    model_config = ConfigDict(json_schema_extra={"required": ['project_id', 'desired_workers']})

    project_id: SkipValidation[str | None] = None
    actor: SkipValidation[str | None] = None
    desired_workers: SkipValidation[int | None] = None
    pool_key: SkipValidation[str | None] = None
    worker_pool_id: SkipValidation[str | None] = None
    kind: SkipValidation[str | None] = None
    provider_account_id: SkipValidation[str | None] = None
    capabilities: SkipValidation[list[str] | None] = None
    auto_reconcile: SkipValidation[bool | None] = None
    cloud_spillover_enabled: SkipValidation[bool | None] = None
    reason: SkipValidation[str | None] = None
    metadata: SkipValidation[dict[str, Any] | None] = None

class ElasticReconcileBody(OpenRequestBody):
    model_config = ConfigDict(json_schema_extra={"required": ['project_id']})

    project_id: SkipValidation[str | None] = None
    actor: SkipValidation[str | None] = None
    cloud_spillover_enabled: SkipValidation[bool | None] = None
    reason: SkipValidation[str | None] = None
    metadata: SkipValidation[dict[str, Any] | None] = None

class ElasticHeartbeatBody(OpenRequestBody):
    model_config = ConfigDict(json_schema_extra={"required": ['project_id']})

    project_id: SkipValidation[str | None] = None
    actor: SkipValidation[str | None] = None
    status: SkipValidation[str | None] = None
    endpoint: SkipValidation[str | None] = None
    metadata: SkipValidation[dict[str, Any] | None] = None

class ElasticTerminateBody(OpenRequestBody):
    model_config = ConfigDict(json_schema_extra={"required": ['project_id']})

    project_id: SkipValidation[str | None] = None
    actor: SkipValidation[str | None] = None
    reason: SkipValidation[str | None] = None
    destroy_provider_resource: SkipValidation[bool | None] = None






class EmailConfigBody(OpenRequestBody):
    model_config = ConfigDict(json_schema_extra={"required": ['project_id']})

    project_id: SkipValidation[str | None] = None
    actor: SkipValidation[str | None] = None
    host: SkipValidation[str | None] = None
    from_address: SkipValidation[str | None] = None
    port: SkipValidation[int | str | None] = None
    username: SkipValidation[str | None] = None
    password: SkipValidation[str | None] = Field(default=None, json_schema_extra={"writeOnly": True})
    use_tls: SkipValidation[bool | None] = None
    use_ssl: SkipValidation[bool | None] = None
    from_name: SkipValidation[str | None] = None

class WorkflowSchedulesTickBody(OpenRequestBody):
    project_id: SkipValidation[str | None] = None
    actor: SkipValidation[str | None] = None

class DeliveryCapabilitiesRunBody(OpenRequestBody):
    model_config = ConfigDict(json_schema_extra={"required": ['project_id']})

    project_id: SkipValidation[str | None] = None
    worker_id: SkipValidation[str | None] = None

class WorkTrackerConnectBody(OpenRequestBody):
    model_config = ConfigDict(json_schema_extra={"required": ['project_id', 'provider_key']})

    project_id: SkipValidation[str | None] = None
    provider_key: SkipValidation[str | None] = None
    actor: SkipValidation[str | None] = None
    configuration: SkipValidation[dict[str, Any] | None] = None
    set_as_default: SkipValidation[bool | None] = None
    test: SkipValidation[bool | None] = None
    api_token: SkipValidation[str | None] = Field(default=None, json_schema_extra={"writeOnly": True})

class WorkTrackerDefaultBody(OpenRequestBody):
    model_config = ConfigDict(json_schema_extra={"required": ['project_id', 'provider_key']})

    project_id: SkipValidation[str | None] = None
    provider_key: SkipValidation[str | None] = None
    actor: SkipValidation[str | None] = None

class WorkTrackerTestBody(OpenRequestBody):
    model_config = ConfigDict(json_schema_extra={"required": ['project_id', 'provider_key']})

    project_id: SkipValidation[str | None] = None
    provider_key: SkipValidation[str | None] = None
    actor: SkipValidation[str | None] = None

class CaptainPlaybookCompileBody(OpenRequestBody):
    text: SkipValidation[str | None] = None
    instructions: SkipValidation[str | None] = None
    name: SkipValidation[str | None] = None

class CloudEasyConnectBody(OpenRequestBody):
    model_config = ConfigDict(json_schema_extra={"required": ['project_id']})

    project_id: SkipValidation[str | None] = None
    actor: SkipValidation[str | None] = None
    method: SkipValidation[str | None] = None
    return_url: SkipValidation[str | None] = None

class CloudEasyCompleteBody(OpenRequestBody):
    model_config = ConfigDict(json_schema_extra={"required": ['project_id']})

    project_id: SkipValidation[str | None] = None
    actor: SkipValidation[str | None] = None
    code: SkipValidation[str | None] = Field(default=None, json_schema_extra={"writeOnly": True})
    state: SkipValidation[str | None] = None

class CloudEasyCompleteByStateBody(OpenRequestBody):
    model_config = ConfigDict(json_schema_extra={"required": ['project_id']})

    project_id: SkipValidation[str | None] = None
    actor: SkipValidation[str | None] = None
    session_id: SkipValidation[str | None] = None
    code: SkipValidation[str | None] = Field(default=None, json_schema_extra={"writeOnly": True})
    state: SkipValidation[str | None] = None

class CloudUnlinkBody(OpenRequestBody):
    model_config = ConfigDict(json_schema_extra={"required": ['project_id']})

    project_id: SkipValidation[str | None] = None
    actor: SkipValidation[str | None] = None
    reason: SkipValidation[str | None] = None


class StackTargetCreateBody(OpenProjectBody):
    """Where a stack is deployed: a repository, on a fleet host, for an environment."""

    model_config = ConfigDict(json_schema_extra={
        "required": ["project_id", "host_id", "repository", "actor"]
    })

    host_id: SkipValidation[str | None] = None
    repository: SkipValidation[str | None] = None
    app_name: SkipValidation[str | None] = None
    environment: SkipValidation[str | None] = None
    manifest_path: SkipValidation[str | None] = None
    public_url: SkipValidation[str | None] = None
    port: SkipValidation[int | None] = None


class StackDeployPlanBody(OpenProjectBody):
    """Plan repository@ref onto a stack target; held for approval by a decision."""

    model_config = ConfigDict(json_schema_extra={
        "required": ["project_id", "target_id", "ref"]
    })

    target_id: SkipValidation[str | None] = None
    repository: SkipValidation[str | None] = None
    ref: SkipValidation[str | None] = None
    #: The build this release is of: a production target needs one that passes the production bar.
    run_id: SkipValidation[str | None] = None


class StackDeployRollbackBody(OpenRequestBody):
    actor: SkipValidation[str | None] = None


class StackDeployExecuteBody(BaseModel):
    """The worker's lease of a deployment.stack_apply job. All three are required: the apply
    writes to a host, and only the job's current lease may start it."""
    job_id: str = Field(min_length=1)
    worker_id: str = Field(min_length=1)
    lease_token: str = Field(min_length=1)


# ── The workflow editor (Workflow Studio) ──────────────────────────────────────────────────────


class WorkflowCheckBody(ProjectBody):
    model_config = ConfigDict(json_schema_extra={"required": ["project_id", "spec"]})

    spec: dict[str, Any] | None = None
    definition_id: str | None = None


class WorkflowPublishBody(ProjectBody):
    model_config = ConfigDict(json_schema_extra={"required": ["project_id", "name", "spec"]})

    definition_id: str | None = None
    name: str | None = None
    description: str | None = None
    spec: dict[str, Any] | None = None
    from_workflow_key: str | None = None
    update_copy_id: str | None = None
    # With a standard's definition_id: make the operator's own copy instead of editing the
    # standard in place.
    as_copy: bool | None = None


class WorkflowStandardActBody(ProjectBody):
    model_config = ConfigDict(json_schema_extra={"required": ["project_id", "definition_id", "act"]})

    definition_id: str | None = None
    #: reset | take_new | take_new_keep | dismiss | dismiss_suggestion
    act: str | None = None
    #: With `dismiss_suggestion`: the suggestion's id (workflow_precheck.suggestions).
    suggestion: str | None = None


class WorkflowPackBody(ProjectBody):
    """A Marketplace pack acted on in a project: install, uninstall, unpublish."""
    model_config = ConfigDict(json_schema_extra={"required": ["project_id", "pack_id"]})

    pack_id: str | None = None
    #: install: what adding it would do, written nothing (the Library's confirm).
    dry_run: bool | None = None
    #: install: Knowledge Graph samples to load first, in order (workflow_marketplace.SAMPLES).
    with_samples: list[str] | None = None
    #: install: a workflow of the same key is here — keep_both | replace.
    on_clash: str | None = None
    #: uninstall: undo one Add — the `add_id` its install returned (only that Add's work).
    add_id: str | None = None


class WorkflowPackUpdateBody(ProjectBody):
    model_config = ConfigDict(json_schema_extra={"required": ["project_id", "definition_id", "act"]})

    definition_id: str | None = None
    #: take | take_keep | dismiss
    act: str | None = None


class WorkflowPackPublishBody(ProjectBody):
    model_config = ConfigDict(json_schema_extra={"required": ["project_id", "definition_id"]})

    definition_id: str | None = None
    name: str | None = None
    summary: str | None = None
    version: str | None = None
    #: The Library's filter words (lower-cased and trimmed by the engine; at most 6).
    tags: list[str] | None = None


class WorkflowRenameBody(ProjectBody):
    model_config = ConfigDict(json_schema_extra={"required": ["project_id"]})

    name: str | None = None
    description: str | None = None


class WorkflowDraftBody(ProjectBody):
    model_config = ConfigDict(json_schema_extra={"required": ["project_id", "description"]})

    description: str | None = None


class WorkflowWireBody(ProjectBody):
    model_config = ConfigDict(json_schema_extra={"required": ["project_id", "spec"]})

    spec: dict[str, Any] | None = None
    ids: list[str] | None = None


# ---- The last Community JSON bodies without documented fields (BOSSAPP-1621 follow-up) ------------
# Each handler still reads its own dict (`.payload()`): the fields are documented for OpenAPI, MCP
# and the terminal, never validated here, so no handler's coercion or refusal moves.
_S = SkipValidation[str | None]
_B = SkipValidation[bool | None]
_I = SkipValidation[int | None]
_F = SkipValidation[float | None]
_L = SkipValidation[list[Any] | None]
_D = SkipValidation[dict[str, Any] | None]
_A = SkipValidation[Any]


class CommandCenterCleanUpBody(OpenRequestBody):
    project_id: _S = None
    actor: _S = None


class TicketSystemUpdateBody(OpenRequestBody):
    mappings: _L = None
    write_back: _D = None
    status_map: _D = None
    pickup: _D = None
    inbound: _D = None
    oauth_app: _D = Field(default=None, json_schema_extra={"writeOnly": True})
    actor: _S = None


class WorkerLeaseRunBody(OpenRequestBody):
    """A worker's call under its job lease."""
    run_id: _S = None
    job_id: _S = None
    worker_id: _S = None
    lease_token: _S = None


class IdentityUserUpdateBody(OpenRequestBody):
    display_name: _S = None
    email: _S = None


class ServiceAccountUpdateBody(OpenRequestBody):
    name: _S = None


class ShadowDenialExplainBody(OpenRequestBody):
    router_key: _S = None
    method: _S = None
    path_template: _S = None
    reason: _S = None
    note: _S = None


class LegacyExtendBody(OpenRequestBody):
    until: _S = None


class GithubAccountAllowBody(OpenRequestBody):
    project_id: _S = None
    installation_id: _S = None
    repos: _L = None


class AppLinkCreateBody(OpenRequestBody):
    project_id: _S = None
    provider_app_key: _S = None
    alias: _S = None
    env: _S = None
    credentials: _A = Field(default=None, json_schema_extra={"writeOnly": True})


class TestUsersRevealBody(OpenRequestBody):
    project_id: _S = None
    env: _S = None


class OptionalProjectBody(OpenRequestBody):
    project_id: _S = None


class GithubRepoPatchBody(OpenRequestBody):
    project_id: _S = None
    allowed: _B = None


class GithubAllowedReposBody(OpenRequestBody):
    project_id: _S = None
    allowed_ids: _L = None


class ProjectRepoPutBody(OpenRequestBody):
    base_branch: _S = None
    role_hint: _S = None


class ProjectRepoModeBody(OpenRequestBody):
    repo_mode: _S = None


class AppComponentsBody(OpenRequestBody):
    project_id: _S = None
    app_name: _S = None
    components: _L = None


class SuggestComponentsBody(OpenRequestBody):
    repo_ids: _L = None
    binding_ids: _L = None


class ChangeSetStartBody(OpenRequestBody):
    project_id: _S = None
    title: _S = None
    instructions: _S = None
    acceptance_criteria: _L = None
    remember: _B = None


class AppMapScanBody(OpenRequestBody):
    repository: _S = None
    binding_id: _S = None
    repo_path: _S = None
    persist: _B = None


class AppMapPutBody(OpenRequestBody):
    project_id: _S = None
    repository: _S = None
    repo_path: _S = None
    name: _S = None
    app_name: _S = None
    root_path: _S = None
    workspace_root: _S = None
    stack: _A = None
    commands: _A = None
    run: _A = None
    shared_paths: _L = None


class AppMapBaselineBody(OpenRequestBody):
    project_id: _S = None
    repo_path: _S = None
    commit_sha: _S = None
    timeout_seconds: _I = None


class InfraOperationBody(OpenRequestBody):
    project_id: _S = None
    resource_id: _S = None
    hook: _S = None


class ExtensionPreviewBody(OpenRequestBody):
    source: _S = None


class ExtensionInstallBody(OpenRequestBody):
    source: _S = None
    checksum: _S = None
    accept: _L = None


class InstanceAdminAddBody(OpenRequestBody):
    principal_id: _S = None


class ScopedBudgetSetBody(OpenRequestBody):
    project_id: _S = None
    preset: _S = None
    scope_type: _S = None
    scope_id: _S = None
    cap_usd_micros: _I = None
    period: _S = None
    warn_pct: _F = None
    hard_stop: _B = None
    role_project_id: _S = None


class GoldenJourneyResultsBody(OpenRequestBody):
    results: _L = None
    host: _S = None


class GoldenJourneyScheduleBody(OpenRequestBody):
    at_time: _S = None
    timezone: _S = None
    days: _L = None


class PilotBaselineBody(OpenRequestBody):
    project_id: _S = None
    values: _D = None
    note: _S = None


class SubscriptionPriceBody(OpenRequestBody):
    project_id: _S = None
    provider: _S = None
    plan: _S = None
    monthly_usd_micros: _I = None
    seats: _I = None
    effective_from: _S = None


class InvoiceImportBody(OpenRequestBody):
    project_id: _S = None
    provider: _S = None
    content: _S = None


class WorkEstimateBody(OpenRequestBody):
    """POST /v1/estimates (G10): a described piece of work to price before it runs."""

    project_id: _S = None
    title: _S = None
    instructions: _S = None
    workflow_key: _S = None
