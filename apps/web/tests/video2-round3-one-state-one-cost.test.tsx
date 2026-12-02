/**
 * Video 2, round 3 (change #30): every surface says one state and one cost.
 * - A suite that failed with no counts reads "failed", never "✗ passed".
 * - The change page's builder line reads the server's spend label ("$0.53 included"), not its own
 *   sum of the build's usage counter ("$0.51").
 * - The benchmark row says included spend as included, never "Model cost $0.00".
 */
import { describe, expect, it } from "vitest";

import { suiteFailed, suiteWords } from "../app/validation/checks-rows";
import { agentSpend } from "../app/changes/[projectId]/[number]/review-panes";
import { benchmarkRows, type Benchmark } from "../app/run-report-ui";

describe("one verdict per suite", () => {
  it("never says passed beside a failed mark", () => {
    const t = { ok: false, failed: null, passed: null };
    expect(suiteFailed(t)).toBe(true);
    expect(suiteWords(t)).toBe("failed");
    expect(suiteWords({ ok: false, failed: 2, passed: 5 })).toBe("2 failed · 5 passed");
    expect(suiteWords({ ok: true, passed: 7 })).toBe("7 passed");
  });
});

describe("one cost", () => {
  it("the builder line uses the server's label", () => {
    expect(agentSpend({ cost_usd: 0.51, cost_label: "$0.53 included" })).toBe(" · $0.53 included");
    expect(agentSpend({ cost_usd: 0, cost_label: null })).toBe("");
  });

  it("the benchmark row says included spend as included", () => {
    const b = { scenario: null, stack: null, source_commit: null, models: [], run_id: "wfr_x", result: null,
                pr_url: null, tests_passed: null, tests_total: null, human_approvals: 0, manual_interventions: 0,
                elapsed_minutes: 27, model_cost_usd: 0, model_cost_label: "$0.53 included", retries: 0,
                deployment_smoke_test: "not-run" } as Benchmark;
    expect(benchmarkRows(b).find(([k]) => k === "Model cost")?.[1]).toBe("$0.53 included");
  });
});
