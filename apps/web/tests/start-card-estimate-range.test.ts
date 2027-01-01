/**
 * THE START CARD'S ESTIMATE RANGE (G10).
 *
 * The code-task start card (New work) said "≈ $3" — one number, read from the median of past
 * runs — and nothing at all before a project's first run. An estimate is a range, not a point:
 * the engine now sends `usd_low`/`usd_high` (this project's runs, or the static pricing-table
 * fallback before it has any), and the card's one cost line reads "Estimated: $0.40–$1.80".
 *
 * ONE RULE for the words (`estimateRangeWords`), pinned here with the parse that carries the
 * range and the card's use of it.
 */
import { describe, expect, it } from "vitest";

import { estimateRangeWords, parseWorkPlan } from "../lib/project-experience";

import { codeOnly } from "./_helpers/source";

describe("the estimate range's words", () => {
  it("says the range when the plan carries one", () => {
    expect(estimateRangeWords({ usd: 1, usd_low: 0.4, usd_high: 1.8 })).toBe("Estimated: $0.40–$1.80");
  });

  it("keeps cents under $10 and rounds whole dollars from there", () => {
    expect(estimateRangeWords({ usd: 5, usd_low: 2, usd_high: 11.4 })).toBe("Estimated: $2.00–$11");
  });

  it("falls back to the bare median when no range came (an older engine)", () => {
    expect(estimateRangeWords({ usd: 3 })).toBe("≈ $3");
    expect(estimateRangeWords({ usd: 3, usd_low: null, usd_high: null })).toBe("≈ $3");
  });

  it("says nothing with no cost at all", () => {
    expect(estimateRangeWords(null)).toBe("");
    expect(estimateRangeWords({ usd: null })).toBe("");
  });
});

describe("the plan parse carries the range", () => {
  it("reads usd_low and usd_high from the engine's estimate", () => {
    const plan = parseWorkPlan({ kind: "feature", estimate: { minutes: 25, minutes_basis: "history", minutes_runs: 3, usd: 1, usd_runs: 3, usd_low: 0.4, usd_high: 1.8 } });
    expect(plan.estimate).toMatchObject({ usd: 1, usd_low: 0.4, usd_high: 1.8 });
  });

  it("an engine without the range still parses (null, never NaN)", () => {
    const plan = parseWorkPlan({ kind: "feature", estimate: { minutes: 25, minutes_runs: 3, usd: 3, usd_runs: 3 } });
    expect(plan.estimate).toMatchObject({ usd: 3, usd_low: null, usd_high: null });
  });
});

describe("the start card uses the one rule", () => {
  it("New work's cost line is estimateRangeWords, not its own arithmetic", () => {
    const card = codeOnly("app/projects/new-work.tsx");
    expect(card).toContain("estimateRangeWords(est)");
  });
});
