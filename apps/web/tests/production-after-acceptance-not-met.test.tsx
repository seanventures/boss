// @vitest-environment happy-dom
/**
 * PRODUCTION AFTER ACCEPTANCE "NOT MET" (PR #439 review). The production card says the run's
 * Acceptance verdict ("Acceptance: Not met · 2 gaps") with a link to the run's report, and its
 * Approve is the reasoned, forced approval — disabled until the person ticks that they read the
 * gaps (engine acceptance_notice; decisions.transition refuses anything else). A met card
 * approves as before.
 */
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { $, mount, unmount } from "./_helpers/live-render";
import { DecisionActions, decisionCardLines } from "../app/decision-inbox-ui";
import type { DecisionFeedItem } from "../lib/decisions";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ refresh: vi.fn(), push: vi.fn(), replace: vi.fn() }),
  useSearchParams: () => new URLSearchParams(window.location.search),
  usePathname: () => "/",
}));
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
(globalThis as Record<string, unknown>).React = React;
afterEach(() => { unmount(); vi.unstubAllGlobals(); });

const notMet = { verdict: "not_met", met: false, gaps: 2, words: "Not met · 2 gaps", needs_ack: true,
                 workflow_run_id: "wfr_live2" };
const card = (acceptance: Record<string, unknown>, offers: unknown[]) => ({
  id: "dec_prod", status: "pending", question: "Production — Lumen Pay tenant onboarding (corrected)",
  recommendation: { capability: "promote_config", step_label: "Production", workflow_run_id: "wfr_live2",
                    acceptance },
  allowedActions: offers,
}) as unknown as DecisionFeedItem;

describe("the production card carries the run's Acceptance verdict", () => {
  it("says Not met · 2 gaps, amber (a person decides, not a failure), with the run report one press away", () => {
    const lines = decisionCardLines(card(notMet, []), "p1");
    expect(lines.phrases).toContain("Acceptance: Not met · 2 gaps");
    expect(lines.tone).toBe("warn");
    const link = lines.links.find((l) => l.testid === "decision-link-acceptance-report");
    expect(link?.label).toBe("Run report");
    expect(link?.href).toContain("wfr=wfr_live2");
  });

  it("a met run says Met and is not red", () => {
    const lines = decisionCardLines(card({ ...notMet, verdict: "met", met: true, gaps: 0, words: "Met",
                                           needs_ack: false }, []), "p1");
    expect(lines.phrases).toContain("Acceptance: Met");
    expect(lines.tone).not.toBe("bad");
  });

  it("Approve stays disabled until the person ticks that they read the gaps and says why", async () => {
    const d = card(notMet, [
      { action: "approve", label: "Approve with the gaps", tone: "reject", effect: "…", needs: "note" },
      { action: "reject", label: "Reject", tone: "reject", effect: "" }]);
    await mount(<DecisionActions decision={d} projectId="p1" actorId="ceo" />);
    const ack = $('[data-testid="decision-ack-gaps"]')!;
    expect(ack.textContent).toContain("2 acceptance gaps");
    const approve = $('[data-testid="decision-approve"]') as HTMLButtonElement;
    expect(approve.disabled).toBe(true);
    expect(($('input[name="force"]') as HTMLInputElement).value).toBe("true");
    const box = ack.querySelector("input[type=checkbox]") as HTMLInputElement;
    const { act } = await import("react");
    await act(async () => { box.click(); });
    // The reason is required too: ticked alone, Approve still waits.
    expect(($('[data-testid="decision-approve"]') as HTMLButtonElement).disabled).toBe(true);
    const note = $('[data-testid="decision-reason"]') as HTMLTextAreaElement;
    expect(note.required).toBe(true);
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(note, "Known gap, tracked");
      note.dispatchEvent(new Event("input", { bubbles: true }));
    });
    expect(($('[data-testid="decision-approve"]') as HTMLButtonElement).disabled).toBe(false);
  });
});
