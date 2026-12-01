// @vitest-environment happy-dom
/**
 * BOSSAPP-910: Diagram-first AI SRE Incident Squad flow chart UI tests.
 *
 * Verifies:
 *  - Every rendered node label stays within <= 4 words.
 *  - Compact badges show problem type, outcome, Needs you, cost, and autonomy level.
 *  - Dissent renders as a split arrow and opens its rationale on click.
 *  - Human decision renders as an amber "Needs you" node with one action button.
 *  - Clicking any node opens the detail drawer (evidence, receipts, postmortem, hardening items)
 *    with zero <p> elements anywhere on the canvas.
 */
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { SreSquadFlow, clampFourWords, type SreFlowDiagram } from "../app/observability/sre-squad-flow";
import { $, $$, click, mount, unmount } from "./_helpers/live-render";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
afterEach(() => {
  unmount();
});

const ORDER_API_DIAGRAM: SreFlowDiagram = {
  incident_id: "inc_sre_demo910",
  badges: {
    problem_type: "Incident",
    outcome: "needs_you",
    needs_you: true,
    dissent: true,
    cost_usd: 0.07,
    autonomy_level: "A2",
    environment: "production",
    service: "order-api",
  },
  nodes: [
    {
      id: "signal:PD-1",
      type: "signal",
      label: "order-api alert",
      stage: 0,
      tone: "red",
      badges: ["pagerduty", "critical"],
      detail: {
        title: "Order API 5xx at 6.6%",
        summary: "POST /orders failing since release 6bf2672",
        receipts: [{ receipt_id: "rcpt_sre_1", dedupe_key: "sre:pagerduty:ack:inc_1:PD-1", action: "ack" }],
      },
    },
    {
      id: "squad:1",
      type: "squad",
      label: "SRE Incident Squad",
      stage: 1,
      tone: "accent",
      seat: "SRE Lead",
      badges: ["A2", "production"],
      detail: {
        title: "AI SRE Incident Squad",
        summary: "5-seat squad active under lease",
        thread: [{ seat: "Investigator", summary: "Correlated POST /orders to bulk_discount" }],
      },
    },
    {
      id: "rca:1",
      type: "agent",
      label: "RCA bulk_discount changed function on route",
      stage: 2,
      tone: "accent",
      seat: "Investigator",
      badges: ["95%"],
      detail: {
        title: "KG-Backed Root Cause Analysis",
        summary: "Release 6bf2672 modified app.pricing.bulk_discount on POST /orders",
        rationale: "Code graph + release diff + live TypeError stacktrace agree",
        evidence: [{ kind: "code_graph", route: "POST /orders", symbol: "app.pricing.bulk_discount" }],
      },
    },
    {
      id: "proposal:1",
      type: "action",
      label: "Propose rollback",
      stage: 3,
      tone: "neutral",
      seat: "SRE Lead",
      badges: ["2/3"],
      detail: {
        title: "Rollback Proposal",
        summary: "Roll back production order-api to 2c41a9e",
        rollback_plan: { action: "redeploy_previous", target_service: "order-api", environment: "production" },
        dissent: [{ seat: "Reviewer", party: "agent:adversarial_reviewer", stance: "reject", reason: "Reverts coupon commit 9d1e7b3" }],
      },
    },
    {
      id: "needs_you:dec_910",
      type: "needs_you",
      label: "Needs you",
      stage: 3,
      tone: "amber",
      badges: ["approval"],
      action_button: {
        label: "Approve rollback",
        action: "approve_mitigation",
        decision_id: "dec_910",
      },
      detail: {
        title: "Approve rollback of order-api (production)?",
        summary: "Votes: 2/3 with 1 recorded dissent",
        rollback_plan: { action: "redeploy_previous", target_service: "order-api", environment: "production" },
      },
    },
    {
      id: "outcome:1",
      type: "outcome",
      label: "Recovered and hardened",
      stage: 5,
      tone: "green",
      seat: "Scribe",
      badges: ["3 hardening"],
      detail: {
        title: "Postmortem & Hardening Roadmap",
        summary: "Recovered to 0.4% error rate",
        postmortem: { postmortem_id: "pm_910", root_cause: "Missing null-tier guard in bulk_discount" },
        hardening_items: [
          { item_id: "hrd_1", priority: "P1", title: "Add null-tier contract tests for bulk_discount" },
          { item_id: "hrd_2", priority: "P1", title: "Decouple coupon and pricing deploys" },
        ],
      },
    },
  ],
  edges: [
    { id: "e1", from: "signal:PD-1", to: "squad:1", kind: "raised", label: "paged squad", dissent: false },
    {
      id: "e_dissent",
      from: "proposal:1",
      to: "dissent:0",
      kind: "dissent",
      label: "dissent reject",
      dissent: true,
      detail: {
        title: "Reviewer dissent",
        summary: "Rollback also reverts coupon commit 9d1e7b3 shipped in the same release.",
        rationale: "Customers temporarily lose coupon codes until forward fix ships.",
      },
    },
  ],
};

