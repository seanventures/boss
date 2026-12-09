// @vitest-environment happy-dom
/**
 * AN APPROVAL CARD SAYS ONE VERDICT, IN THE RIGHT COLOUR (video 2, production deploy, tier 3).
 *
 * The card was red edge to edge, had two Approve buttons, said "I've read the 0 gaps" beside
 * "Not accepted · 1 open finding", listed the requester's other account among the approvers,
 * had a bare "…", and its Details said "0 of 0 must-haves open", a follow-up that did not exist,
 * a raw bundle sha and "Why: Approve before 'Production' runs.". Each is fixed for every card kind.
 */
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { $, $$, mount, unmount } from "./_helpers/live-render";
import {
  DecisionActions, acceptanceOf, cardToneClass, decisionCardLines, isFillerReason, plainActionLine, reasonInWords,
} from "../app/decision-inbox-ui";
import { isTechnicalField } from "../app/action-preview";
import { acceptanceVerdict, cardAcceptanceOf, cardLine, verdictSummary } from "../lib/acceptance";
import { approverList, parseSeparation, type DecisionFeedItem } from "../lib/decisions";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ refresh: vi.fn(), push: vi.fn(), replace: vi.fn() }),
  useSearchParams: () => new URLSearchParams(window.location.search),
  usePathname: () => "/",
}));
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
(globalThis as Record<string, unknown>).React = React;
afterEach(() => { unmount(); });

// The engine's notice for a run whose 11 must-haves are met but one finding is open.
const FINDING = { verdict: "not_met", met: false, gaps: 0, open: 1, findings: 1, needs_ack: true,
                  words: "Not accepted · 1 open finding", must_haves: { met: 11, total: 11 },
                  workflow_run_id: "wfr_9", check_id: "acc_9" };
const card = (acceptance: Record<string, unknown>, offers: unknown[] = []) => ({
  id: "dec_prod", status: "pending", question: "Production — HelpDesk", riskTier: 3,
  recommendation: { capability: "deploy", step_label: "Production", workflow_run_id: "wfr_9",
                    app_name: "HelpDesk", environment: "production", acceptance },
  allowedActions: offers,
}) as unknown as DecisionFeedItem;
const OFFERS = [
  { action: "approve", label: "Approve with the gaps", tone: "reject", effect: "…", needs: "note" },
  { action: "reject", label: "Reject", tone: "reject", effect: "" },
  { action: "delegate", label: "Hand to someone else", tone: "neutral", effect: "", needs: "delegate_to" },
];

describe("one verdict, one number", () => {
  it("the checkbox counts what the header counts", () => {
    const a = acceptanceOf(card(FINDING).recommendation)!;
    expect(a.words).toBe("Not accepted · 1 open finding");
    expect(a.gaps).toBe(1);
    expect(a.noun).toBe("open finding");
  });
  it("an older notice without `open` still reads its number from its words", () => {
    const old = { verdict: "not_met", met: false, gaps: 0, needs_ack: true, words: "Not accepted · 3 open findings" };
    expect(acceptanceVerdict(old)!.open).toBe(3);
    expect(acceptanceOf({ acceptance: old })!.gaps).toBe(3);
  });
  it("Details never says 0 of 0 beside Not accepted: cardLine reads the same verdict", () => {
    const c = cardAcceptanceOf({ acceptance: FINDING })!;
    expect(cardLine(c).lead).toBe("11 of 11 must-haves met · 1 open finding (a person decides)");
    expect(cardLine(c).lead).not.toMatch(/0 of 0/);
    // A notice with no must-haves listed says what it knows, never "0 of 0".
    const bare = cardAcceptanceOf({ acceptance: { ...FINDING, must_haves: undefined } })!;
    expect(cardLine(bare).lead).toBe("1 open finding (a person decides)");
    expect(verdictSummary(acceptanceVerdict({ ...FINDING, must_haves: undefined })!)).not.toMatch(/0 of 0/);
  });
});

