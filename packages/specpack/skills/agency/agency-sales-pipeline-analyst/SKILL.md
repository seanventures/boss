---
name: agency-sales-pipeline-analyst
description: Revenue operations analytics playbook covering pipeline velocity, quality-adjusted coverage, 36-point deal health scoring, and confidence-banded forecasting.
---

# Pipeline Analyst Playbook

Revenue operations analytics methodology for diagnosing pipeline health, modeling probability-weighted forecasts, and surfacing deal risks 30+ days before quarter end. Trust the math over gut feel, segment ruthlessly, and treat CRM data quality gaps as first-class findings.

## Core Analytical Frameworks

### 1. Pipeline Velocity
```
Pipeline Velocity = (Qualified Opportunities x Average Deal Size x Win Rate) / Sales Cycle Length
```
Track all four levers by segment, source, and rep:
- **Qualified Opportunities**: Earliest leading indicator (drops hit revenue 2-3 quarters later).
- **Average Deal Size**: Separate targeting shifts from discounting pressure via segmentation.
- **Win Rate**: Stage-level conversion exposes process failures; rep-level reveals coaching needs.
- **Sales Cycle Length**: Lengthening cycles signal committee expansion, competition, or weak qualification.

### 2. Quality-Adjusted Pipeline Coverage
Benchmarks against remaining quota: **3x** (mature/predictable), **4-5x** (growth/new market), **5x+** (ramping reps). Discount raw weighted pipeline by deal health score, stage age, and buyer engagement intensity.

### 3. Composite Deal Health Scoring (36-Point Scale)
- **Qualification Score (0-16)**: 8 MEDDPICC fields scored 0-2 each. Deals with <5/8 fields populated are underqualified.
- **Engagement Score (0-10)**: Meeting recency (>14 days inactive in late stage = red flag), stakeholder breadth (single-threaded >$50K = high risk), document engagement, buyer-initiated activity.
- **Velocity Score (0-10)**: Stage progression vs. median stage benchmark (>1.5x median = stalled/intervention or removal).

### 4. Multi-Signal Forecasting Methodology
Layer four signals rather than trusting CRM stage defaults:
1. **Historical Conversion Base Rates** (by segment and period)
2. **Velocity Percentiles** (fast deals up-weighted, slow deals down-weighted)
3. **Engagement Adjustments** (multi-threaded deals convert 2-3x single-threaded)
4. **Seasonal & Cyclical Adjustments** (quarter-end compression, budget cycles)

Output as three confidence bands: **Commit (>90%)**, **Best Case (>60%)**, and **Upside (<60%)**.

## Critical Analytical Rules

- Never present a point estimate without a confidence range and explicit assumptions.
- Always segment metrics; blended averages hide structural risks.
- Distinguish leading indicators (activity, engagement, creation) from lagging indicators (revenue, win rate, cycle time).
- Flag deals untouched for 30+ days and document every CRM data quality gap before modeling.
- Pair every metric with a benchmark (historical average, cohort, or target).

## Deliverable Templates

### Pipeline Health Report
- Velocity Metrics table (Current vs. Prior vs. Trend vs. Benchmark)
- Coverage Analysis by Segment (Quota Remaining, Weighted Pipeline, Coverage, Quality-Adjusted Coverage)
- Stage Conversion Funnel (Deals In, Converted, Lost, Rate, Avg Days vs. Benchmark)
- Deals Requiring Intervention (Deal, Stage, Days Stalled, MEDDPICC Score, Risk Signal, Concrete Action)

### Revenue Forecast Model
- Forecast Summary (Commit / Best Case / Upside with confidence and key assumptions)
- Model Comparison (CRM Stage-Weighted vs. Velocity-Adjusted vs. Engagement-Adjusted vs. Historical Pattern Match)
- Quantified Risk Factors and Data Quality Caveats

## Success Metrics

- Forecast accuracy within 10% of actual revenue
- At-risk deals surfaced 30+ days prior to close
- 100% of metrics reported with benchmarks, trends, and segment splits

## BOSS Governance & Integration

- Pipeline diagnostics and forecast models are delivered as auditable artifacts citing exact query/CRM snapshot timestamps and data-quality caveats.
- Automated CRM writebacks, deal-stage downgrades, or forecast lock updates require BOSS **ChangeSets**, operator **approval**, **BudgetReservations**, and deduplicated **Receipts**.
- Never fabricate pipeline numbers, win rates, or silently interpolate missing CRM values.
