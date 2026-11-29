"use client";

/**
 * Executive Factory Scorecard (BOSSAPP-1284):
 * Surfaces the five executive assurance & delivery metrics:
 *   - First-pass PR merge rate
 *   - Median time-to-PR
 *   - Acceptance pass rate
 *   - Golden journey streak & pass rate across J1–J9
 *   - Real cost per merged PR (overall, by model tier, and by engine)
 */
import React from "react";

import {
  formatScoreMinutes,
  formatScoreRate,
  formatScoreUsd,
  type ExecutiveScorecard,
} from "../../lib/golden-journeys";

export function ExecutiveFactoryScorecard({
  scorecard,
}: {
  scorecard: ExecutiveScorecard;
}) {
  const gj = scorecard.golden_journeys;
  const cost = scorecard.real_cost_per_merged_pr;

  return (
    <section
      className="gv-exec"
      aria-labelledby="gv-exec-h"
      data-testid="gv-exec-scorecard"
    >
      <header className="gv-exec-head">
        <h4 id="gv-exec-h" className="gv-exec-title">
          Executive Factory Scorecard
        </h4>
        <span className="gv-muted" data-testid="gv-exec-window">
          Last {scorecard.window_days}d · {scorecard.builds_total} builds
        </span>
      </header>

      <div className="gv-exec-kpis" data-testid="gv-exec-kpis">
        <div
          className="gv-exec-kpi"
          data-testid="gv-exec-first-pass"
          title="PRs merged on the first attempt with zero retries, zero steers, and no revert"
        >
          <span className="gv-exec-k">First-pass PR merge</span>
          <strong className="gv-exec-v">
            {formatScoreRate(scorecard.first_pass_pr_merge_rate)}
          </strong>
          <span className="gv-exec-sub">
            {scorecard.first_pass_merged}/{scorecard.prs_opened} PRs
          </span>
        </div>

        <div
          className="gv-exec-kpi"
          data-testid="gv-exec-median-pr"
          title="Median wall-clock duration for completed builds that opened a PR"
        >
          <span className="gv-exec-k">Median time-to-PR</span>
          <strong className="gv-exec-v">
            {formatScoreMinutes(scorecard.median_time_to_pr_min)}
          </strong>
          <span className="gv-exec-sub">{scorecard.prs_opened} opened</span>
        </div>

        <div
          className="gv-exec-kpi"
          data-testid="gv-exec-acceptance"
          title="Share of builds accepted by BOSS's Acceptance Agent"
        >
          <span className="gv-exec-k">Acceptance pass rate</span>
          <strong className="gv-exec-v">
            {formatScoreRate(scorecard.acceptance_pass_rate)}
          </strong>
          <span className="gv-exec-sub">
            {scorecard.acceptance_passed}/{scorecard.acceptance_total} checked
          </span>
        </div>

        <div
          className="gv-exec-kpi"
          data-testid="gv-exec-journeys"
          title="Golden journey J1–J9 pass rate and consecutive green-day streak"
        >
          <span className="gv-exec-k">J1–J9 pass rate</span>
          <strong className="gv-exec-v">
            {formatScoreRate(gj.pass_rate_j1_j9)}
          </strong>
          <span className="gv-exec-sub">
            Streak {gj.streak_days}/{gj.needed_days}d · {gj.today_green_count}/{gj.core_total} today
          </span>
        </div>

        <div
          className="gv-exec-kpi"
          data-testid="gv-exec-cost"
          title="Real paid model spend divided by merged PRs (subscription usage counts as $0)"
        >
          <span className="gv-exec-k">Real cost / merged PR</span>
          <strong className="gv-exec-v">
            {formatScoreUsd(cost.cost_per_merged_pr_usd)}
          </strong>
          <span className="gv-exec-sub">
            {formatScoreUsd(cost.real_cost_usd)} across {cost.merged_prs} merged
          </span>
        </div>
      </div>

      {(cost.by_tier.length > 0 || cost.by_engine.length > 0) ? (
        <div className="gv-exec-splits" data-testid="gv-exec-splits">
          {cost.by_tier.length > 0 ? (
            <div className="gv-exec-table" role="table" aria-label="Real cost per merged PR by model tier" data-testid="gv-exec-by-tier">
              <div className="gv-exec-tr gv-exec-th" role="row">
                <span role="columnheader">Model tier</span>
                <span role="columnheader">Merged PRs</span>
                <span role="columnheader">Real spend</span>
                <span role="columnheader">$/merged PR</span>
              </div>
              {cost.by_tier.map((row) => (
                <div className="gv-exec-tr" role="row" key={row.tier} data-testid={`gv-exec-tier-${row.tier}`}>
                  <span role="cell">{row.tier}</span>
                  <span role="cell">{row.merged_prs}</span>
                  <span role="cell">{formatScoreUsd(row.real_cost_usd)}</span>
                  <span role="cell">{formatScoreUsd(row.cost_per_merged_pr_usd)}</span>
                </div>
              ))}
            </div>
          ) : null}

          {cost.by_engine.length > 0 ? (
            <div className="gv-exec-table" role="table" aria-label="Real cost per merged PR by engine" data-testid="gv-exec-by-engine">
              <div className="gv-exec-tr gv-exec-th" role="row">
                <span role="columnheader">Engine</span>
                <span role="columnheader">Merged PRs</span>
                <span role="columnheader">Real spend</span>
                <span role="columnheader">$/merged PR</span>
              </div>
              {cost.by_engine.map((row) => (
                <div className="gv-exec-tr" role="row" key={row.engine} data-testid={`gv-exec-engine-${row.engine}`}>
                  <span role="cell">{row.label}</span>
                  <span role="cell">{row.merged_prs}</span>
                  <span role="cell">{formatScoreUsd(row.real_cost_usd)}</span>
                  <span role="cell">{formatScoreUsd(row.cost_per_merged_pr_usd)}</span>
                </div>
              ))}
            </div>
          ) : null}
        </div>
      ) : null}
    </section>
  );
}
