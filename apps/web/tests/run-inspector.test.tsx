// @vitest-environment happy-dom
/**
 * BOSSAPP-1517: Unified Run Inspector renders build, meeting, deploy, and workflow
 * run inspection payloads with steps, waits, retries, receipts, provenance, and costs.
 */
import React, { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
(globalThis as Record<string, unknown>).React = React;

const {
  RunInspector,
  formatCostUsd,
  formatDurationMs,
  runKindLabel,
} = await import("../app/workflows/run-inspector");

import type { UnifiedRunInspection } from "../app/workflows/run-inspector";

let root: Root | null = null;
let host: HTMLElement | null = null;

beforeEach(() => {
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root?.unmount());
  host?.remove();
  root = null;
  host = null;
});

async function render(el: React.ReactElement) {
  await act(async () => root!.render(el));
  return host!;
}

describe("Unified RunInspector (BOSSAPP-1517)", () => {
  it("formats cost micro-dollars, durations, and run kind labels", () => {
    expect(formatCostUsd(0)).toBe("$0.00");
    expect(formatCostUsd(4_500)).toBe("$0.0045");
    expect(formatCostUsd(85_000)).toBe("$0.09");
    expect(formatDurationMs(450)).toBe("450ms");
    expect(formatDurationMs(12_500)).toBe("12.5s");
    expect(formatDurationMs(125_000)).toBe("2m 5s");
    expect(runKindLabel("build")).toBe("Build");
    expect(runKindLabel("meeting")).toBe("Meeting");
    expect(runKindLabel("deploy")).toBe("Deploy");
    expect(runKindLabel("workflow")).toBe("Workflow");
  });

  it("renders a build inspection payload with multi-attempt retries, provenance, receipts, and cost", async () => {
    const buildPayload: UnifiedRunInspection = {
      run_id: "crun_build_42",
      project_id: "proj_1",
      run_kind: "build",
      title: "Implement OAuth login",
      status: "completed",
      duration_ms: 185_000,
      cost_usd_micros: 85_000,
      steps: [
        {
          step_id: "workspace",
          step_name: "Workspace",
          kind: "build_step",
          status: "succeeded",
          attempt: 1,
          max_attempts: 3,
          retries: 0,
          provenance: "worker-a:step:workspace#1",
          output_preview: "Sandbox provisioned",
          cost_usd_micros: 0,
          duration_ms: 15_000,
        },
        {
          step_id: "write",
          step_name: "Write",
          kind: "build_step",
          status: "succeeded",
          attempt: 2,
          max_attempts: 3,
          retries: 1,
          attempts: [
            { attempt: 1, status: "failed", error: "Transient lint failure" },
            { attempt: 2, status: "succeeded" },
          ],
          provenance: "worker-b:step:write#2",
          output_preview: "Wrote OAuth callback handler",
          cost_usd_micros: 55_000,
          duration_ms: 92_000,
        },
      ],
      waits: [],
      receipts: [
        {
          receipt_id: "rcpt_pr_42",
          kind: "effect",
          dedupe_key: "build:crun_build_42:pr",
          effect_kind: "github.pr.create",
          status: "succeeded",
        },
      ],
    };

    const onSelect = vi.fn();
    const container = await render(<RunInspector data={buildPayload} onSelectStep={onSelect} />);

    expect(container.querySelector('[data-testid="ri-run-kind"]')?.textContent).toBe("Build");
    expect(container.querySelector('[data-testid="ri-title"]')?.textContent).toBe("Implement OAuth login");
    expect(container.querySelector('[data-testid="ri-cost"]')?.textContent).toContain("$0.09");
    expect(container.querySelector('[data-testid="ri-retry-total"]')?.textContent).toContain("Retries: 1");

    const retryBadge = container.querySelector('[data-testid="ri-step-retries"]');
    expect(retryBadge?.textContent).toBe("1 retry");

    const attemptRows = container.querySelectorAll('[data-testid="ri-attempt-row"]');
    expect(attemptRows.length).toBe(2);
    expect(attemptRows[0].textContent).toContain("Transient lint failure");

    const receipts = container.querySelectorAll('[data-testid="ri-receipt"]');
    expect(receipts.length).toBe(1);
    expect(receipts[0].textContent).toContain("github.pr.create");

    const firstStep = container.querySelector('[data-testid="ri-step"]') as HTMLElement;
    await act(async () => {
      firstStep.click();
    });
    expect(onSelect).toHaveBeenCalledTimes(1);
    expect(onSelect.mock.calls[0][0].step_id).toBe("workspace");
  });

  it("renders a meeting inspection payload with panel phases, pending approval wait, and cost", async () => {
    const meetingPayload: UnifiedRunInspection = {
      run_id: "mrun_q4_arch",
      project_id: "proj_1",
      run_kind: "meeting",
      title: "Design Q4 Billing Architecture",
      status: "completed",
      duration_ms: 42_000,
      cost_usd_micros: 31_000,
      steps: [
        {
          step_id: "research",
          step_name: "Research",
          kind: "meeting_phase",
          status: "succeeded",
          attempt: 1,
          max_attempts: 1,
          retries: 0,
          provenance: "meeting:cto,pm:step:research#1",
          output_preview: "Reviewed billing webhook latency",
          cost_usd_micros: 0,
        },
        {
          step_id: "finalize",
          step_name: "Finalize",
          kind: "meeting_phase",
          status: "waiting",
          attempt: 1,
          max_attempts: 1,
          retries: 0,
          provenance: "meeting:cto,pm:step:finalize#1",
          output_preview: "PRD ready for sign-off",
          waits: [
            {
              wait_id: "dec_mtg_1",
              wait_kind: "approval",
              step_id: "finalize",
              status: "waiting",
              waiting_on: "person",
              reason: "Approve Q4 Architecture PRD",
            },
          ],
        },
      ],
      waits: [
        {
          wait_id: "dec_mtg_1",
          wait_kind: "approval",
          step_id: "finalize",
          status: "waiting",
          waiting_on: "person",
          reason: "Approve Q4 Architecture PRD",
        },
      ],
      receipts: [],
    };

    const container = await render(<RunInspector data={meetingPayload} />);
    expect(container.querySelector('[data-testid="ri-run-kind"]')?.textContent).toBe("Meeting");
    expect(container.querySelector('[data-testid="ri-active-waits"]')?.textContent).toBe("1 active wait");
    const waits = container.querySelectorAll('[data-testid="ri-wait"]');
    expect(waits.length).toBe(1);
    expect(waits[0].textContent).toContain("Approve Q4 Architecture PRD");
    expect(container.querySelector('[data-testid="ri-cost-total"]')?.textContent).toBe("$0.03");
  });

  it("renders a deploy inspection payload with approval wait, stages, resource receipts, and cost", async () => {
    const deployPayload: UnifiedRunInspection = {
      run_id: "deprun_prod_9",
      project_id: "proj_1",
      run_kind: "deploy",
      title: "Deploy billing-api (production)",
      status: "succeeded",
      duration_ms: 68_000,
      cost_usd_micros: 4_500,
      steps: [
        {
          step_id: "prepare",
          step_name: "Prepare release packet",
          kind: "deploy_stage",
          status: "succeeded",
          attempt: 1,
          max_attempts: 1,
          retries: 0,
          provenance: "deploy:release-mgr:step:prepare#1",
          output_preview: "Release v2.4.1",
        },
        {
          step_id: "approval",
          step_name: "Release approval",
          kind: "deploy_stage",
          status: "succeeded",
          attempt: 1,
          max_attempts: 1,
          retries: 0,
          provenance: "deploy:release-mgr:step:approval#1",
          output_preview: "Approve prod deploy",
        },
        {
          step_id: "apply",
          step_name: "Deploy to production",
          kind: "deploy_stage",
          status: "succeeded",
          attempt: 1,
          max_attempts: 1,
          retries: 0,
          provenance: "deploy:release-mgr:step:apply#1",
          output_preview: "target=k8s:prod-us-east commit=abc1234",
        },
        {
          step_id: "health_check",
          step_name: "Health verification",
          kind: "deploy_stage",
          status: "succeeded",
          attempt: 1,
          max_attempts: 1,
          retries: 0,
          provenance: "deploy:release-mgr:step:health_check#1",
          output_preview: "1 check(s) healthy",
        },
      ],
      waits: [
        {
          wait_id: "dec_dep_1",
          wait_kind: "approval",
          step_id: "approval",
          status: "approved",
          waiting_on: "sean",
          reason: "Approve prod deploy",
        },
      ],
      receipts: [
        {
          receipt_id: "rrcpt_dep_1",
          kind: "resource",
          dedupe_key: "deploy:deprun_prod_9:rollout",
          effect_kind: "k8s.rollout",
          status: "succeeded",
        },
      ],
    };

    const container = await render(<RunInspector data={deployPayload} />);
    expect(container.querySelector('[data-testid="ri-run-kind"]')?.textContent).toBe("Deploy");
    expect(container.querySelectorAll('[data-testid="ri-step"]').length).toBe(4);
    expect(container.querySelector('[data-testid="ri-active-waits"]')).toBeNull();
    expect(container.querySelector('[data-testid="ri-wait"]')?.textContent).toContain("approved");
    expect(container.querySelector('[data-testid="ri-receipt"]')?.textContent).toContain("k8s.rollout");
    expect(container.querySelector('[data-testid="ri-cost-total"]')?.textContent).toBe("$0.0045");
  });
});