describe("SreSquadFlow (BOSSAPP-910)", () => {
  it("renders every node label within <= 4 words and draws zero <p> elements", async () => {
    await mount(<SreSquadFlow diagram={ORDER_API_DIAGRAM} />);
    const labels = $$('[data-testid="sre-node-label"]').map((el) => (el.textContent ?? "").trim());
    expect(labels.length).toBe(ORDER_API_DIAGRAM.nodes.length);
    for (const label of labels) {
      expect(label.split(/\s+/).length).toBeLessThanOrEqual(4);
    }
    expect(labels).toContain("RCA bulk_discount changed function");
    expect(clampFourWords("one two three four five six")).toBe("one two three four");
    expect($$("p")).toEqual([]);
  });

  it("displays compact badges for problem type, outcome, Needs you, autonomy, and cost", async () => {
    await mount(<SreSquadFlow diagram={ORDER_API_DIAGRAM} />);
    expect($('[data-testid="sre-badge-problem-type"]')?.textContent).toBe("Incident");
    expect($('[data-testid="sre-badge-outcome"]')?.textContent).toBe("Needs you");
    expect($('[data-testid="sre-badge-needs-you"]')?.getAttribute("data-tone")).toBe("amber");
    expect($('[data-testid="sre-badge-autonomy"]')?.textContent).toBe("A2");
    expect($('[data-testid="sre-badge-cost"]')?.textContent).toBe("$0.07");
  });

  it("renders dissent as a split arrow and opens its rationale on click", async () => {
    await mount(<SreSquadFlow diagram={ORDER_API_DIAGRAM} />);
    const split = $('[data-testid="sre-dissent-split-arrow"]');
    expect(split).not.toBeNull();
    expect(split?.getAttribute("data-dissent")).toBe("true");

    const dissentBtn = $('[data-testid="sre-dissent-edge"]');
    expect(dissentBtn?.textContent).toBe("dissent reject");
    await click(dissentBtn!);

    expect($('[data-testid="sre-detail-drawer"]')).not.toBeNull();
    expect($('[data-testid="sre-detail-title"]')?.textContent).toBe("Reviewer dissent");
    expect($('[data-testid="sre-detail-summary"]')?.textContent).toContain("coupon commit 9d1e7b3");
  });

  it("renders an amber Needs-you node with one action button that triggers onAction", async () => {
    const onAction = vi.fn();
    await mount(<SreSquadFlow diagram={ORDER_API_DIAGRAM} onAction={onAction} />);
    const nyNode = $('[data-testid="sre-needs-you-node"]');
    expect(nyNode).not.toBeNull();
    expect(nyNode?.getAttribute("data-type")).toBe("needs_you");
    expect(nyNode?.getAttribute("data-tone")).toBe("amber");

    const actionBtns = $$('[data-testid="sre-needs-you-action"]');
    expect(actionBtns).toHaveLength(1);
    expect(actionBtns[0].textContent).toBe("Approve rollback");

    await click(actionBtns[0]);
    expect(onAction).toHaveBeenCalledTimes(1);
    expect(onAction).toHaveBeenCalledWith({
      label: "Approve rollback",
      action: "approve_mitigation",
      decision_id: "dec_910",
    });
  });

  it("opens and closes the one-click detail drawer with evidence, receipts, postmortem, and hardening items", async () => {
    await mount(<SreSquadFlow diagram={ORDER_API_DIAGRAM} />);
    expect($('[data-testid="sre-detail-drawer"]')).toBeNull();

    // Click Signal node -> receipts visible
    await click($('[data-node-id="signal:PD-1"]')!);
    expect($('[data-testid="sre-detail-receipts"]')?.textContent).toContain("rcpt_sre_1");

    // Click RCA node -> evidence visible
    await click($('[data-node-id="rca:1"]')!);
    expect($('[data-testid="sre-detail-evidence"]')?.textContent).toContain("bulk_discount");

    // Click Outcome node -> postmortem + >= 2 hardening items visible
    await click($('[data-node-id="outcome:1"]')!);
    expect($('[data-testid="sre-detail-postmortem"]')?.textContent).toContain("pm_910");
    expect($$('[data-testid="sre-detail-hardening"] li')).toHaveLength(2);

    // Close detail drawer
    await click($('[data-testid="sre-detail-close"]')!);
    expect($('[data-testid="sre-detail-drawer"]')).toBeNull();
  });
});
