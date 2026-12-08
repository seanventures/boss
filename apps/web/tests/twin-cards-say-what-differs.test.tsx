// @vitest-environment happy-dom
/**
 * TWO CARDS THAT READ THE SAME SAY WHAT TELLS THEM APART (re-walk 3 Q-8; lib/attention-twins).
 * Infra › Fleet showed two "Deploy helpdesk-ai-v3 to staging? · Gate · 29d" cards (two
 * decisions) with nothing to tell them apart. Each twin now carries the first fact that differs
 * (run, step, detail, the minute it was asked), else its place in the set with its id; every list
 * of AttentionCards passes it.
 */
import { readdirSync, readFileSync, statSync } from "node:fs";
import { join, relative } from "node:path";
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { parseAttention } from "../lib/agents-live-board";
import { twinNotes } from "../lib/attention-twins";
import { $$, mount, unmount } from "./_helpers/live-render";

vi.mock("next/navigation", () => ({ useRouter: () => ({ refresh: vi.fn(), push: vi.fn(), replace: vi.fn() }) }));
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
const { NeedsYou } = await import("../app/infra/kit");

const gate = (id: string, extra: Record<string, unknown> = {}) => parseAttention({
  id, kind: "approval", decision_kind: "workflow_gate", decision_id: id,
  title: "Deploy helpdesk-ai-v3 to staging?", detail: "", at: "2026-11-09T10:15:00Z", ...extra,
});

afterEach(() => unmount());

describe("twin cards", () => {
  it("a card with no twin gets no note", () => {
    const notes = twinNotes([gate("dec_a"), gate("dec_b", { title: "Deploy billing to prod?" })]);
    expect(notes.size).toBe(0);
  });

  it("twins raised by different sources say who raised them", () => {
    const notes = twinNotes([
      gate("dec_a", { detail: "same" }),
      gate("dec_b", { detail: "same" }),
    ].map((g, i) => ({ ...g, source: i ? "Nightly deploy" : "Manual deploy" })));
    expect(notes.get("dec_a")?.text).toBe("From Manual deploy");
    expect(notes.get("dec_b")?.text).toBe("From Nightly deploy");
  });

  it("twins asked at different times say when, to the minute", () => {
    const notes = twinNotes([gate("dec_a"), gate("dec_b", { at: "2026-11-09T11:40:00Z" })]);
    expect(notes.get("dec_a")?.text).toBe("Asked 2026-11-09 10:15 UTC");
    expect(notes.get("dec_b")?.text).toBe("Asked 2026-11-09 11:40 UTC");
  });

  it("twins with nothing else different are numbered, their decision id in the tooltip", () => {
    const notes = twinNotes([gate("dec_94eaf135"), gate("dec_10fda693")]);
    expect(notes.get("dec_94eaf135")?.text).toBe("1 of 2");
    expect(notes.get("dec_10fda693")?.text).toBe("2 of 2");
    expect(notes.get("dec_10fda693")?.title).toContain("dec_10fda693");
  });

  it("Infra's Needs you draws the note on each twin", async () => {
    await mount(<NeedsYou items={[gate("dec_a"), gate("dec_b", { at: "2026-11-09T11:40:00Z" })]}
                          projectId="p1" actor="ceo" onRefresh={() => {}} testId="inf-needs" />);
    const notes = $$('[data-testid="ag-att-twin"]').map((n) => n.textContent);
    expect(notes).toEqual([", Asked 2026-11-09 10:15 UTC", ", Asked 2026-11-09 11:40 UTC"]);
  });

  it("every list of AttentionCards passes the twin note", () => {
    const root = join(__dirname, "..", "app");
    const files = (function walk(dir: string): string[] {
      return readdirSync(dir).flatMap((n) => {
        const p = join(dir, n);
        return statSync(p).isDirectory() ? walk(p) : /\.tsx$/.test(n) ? [p] : [];
      });
    })(root);
    const missing: string[] = [];
    for (const f of files) {
      const src = readFileSync(f, "utf8");
      for (const m of src.matchAll(/<AttentionCard\b[^>]*?\/>/gs)) {
        // Command Center draws one item per row, opened by its own title line: not a card list.
        if (relative(root, f) === "command-center/cards.tsx") continue;
        if (!/\btwin=/.test(m[0])) missing.push(relative(root, f));
      }
    }
    expect(missing).toEqual([]);
  });
});