describe("colour by meaning", () => {
  it("known gaps are amber; a failure is red; ready is plain", () => {
    expect(decisionCardLines(card(FINDING), "p1").tone).toBe("warn");
    expect(cardToneClass("warn")).toBe(" dq-card-warn");
    expect(cardToneClass("bad")).toBe(" dq-card-bad");
    expect(cardToneClass("ok")).toBe("");
    expect(cardToneClass("plain")).toBe("");
    const refusal = { ...card(FINDING), kind: "refusal", guidance: { what_to_do: "Raise the cap" } } as unknown as DecisionFeedItem;
    expect(decisionCardLines(refusal, "p1").tone).toBe("bad");
  });
});

describe("one approve flow", () => {
  it("draws the tick, a required reason and ONE primary Approve; Reject is outlined; More is labelled", async () => {
    await mount(<DecisionActions decision={card(FINDING, OFFERS)} projectId="p1" actorId="ceo" compact />);
    expect($('[data-testid="decision-ack-gaps"]')!.textContent).toContain("I've read the 1 open finding");
    const approves = $$("button").filter((b) => /approve/i.test(b.textContent || ""));
    expect(approves.length).toBe(1);
    expect(approves[0].className).toContain("dq-btn approve");
    expect($('[data-testid="decision-reasoned-toggle"]')).toBeNull();
    expect(($('[data-testid="decision-reason"]') as HTMLTextAreaElement).required).toBe(true);
    expect($('[data-testid="decision-reject"]')!.className).toMatch(/^dq-btn reject\b/);
    const more = $('[data-testid="decision-more-actions"] > summary')!;
    expect(more.textContent).toContain("More");
    expect(more.getAttribute("title")).toMatch(/^More answers: .*hand to someone else/);
  });
});

describe("who can approve", () => {
  it("is each person once, three shown, the rest counted", () => {
    expect(approverList(["Ana Diaz", "ana diaz", "Raj Patel", "Lee Wong", "Kim Ito", "Sam Roe", ""]))
      .toEqual({ shown: ["Ana Diaz", "Raj Patel", "Lee Wong"], more: 2, rest: ["Kim Ito", "Sam Roe"] });
    expect(approverList(["Ana Diaz"]).more).toBe(0);
  });
  it("parses the engine's eligible list", () => {
    const sep = parseSeparation({ rule: "x", category: "production", approvers_words: "Who can approve: …",
      approvers: { holders: ["Ana Diaz", "Raj Patel"], seat_words: "the CEO or CAO seat" } });
    expect(sep?.approvers).toEqual({ holders: ["Ana Diaz", "Raj Patel"], seatWords: "the CEO or CAO seat", seats: [], vacant: [], href: "" });
    // No eligible holder is kept too (parity 2026-12-08): that is when the card says Name one.
    expect(parseSeparation({ rule: "x", category: "production",
      approvers: { holders: [], seats: ["ceo", "cao"], vacant: ["cao"], href: "/identity/seats", seat_words: "the CEO or CAO seat" } })?.approvers)
      .toEqual({ holders: [], seatWords: "the CEO or CAO seat", seats: ["ceo", "cao"], vacant: ["cao"], href: "/identity/seats" });
  });
});

describe("the Details panel in plain words", () => {
  it("says what the deploy does, folds ids, drops the filler why", () => {
    expect(plainActionLine(card(FINDING).recommendation)).toBe("Deploys HelpDesk to production.");
    expect(plainActionLine({ capability: "notify", environment: "production" })).toBe("");
    expect(isTechnicalField({ name: "bundle_sha256", label: "Bundle sha256", value: "ab12" })).toBe(true);
    expect(isTechnicalField({ name: "deployment_id", label: "Deployment id", value: "dep_1" })).toBe(true);
    expect(isTechnicalField({ name: "environment", label: "Environment", value: "production" })).toBe(false);
    expect(isFillerReason("Approve before 'Production' runs.")).toBe(true);
    // The words stay as written; only the card's Why line leaves the filler out.
    expect(reasonInWords("Approve before 'Production' runs.")).toBe("Approve before 'Production' runs.");
    expect(isFillerReason("Approve before 'Production' runs. It calls the gateway.")).toBe(false);
  });
});
