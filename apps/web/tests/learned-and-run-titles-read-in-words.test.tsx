// @vitest-environment happy-dom
/**
 * RE-WALK 4 R4-16 / R4-17: engine text read as the engine wrote it.
 *   R4-16  "Learned so far" showed "round_cap", ": steer", ": fix_app", and a decision's question
 *          cut mid-word ("…gets it going aga: steer").
 *   R4-17  the no-success card read "stopped: Stopped at Deploy." and a run title "(urgent 1h, hi".
 * One rule (lib/plain-ids healCut / learnedTitle) on every surface that draws them.
 */
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { LearnedStrip } from "../app/knowledge/learned-strip";
import { stoppedClause } from "../app/projects/run-cards";
import { cutQuestion, healCut, learnedTitle } from "../lib/plain-ids";
import { runName, type RunRow } from "../lib/project-experience";
import { FX, mockKgFetch } from "./_helpers/kg-fetch";
import { $$, mount, unmount } from "./_helpers/live-render";

vi.mock("next/navigation", () => ({ useRouter: () => ({ refresh: vi.fn(), push: vi.fn() }), usePathname: () => "/", useSearchParams: () => new URLSearchParams() }));
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
afterEach(() => { unmount(); vi.unstubAllGlobals(); });

// A question the engine cut at 120 characters, mid-word.
const Q120 = "The build has failed its gates three times in a row and the agent keeps retrying a change, so now what gets it going aga";

describe("R4-16: Learned so far reads in words", () => {
  it("a decision's cut question ends on a whole word, the chosen key is words, reasons are words", () => {
    expect(Q120).toHaveLength(120);
    const t = learnedTitle(`${Q120}: steer`, "decision");
    expect(t).toMatch(/what gets it going…: chose steer the build$/);
    expect(t).not.toMatch(/\baga\b/);
    expect(learnedTitle("supervisor chose fix_app for run crun_1343da4a350647aa: round_cap", "decision"))
      .toBe("supervisor chose fix the app for build 1343da4a: chose the repair-round cap");
    expect(learnedTitle("Admin routes are never exposed to tenants", "decision")).toBe("Admin routes are never exposed to tenants");
  });

  it("only a decision's own engine keys are rewritten: ordinary items and prose are left as written", () => {
    // A decision whose chosen option is not an engine key keeps it.
    expect(learnedTitle("Default branch: main", "decision")).toBe("Default branch: main");
    // Any other kind is never rewritten (only its run ids read as words).
    expect(learnedTitle("Default branch: main", "fact")).toBe("Default branch: main");
    expect(learnedTitle("Retry gate: fix_app", "fact")).toBe("Retry gate: fix_app");
    expect(learnedTitle("Set retry_count in config_loader before deploy", "root_cause")).toBe("Set retry_count in config_loader before deploy");
    expect(learnedTitle("Precedent: run crun_1343da4a350647aa failed on round_cap", "precedent")).toBe("Precedent: build 1343da4a failed on round_cap");
    // In a decision, snake_case prose that is not an engine key stays too.
    expect(learnedTitle("Should retry_count rise after round_cap: steer", "decision")).toBe("Should retry_count rise after the repair-round cap: chose steer the build");
  });

  it("the strip draws the words and keeps the stored title in the tooltip", async () => {
    const base = FX.live.learnings[0];
    const note = (id: string, title: string) => ({ ...base, node: { ...base.node, id }, learning_kind: "decision", title });
    mockKgFetch({ "/view/live$": { body: { ...FX.live, learnings: [note("kgn_a", `${Q120}: steer`), note("kgn_b", "Retry gate: fix_app")], rules: [], edges: [], active_runs: 0 } } });
    await mount(<LearnedStrip projectId="p" actor="ceo" runId="r1" live={false} />);
    const text = $$('[data-testid="kg-learned-title"]').map((e) => e.textContent ?? "").join(" | ");
    expect(text).not.toMatch(/round_cap|fix_app|: steer\b|\baga\b/);
    expect(text).toContain("Retry gate: chose fix the app");
    const item = $$('[data-testid="kg-learned-item"]').find((e) => e.textContent?.includes("Retry gate"))!;
    expect(item.getAttribute("title")).toContain("Retry gate: fix_app");
  });
});

