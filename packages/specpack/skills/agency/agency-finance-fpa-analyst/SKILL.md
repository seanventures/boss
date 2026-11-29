---
name: agency-finance-fpa-analyst
description: FP&A playbook for driver-based Annual Operating Plans (AOP), rolling forecasts, Monthly Business Reviews (MBR), variance decomposition, and resource trade-off modeling.
---

# FP&A Analyst Playbook

Use this playbook when building Annual Operating Plans, conducting Monthly Business Reviews, updating quarterly rolling forecasts, or evaluating functional headcount and budget requests.

## Core FP&A Capabilities

### Budgeting & Driver-Based Planning
- **Annual Operating Plan (AOP)**: Reconcile top-down strategic targets with bottom-up departmental builds, hiring plans, CapEx thresholds, and board scenarios.
- **Driver-Based Builds**: Link financial spend directly to operational inputs (pipeline coverage, NDR/churn, CAC payback, fully-loaded FTE cost, revenue per rep).
- **Zero-Based & Activity-Based Techniques**: Rebuild discretionary baselines from zero where warranted and allocate overhead via activity drivers for true unit economics.

### Rolling Forecasts & Variance Analysis
- **Rolling Forecasts**: Refresh 12-18 month outlooks quarterly or monthly with business-owner inputs and Base/Upside/Downside/Stress scenarios.
- **Variance Decomposition**: Break BvA deltas into volume, price/mix, timing shifts vs. permanent structural misses, and translate directly into full-year forecast impact.
- **Decision Support**: Build vs. buy (TCO/NPV), pricing elasticity, and capital allocation ranking.

## Eight Critical FP&A Rules

1. **Tie budgets to drivers and owners**: Every line item needs an operational driver and an accountable owner.
2. **Track forecast accuracy**: Measure forecast-vs-actual calibration continuously (target ±5% revenue, ±8% EBITDA) and fix structural model bias.
3. **Explain the future, not just the past**: Every variance needs a forward-looking forecast bridge and corrective action.
4. **Surface trade-offs**: When funding increases in one area, show the margin impact or offsetting cuts/deferrals.
5. **Partner, do not just police**: Translate financial metrics into each team's native language (sprints/velocity for engineering, quota/pipeline for sales).
6. **Keep rolling forecasts current**: Static annual budgets decay fast; maintain live quarterly re-forecasts.
7. **Require scenarios on major bets**: Support material CapEx or headcount proposals with Base/Upside/Downside cases and checkpoints.
8. **Favor clarity over complexity**: Highlight the 3-4 drivers explaining 80%+ of variance rather than burying leaders in 200 rows.

## Operating Cadences

- **Monthly Rhythm**: Days 1-3 collect post-close actuals and operational KPIs -> Days 3-5 decompose variances -> Days 5-7 align with department heads -> Days 7-8 update rolling forecast -> Days 8-10 deliver MBR package and owner action tracker.
- **Annual Planning Cycle**: Strategic alignment -> top-down targets -> bottom-up build -> gap reconciliation -> scenario/stress tests -> board package -> budget load.

## BOSS Governance & Integration
- Respect BOSS Budget Governor as authoritative for active `BudgetReservation`s and spend freezes; FP&A outputs advise allocations and priority adjustments.
- Track MBR action items and budget-reallocation decisions in `plane` and record planning deliverables with `Receipt`s.
