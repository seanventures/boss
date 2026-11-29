"""Reference Workflows-as-Code example (BOSSAPP-1517).

Demonstrates that authoring a governed BOSS workflow in Python takes a single
module using the exact same primitives as Workflow Studio: ``@workflow``,
``@step``, ``typed_decision_step``, ``condition_step``, ``approval_step``,
``hook_step``, and ``concurrency``.
"""
from __future__ import annotations

from typing import Any

from .dsl import (
    StepContext,
    StepResult,
    approval_step,
    concurrency,
    condition_step,
    hook_step,
    step,
    typed_decision_step,
    workflow,
)


@workflow(
    key="governed_release_train",
    name="Governed Release Train",
    input_schema={
        "repository": "string",
        "sha": "string",
        "environment": "string",
    },
    output_schema={
        "release_id": "string",
        "status": "string",
    },
    concurrency=concurrency(limit=2, key="repo:{{input.repository}}"),
)
def governed_release_train() -> None:
    """Build, risk-classify, await CI hook & release approval, then deploy."""

    @step(
        id="prepare_release",
        kind="task",
        title="Prepare release bundle",
        next=["classify_risk"],
        max_attempts=3,
        retry_backoff={"initial_seconds": 5, "multiplier": 2, "max_seconds": 60},
        timeout_seconds=300,
        on_error="notify_failure",
        run_tags={"stage": "prepare"},
    )
    def prepare_release(ctx: StepContext) -> StepResult:
        repo = ctx.input.get("repository", "unknown/repo")
        sha = ctx.input.get("sha", "HEAD")
        return StepResult(
            output={
                "bundle_id": f"rel_{sha[:8]}",
                "repository": repo,
                "sha": sha,
                "summary": f"Prepared release bundle for {repo}@{sha[:8]}",
            },
            cost_usd_micros=1_500,
            receipts=(
                {
                    "receipt_id": f"rcpt_bundle_{sha[:8]}",
                    "dedupe_key": f"prepare:{repo}:{sha}",
                    "effect_kind": "release.bundle.prepare",
                    "status": "succeeded",
                },
            ),
            writer_provenance=f"agent:release_bot:step:prepare_release#{ctx.attempt}",
        )

    typed_decision_step(
        "classify_risk",
        title="Classify release risk",
        question="Does this release require manual sign-off before deployment?",
        options={
            "low": "Routine docs or isolated change; safe after CI passes.",
            "high": "Touches auth, billing, or production infra; requires human approval.",
        },
        state_input={"from_step": "prepare_release", "field": "output"},
        min_confidence=0.85,
        next=["wait_for_ci"],
    )

    hook_step(
        "wait_for_ci",
        title="Wait for CI status hook",
        caller={"policy": "hmac", "secret": "ci_webhook_secret"},
        payload_schema={
            "type": "object",
            "required": ["conclusion", "sha"],
            "properties": {
                "conclusion": {"type": "string", "enum": ["success", "failure"]},
                "sha": {"type": "string", "minLength": 4},
                "checks_passed": {"type": "integer", "minimum": 0},
            },
        },
        expires_in_seconds=3600,
        on_expiry="block",
        next=["route_risk"],
    )

    condition_step(
        "route_risk",
        title="Route by risk classification",
        expression={
            "path": "steps.classify_risk.output.answer",
            "op": "eq",
            "value": "high",
        },
        on_true="release_approval",
        on_false="deploy_release",
    )

    approval_step(
        "release_approval",
        title="Approve high-risk release",
        question="Approve production deployment for this high-risk release?",
        guidance="Confirm CI passed and rollback plan is verified before approving.",
        next=["deploy_release"],
    )

    @step(
        id="deploy_release",
        kind="task",
        title="Deploy release",
        max_attempts=2,
        concurrency=concurrency(limit=1, key="env:{{input.environment}}"),
        on_error="notify_failure",
    )
    def deploy_release(ctx: StepContext) -> StepResult:
        bundle: dict[str, Any] = ctx.step_output("prepare_release") or {}
        ci: dict[str, Any] = ctx.step_output("wait_for_ci") or {}
        env = ctx.input.get("environment", "staging")
        return StepResult(
            output={
                "release_id": bundle.get("bundle_id", "rel_unknown"),
                "environment": env,
                "ci_conclusion": ci.get("conclusion", "unknown"),
                "status": "deployed",
                "summary": f"Deployed {bundle.get('bundle_id', 'release')} to {env}",
            },
            cost_usd_micros=4_200,
            receipts=(
                {
                    "receipt_id": f"rcpt_deploy_{env}",
                    "dedupe_key": f"deploy:{env}:{bundle.get('sha', 'head')}",
                    "effect_kind": "deploy.apply",
                    "status": "succeeded",
                },
            ),
            writer_provenance=f"agent:deployer:step:deploy_release#{ctx.attempt}",
        )

    @step(
        id="notify_failure",
        kind="task",
        title="Notify release failure",
        max_attempts=1,
    )
    def notify_failure(ctx: StepContext) -> dict[str, Any]:
        return {
            "notified": True,
            "summary": f"Failure notification sent for {ctx.input.get('repository', 'repo')}",
        }
