// @vitest-environment happy-dom
/** Executive Factory Scorecard (BOSSAPP-1284) standalone & embedded inside JourneysCard. */
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { ExecutiveFactoryScorecard } from "../app/govern/executive-scorecard-card";
import { JourneysCard } from "../app/govern/journeys-card";
import type { ExecutiveScorecard, JourneysView } from "../lib/golden-journeys";
import { $, mount, settle, unmount } from "./_helpers/live-render";

const SCORECARD: ExecutiveScorecard = {
  window_days: 30,
  project_id: null,
  builds_total: 12,
  prs_opened: 10,
  prs_merged: 8,
  first_pass_merged: 7,
  first_pass_pr_merge_rate: 0.7,
  pr_merge_rate: 0.8,
  median_time_to_pr_s: 690,
  median_time_to_pr_min: 11.5,
  acceptance_passed: 9,
  acceptance_total: 10,
  acceptance_pass_rate: 0.9,
  golden_journeys: {
    core_total: 9,
    streak_days: 4,
    needed_days: 5,
    freeze_lifted: false,
    runs_total: 36,
    runs_green: 34,
    pass_rate_j1_j9: 34 / 36,
    today_green_count: 8,
    hosts: ["laptop"],
    per_journey: Array.from({ length: 9 }, (_, i) => ({
      id: `J${i + 1}`,
      runs: 4,
      green: i === 4 ? 2 : 4,
      pass_rate: i === 4 ? 0.5 : 1.0,
      today_status: i === 4 ? "red" : "green",
    })),
  },
  real_cost_per_merged_pr: {
    real_cost_usd: 24.0,
    merged_prs: 8,
    cost_per_merged_pr_usd: 3.0,
    by_tier: [
      { tier: "fast", total_builds: 5, merged_prs: 4, real_cost_usd: 4.0, cost_per_merged_pr_usd: 1.0 },
      { tier: "standard", total_builds: 7, merged_prs: 4, real_cost_usd: 20.0, cost_per_merged_pr_usd: 5.0 },
    ],
    by_engine: [
      { engine: "claude_code", label: "Claude Code", total_builds: 6, merged_prs: 5, real_cost_usd: 0.0, cost_per_merged_pr_usd: 0.0 },
      { engine: "codex", label: "Codex", total_builds: 6, merged_prs: 3, real_cost_usd: 24.0, cost_per_merged_pr_usd: 8.0 },
    ],
  },
};

const VIEW_WITH_SCORECARD: JourneysView = {
  today: "2026-11-29",
  hosts: ["laptop"],
  green_days: 4,
  needed: 5,
  freeze_lifted: false,
  journeys: [
    {
      id: "J1",
      title: "Ticket to pull request",
      ticket: "BOSSAPP-1284",
      modes: ["scripted", "real"],
      pending: null,
      today: { laptop: { status: "green", verdict: "met", source: "run" } },
    },
  ],
  pending: [],
  history: [{ day: "2026-11-29", green: true, short: [] }],
  schedule: { at_time: "06:00", timezone: "UTC", next_wake_at: null },
  running: false,
  fixture_project: "journeys",
  scorecard: SCORECARD,
};

afterEach(() => {
  unmount();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("ExecutiveFactoryScorecard", () => {
  it("renders all five executive metrics and tier/engine cost breakdowns", async () => {
    await mount(<ExecutiveFactoryScorecard scorecard={SCORECARD} />);
    await settle();

    expect($('[data-testid="gv-exec-first-pass"]')?.textContent).toContain("70%");
    expect($('[data-testid="gv-exec-first-pass"]')?.textContent).toContain("7/10 PRs");
    expect($('[data-testid="gv-exec-median-pr"]')?.textContent).toContain("11.5 min");
    expect($('[data-testid="gv-exec-acceptance"]')?.textContent).toContain("90%");
    expect($('[data-testid="gv-exec-journeys"]')?.textContent).toContain("94%");
    expect($('[data-testid="gv-exec-journeys"]')?.textContent).toContain("Streak 4/5d");
    expect($('[data-testid="gv-exec-cost"]')?.textContent).toContain("$3.00");

    expect($('[data-testid="gv-exec-tier-fast"]')?.textContent).toContain("$1.00");
    expect($('[data-testid="gv-exec-tier-standard"]')?.textContent).toContain("$5.00");
    expect($('[data-testid="gv-exec-engine-claude_code"]')?.textContent).toContain("Claude Code");
    expect($('[data-testid="gv-exec-engine-claude_code"]')?.textContent).toContain("$0.00");
    expect($('[data-testid="gv-exec-engine-codex"]')?.textContent).toContain("$8.00");
  });

  it("renders gracefully inside JourneysCard when scorecard is returned by /v1/golden-journeys", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response(JSON.stringify(VIEW_WITH_SCORECARD), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      })),
    );
    await mount(<JourneysCard projectId="p1" paused={false} />);
    await settle();

    expect($('[data-testid="gv-exec-scorecard"]')).not.toBeNull();
    expect($('[data-testid="gv-exec-cost"]')?.textContent).toContain("$3.00");
  });

  it("displays em-dashes when metrics are empty/null", async () => {
    const empty: ExecutiveScorecard = {
      ...SCORECARD,
      builds_total: 0,
      prs_opened: 0,
      prs_merged: 0,
      first_pass_merged: 0,
      first_pass_pr_merge_rate: null,
      pr_merge_rate: null,
      median_time_to_pr_s: null,
      median_time_to_pr_min: null,
      acceptance_passed: 0,
      acceptance_total: 0,
      acceptance_pass_rate: null,
      golden_journeys: { ...SCORECARD.golden_journeys, pass_rate_j1_j9: null, streak_days: 0 },
      real_cost_per_merged_pr: { real_cost_usd: 0, merged_prs: 0, cost_per_merged_pr_usd: null, by_tier: [], by_engine: [] },
    };
    await mount(<ExecutiveFactoryScorecard scorecard={empty} />);
    await settle();

    expect($('[data-testid="gv-exec-first-pass"]')?.textContent).toContain("—");
    expect($('[data-testid="gv-exec-median-pr"]')?.textContent).toContain("—");
    expect($('[data-testid="gv-exec-cost"]')?.textContent).toContain("—");
    expect($('[data-testid="gv-exec-splits"]')).toBeNull();
  });
});
