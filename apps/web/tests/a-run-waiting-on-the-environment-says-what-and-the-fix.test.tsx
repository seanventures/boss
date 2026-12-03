// @vitest-environment happy-dom
/**
 * WAITING ON THE ENVIRONMENT (BOSSAPP-1561): no internet, a login, a usage limit, the disk.
 * Every surface says "Waiting on <cause> · since HH:MM" and the one-line fix, never "Running"
 * and never "Failed":
 *   - the build card, Project › Work and Agents at work draw the server's why line (WhyLine,
 *     wait code `environment:<cause>`) with the cause's icon and a tooltip;
 *   - the run card (delivery workflows) draws the parked step's record, then "Resumed at HH:MM";
 *   - the Command Center draws ONE banner per blocker, however many runs wait on it.
 */
import fs from "node:fs";
import path from "node:path";
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { WhyLine } from "../components/stuck-work";
import { EnvironmentBanners } from "../components/environment-wait";
import { EnvironmentWaitNotice } from "../app/delivery-workflows-ui";
import { parseWaitReason } from "../lib/stuck-work";
import { $, $$, mount, unmount } from "./_helpers/live-render";

afterEach(() => { unmount(); vi.restoreAllMocks(); });

const FIX = "Run `boss connect claude` or Setup › Models › Sign in.";

describe("a build or a run waiting on the environment", () => {
  it("the why line (build card, Work list, Agents at work) says what, since when and the fix", async () => {
    const why = parseWaitReason({ code: "environment:not_logged_in", who: "boss",
      words: "Waiting on Claude Code sign-in · since 13:02 UTC",
      detail: `Claude Code isn't signed in. ${FIX}` })!;
    await mount(<WhyLine why={why} testId="why" />);
    const chip = $('[data-testid="why"]')!;
    expect(chip.dataset.code).toBe("environment:not_logged_in");
    expect(chip.textContent).toContain("Waiting on Claude Code sign-in · since 13:02 UTC");
    expect(chip.textContent).toContain("Claude Code isn't signed in.");
    expect(chip.querySelector("code")?.textContent).toBe("boss connect claude");
    expect(chip.querySelector('[data-testid="env-wait-icon"]')).not.toBeNull();
    expect(chip.getAttribute("title")).toContain("Setup › Models › Sign in");
    expect(chip.textContent).not.toMatch(/Running|Failed/);
  });

  it("is drawn by the build card, the Work list and the Command Center's Agents at work", () => {
    for (const file of ["app/factory/now-band.tsx", "app/factory/cockpit.tsx",
                        "app/projects/tab-work.tsx", "app/command-center/agents-at-work.tsx"]) {
      expect(fs.readFileSync(path.join(__dirname, "..", file), "utf8")).toContain("<WhyLine");
    }
  });

  it("the run card says the wait, keeps the raw words behind Details, then says Resumed at", async () => {
    const step = (block: Record<string, unknown>) => ({
      step_id: "research", kind: "capability", status: "ready", capability: "x",
      output: { env_blocker: block }, evidence: [], error: null, approval: {}, due_at: null,
      timeout_applied: null, attempt: 0, started_at: null, completed_at: null, decision_id: null,
    });
    const block = { cause: "network_down", label: "the network", headline: "No internet on this host.",
      fix: "Check this host's network.", since: "2026-12-02T13:02:00Z",
      sentence: "Waiting on the network · since 13:02 UTC · No internet on this host. Check this host's network.",
      detail: "APIConnectionError: Connection error." };
    const run = { id: "wfr_1", status: "waiting", steps: [step(block)], finished: false,
      blocked_reason: block.sentence } as never;
    await mount(<EnvironmentWaitNotice run={run} />);
    const card = $('[data-testid="dw-environment-wait"]')!;
    expect(card.textContent).toContain("Waiting on the network · since 13:02 UTC");
    expect(card.querySelector('[data-testid="env-wait-icon"]')).not.toBeNull();
    expect($('[data-testid="dw-environment-detail"] summary')!.textContent).toBe("Details");
    unmount();

    const resumed = new Date(Date.now() - 60_000).toISOString();
    const back = { id: "wfr_1", status: "running", steps: [step({ ...block, resumed_at: resumed })],
      finished: false, blocked_reason: null } as never;
    await mount(<EnvironmentWaitNotice run={back} />);
    expect($('[data-testid="dw-environment-wait"]')!.textContent).toMatch(/Resumed at \d\d:\d\d UTC · the network is back\./);
  });

  it("the Command Center draws one banner per blocker, with the fix as a command to copy", async () => {
    await mount(<EnvironmentBanners blockers={[
      { show: true, key: "not_logged_in:source:claude_code", cause: "not_logged_in", severity: "critical",
        headline: "Waiting on Claude Code sign-in · since 13:02 UTC",
        detail: "Claude Code isn't signed in.", action: FIX, waiting: 3 },
      { show: true, key: "network_down:network", cause: "network_down", severity: "warning",
        headline: "Waiting on the network · since 13:05 UTC", detail: "No internet on this host.",
        action: "Check this host's network.", waiting: 1 },
    ]} />);
    const banners = $$('[data-testid="env-banner"]');
    expect(banners.length).toBe(2);
    expect(banners[0].textContent).toContain("Waiting on Claude Code sign-in · since 13:02 UTC");
    expect(banners[0].querySelector("code")?.textContent).toBe("boss connect claude");
    expect(banners[0].getAttribute("title")).toContain("3 waiting on it");
    expect(banners[0].querySelector("svg")).not.toBeNull();
  });
});
