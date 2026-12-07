// @vitest-environment happy-dom
/**
 * A FILE ITS CHECKS NEVER JUDGED IS SAID ON THE RUN AND ON THE CARD (BOSSAPP-1593, gaps 5, 6).
 *
 * A `.boss/validators.yaml` that did not parse was only logged, and a checker that could not run
 * (a missing module) sent the run to its merge "unvalidated" without a word. The engine now puts
 * `checks_state` / `checks_problem` on the build step's output and `validation_notice` on every
 * later card; the console says them:
 *   run page          → "Checker settings broken: …" / "Not validated here: …"
 *   production card   → the phrase, amber (red for broken settings), never beside "✓ Ready"
 *   merge card        → "Not validated: gwlint couldn't run here, …", never "Blocked: not ready"
 */
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { $, mount, unmount } from "./_helpers/live-render";
import { decisionCardLines } from "../app/decision-inbox-ui";
import { RunChecksNotice } from "../app/workflows/run-checks-notice";
import { cardChecksNoticeOf, checksNoticeOf, checksPhrase } from "../lib/checks-notice";
import type { DecisionFeedItem } from "../lib/decisions";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ refresh: vi.fn(), push: vi.fn(), replace: vi.fn() }),
  useSearchParams: () => new URLSearchParams(window.location.search),
  usePathname: () => "/",
}));
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
(globalThis as Record<string, unknown>).React = React;
afterEach(() => { unmount(); });

const { PACKET_READY } = await import("../lib/validation-review-fixtures");

const BROKEN = "the repository's checker settings are broken: .boss/validators.yaml does not parse (line 3, column 9). "
  + "Fix .boss/validators.yaml on the default branch (`boss check-onboarding` checks it), merge it, then start a new run";
const fix = (output: Record<string, unknown>, completed_at = "2026-12-07T10:00:00Z") => ({ output, completed_at });

describe("the run page", () => {
  it("says broken checker settings, with the file, the line and what to do", async () => {
    await mount(<RunChecksNotice steps={[fix({ checks_state: "config_error", checks_problem: BROKEN, checks_passed: false })]} />);
    const n = $('[data-testid="dw-run-checks-notice"]')!;
    expect(n.dataset.state).toBe("config_error");
    expect(n.textContent).toContain("Checker settings broken");
    expect(n.textContent).toContain("does not parse (line 3, column 9)");
    expect(n.textContent).toContain("boss check-onboarding");
    expect(n.textContent).toContain("stopped before the merge");
  });

  it("says a checker that could not run, and that nobody judged the file", async () => {
    await mount(<RunChecksNotice steps={[fix({ checks_state: "unvalidated",
      checks_problem: "couldn't validate here: its program is not installed here" })]} />);
    const n = $('[data-testid="dw-run-checks-notice"]')!;
    expect(n.textContent).toContain("Not validated here: its program is not installed here");
    expect(n.textContent).toContain("not judged");
  });

  it("draws nothing when the checks ran, and a later passing build clears an earlier one", async () => {
    expect(checksNoticeOf([fix({ checks_state: "passed" })])).toBeNull();
    expect(checksNoticeOf([fix({ checks_state: "failed", checks_problem: "2 blocking findings open" })])).toBeNull();
    expect(checksNoticeOf([fix({ checks_state: "unvalidated", checks_problem: "x" }, "2026-12-07T10:00:00Z"),
                           fix({ checks_state: "passed" }, "2026-12-07T11:00:00Z")])).toBeNull();
    expect(checksNoticeOf([{ output: {} }, { output: null }])).toBeNull();
    await mount(<RunChecksNotice steps={[fix({ checks_state: "passed" })]} />);
    expect($('[data-testid="dw-run-checks-notice"]')).toBeNull();
  });
});

const prodCard = (notice: Record<string, unknown> | undefined) => ({
  id: "dec_prod", status: "pending", question: "Production — Example partner onboarding",
  recommendation: { capability: "promote_config", step_label: "Production", workflow_run_id: "wfr_1",
                    ...(notice ? { validation_notice: notice } : {}) },
  allowedActions: [],
}) as unknown as DecisionFeedItem;

describe("the approval cards", () => {
  it("the production card says Not validated here with the reason, amber", () => {
    const lines = decisionCardLines(prodCard({ state: "unvalidated", words: "Not validated here",
      reason: "couldn't validate here: its program is not installed here", workflow_run_id: "wfr_1" }), "p1");
    expect(lines.phrases).toContain("Not validated here: its program is not installed here");
    expect(lines.phrases).not.toContain("✓ Ready");
    expect(lines.tone).toBe("warn");
  });

  it("broken checker settings are red on the card", () => {
    const lines = decisionCardLines(prodCard({ state: "config_error", words: "Checker settings broken", reason: BROKEN }), "p1");
    expect(lines.phrases.some((p) => p.startsWith("Checker settings broken: .boss/validators.yaml does not parse"))).toBe(true);
    expect(lines.tone).toBe("bad");
  });

  it("a notice BOSS could not read says so, amber, never silence", () => {
    const lines = decisionCardLines(prodCard({ state: "unavailable", words: "Validation notice unavailable",
      reason: "BOSS could not read this run's checks; open the run before approving" }), "p1");
    expect(lines.phrases.some((p) => p.startsWith("Validation notice unavailable: BOSS could not read"))).toBe(true);
    expect(lines.tone).toBe("warn");
  });

  it("a card with no notice says nothing about it", () => {
    const lines = decisionCardLines(prodCard(undefined), "p1");
    expect(lines.phrases.join(" ")).not.toMatch(/validated|Checker settings/);
    expect(cardChecksNoticeOf({ validation_notice: { state: "passed" } })).toBeNull();
    expect(checksPhrase({ state: "error", words: "Not validated", reason: "" })).toBe("Not validated");
  });

  it("the merge card names the checker that could not run, never 'Blocked: not ready'", () => {
    const packet = { ...PACKET_READY,
      verdict: { state: "blocked", reasons: ["validator_error:gwlint"] },
      findings: [],
      validators: [{ id: "gwlint", ruleset: "gateway v1", before: 0, after_open: 0, after_waived: 0, exit: 1, evidence: "E-1",
                     error: "couldn't validate here: its program is not installed here" }] };
    const lines = decisionCardLines({ id: "dec_merge", status: "pending", question: "Merge change #9?",
      recommendation: { action: "review_pull_request", pull_request_url: "http://boss-local/o/r/pull/9", packet },
      allowedActions: [] } as unknown as DecisionFeedItem, "p1");
    expect(lines.phrases.join(" ")).toContain("Not validated: gwlint couldn't run here, its program is not installed here");
    expect(lines.phrases.join(" ")).not.toContain("not ready");
    expect(lines.tone).toBe("bad");
  });
});