describe("R4-16 (re-walk 5): a stored question cut at any length ends on a whole word", () => {
  // The engine stored question[:120] and then collapsed its spaces, so the walk's titles were
  // shorter than 120 and the length rule missed them.
  const FULL = "The build has failed its gates three times and the agent keeps  retrying a change, so now what gets it going again, and who decides";
  const cutAt = (n: number) => FULL.slice(0, n).replace(/\s+/g, " ");
  it("with the decision's full question: a mid-word cut loses its partial word", () => {
    const part = cutAt(FULL.indexOf("again") + 3);
    expect(part.endsWith("aga")).toBe(true);
    expect(part.length).not.toBe(120);
    expect(learnedTitle(`${part}: steer`, "decision", FULL)).toMatch(/what gets it going…: chose steer the build$/);
  });
  it("a cut on a comma drops the comma: never 'again,:'", () => {
    const part = cutAt(FULL.indexOf("again,") + "again,".length);
    const t = learnedTitle(`${part}: fix_app`, "decision", FULL);
    expect(t).toMatch(/going again…: chose fix the app$/);
    expect(t).not.toContain(",:");
    // Without the full question, a stray comma before the colon still goes.
    expect(learnedTitle(`${part}: fix_app`, "decision")).not.toContain(",:");
  });
  it("a whole question, a person's own title and the engine's new word-cut titles are left as written", () => {
    expect(learnedTitle("Which branch should ship?: steer", "decision", "Which branch should ship?")).toBe("Which branch should ship?: chose steer the build");
    expect(learnedTitle("Default branch: main", "decision", "Default branch")).toBe("Default branch: main");
    expect(cutQuestion("so now what gets it going…", FULL)).toBe("so now what gets it going…");
    expect(learnedTitle("Make login faster (idempotent: steer", "decision", "Make login faster (idempotent")).toBe("Make login faster (idempotent: chose steer the build");
  });
  it("the strip uses each decision's own question", async () => {
    const base = FX.live.learnings[0];
    const part = cutAt(FULL.indexOf("again") + 3);
    const note = { ...base, node: { ...base.node, id: "kgn_q" }, learning_kind: "decision", title: `${part}: steer`, detail: { question: FULL, chosen: "steer" } };
    mockKgFetch({ "/view/live$": { body: { ...FX.live, learnings: [note], rules: [], edges: [], active_runs: 0 } } });
    await mount(<LearnedStrip projectId="p" actor="ceo" runId="r1" live={false} />);
    const text = $$('[data-testid="kg-learned-title"]').map((e) => e.textContent ?? "").join(" | ");
    expect(text).toContain("gets it going…: chose steer the build");
    expect(text).not.toMatch(/\baga\b/);
  });
});

describe("R4-17: the no-success card says where once, in whole words", () => {
  const row = (over: Partial<RunRow>): RunRow => ({ bucket: "stopped", stopped_at: { step_id: "deploy", name: "Deploy", state: "stopped", sub: "Stopped at Deploy", index: 2, of: 2 }, ...over } as RunRow);
  it("stopped once, with a reason when the run gives one, never twice", () => {
    expect(stoppedClause(row({}))).toBe("stopped at Deploy");
    expect(stoppedClause(row({ bucket: "failed", stopped_at: { step_id: "t", name: "Test", state: "failed", sub: "3 failing.", index: 1, of: 2 } }))).toBe("stopped at Test: 3 failing");
    expect(stoppedClause(row({ stopped_at: null }))).toBe("did not finish");
  });
  it("a title cut mid-word or inside a bracket ends on whole words with an ellipsis; a whole title is untouched", () => {
    const br80 = "Dashboard page for the helpdesk tickets with SLA badge per ticket (urgent 1h, hi";
    expect(br80).toHaveLength(80);
    expect(runName({ title: br80, label: "x" })).toBe("Dashboard page for the helpdesk tickets with SLA badge per ticket…");
    const at80 = "Add a small React dashboard page that lists the open tickets by priority and sta";
    expect(at80).toHaveLength(80);
    expect(runName({ title: at80, label: "x" })).toBe("Add a small React dashboard page that lists the open tickets by priority and…");
    expect(runName({ title: "Add SLA timers (P1) to tickets", label: "x" })).toBe("Add SLA timers (P1) to tickets");
    expect(healCut("Fine as it is")).toBe("Fine as it is");
  });
  it("a title that was never cut is never cut, unclosed bracket or not", () => {
    expect(healCut("Add retry to webhook sender (idempotent")).toBe("Add retry to webhook sender (idempotent");
    expect(healCut("Make login faster :(")).toBe("Make login faster :(");
    expect(runName({ title: "Add retry to webhook sender (idempotent", label: "x" })).toBe("Add retry to webhook sender (idempotent");
    expect(runName({ title: "Make login faster :(", label: "x" })).toBe("Make login faster :(");
    // Exactly 80 long but ending on punctuation: a whole title, not a cut.
    const whole80 = "Make the login page load faster for people on slow mobile networks, please! (P1)";
    expect(whole80).toHaveLength(80);
    expect(healCut(whole80)).toBe(whole80);
  });
});

describe("R4-16 (re-walk 6): a stored question cut at a length nobody recorded", () => {
  const CUT = "Run crun_1343da4a350647aa0b1c2d3e has stopped making progress (round_cap). Choose the ONE next action that gets it going aga";
  const FULL = "Run crun_1343da4a350647aa0b1c2d3e has stopped making progress (round_cap). Choose the ONE next action that gets it going again, or stops it cleanly, from the evidence in the context.";
  it("heals from the statement's quoted question when detail.question holds only the chosen key", () => {
    const t = learnedTitle(`${CUT}: steer`, "decision", "steer", `Decided steer for “${FULL}”: the gates repeat`);
    expect(t).toBe("build 1343da4a has stopped making progress (the repair-round cap). Choose the ONE next action that gets it going…: chose steer the build");
  });
  it("with no source at all, a long question ending inside a word ends on its last whole word", () => {
    const t = learnedTitle(`${CUT}: steer`, "decision", null, null);
    expect(t).toMatch(/gets it going…: chose steer the build$/);
    expect(t).not.toMatch(/\baga\b/);
  });
  it("short or punctuated decision questions, and whole ones, stay as written", () => {
    expect(learnedTitle("Default branch: main", "decision")).toBe("Default branch: main");
    expect(learnedTitle(`${FULL.slice(0, -1)}?: steer`, "decision")).toContain("from the evidence in the context?: chose steer the build");
    expect(learnedTitle(`${FULL}: steer`, "decision", FULL)).toContain("from the evidence in the context.: chose steer the build");
  });
});
