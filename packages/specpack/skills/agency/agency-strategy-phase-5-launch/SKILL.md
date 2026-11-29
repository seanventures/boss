---
name: agency-strategy-phase-5-launch
description: "Phase 5 launch and growth playbook orchestrating T-7 pre-launch prep, T-0 blue-green deployment and multi-channel rollout, T+1 to T+14 optimization, and launch gate verification."
---

# Phase 5 Playbook — Launch & Growth

> **Duration**: 2-4 weeks (T-7 to T+14) | **Agents**: 12 | **Gate Keepers**: Studio Producer + Analytics Reporter

Coordinate production deployment and multi-channel go-to-market execution simultaneously while protecting system stability.

## Pre-Conditions

- Phase 4 Quality Gate passed (`Reality Checker: READY`)
- Production deployment plan approved and marketing pipeline ready

## Launch Timeline

### T-7: Pre-Launch Preparation (Parallel)
- **Content & Growth**: `Content Creator` (launch posts, landing pages, email sequences), `Social Media Strategist` (cross-platform schedule, influencers), `Growth Hacker` (viral/referral loops, funnel tracking, acquisition budgets), `App Store Optimizer` (store listing/review if mobile).
- **Technical & Ops**: `DevOps Automator` (blue-green deployment, verified rollback, feature flags), `Infrastructure Maintainer` (10x autoscaling, alert thresholds, DR & incident runbook), `Project Shepherd` (launch checklist and stakeholder comms).

### T-1: Launch Eve Final Checklist
Verify Technical (blue-green, rollback, autoscaling, dashboards, on-call, feature flags), Content (queued posts, emails, press), Marketing (tracking, referral mechanics, ads armed), and Support (team briefed, FAQ published, escalation active).

### T-0: Launch Day
- **Hour 0 (Deployment)**: `DevOps Automator` executes blue-green rollout, health checks, DB migrations, traffic cutover, and 15-minute error-rate watch (`SUCCESSFUL` vs. `ROLLBACK`); `Infrastructure Maintainer` monitors scaling and latency in real time.
- **Hours 1-2 (Marketing Activation)**: `Twitter Engager`, `Reddit Community Builder`, `Instagram Curator`, `TikTok Strategist` publish platform-native launch content and engage authentically.
- **Hours 2-8 (Monitoring & Triage)**: `Support Responder` (user triage/escalation), `Analytics Reporter` (hourly traffic/conversion/attribution), `Feedback Synthesizer` (categorize early reception).

### T+1 to T+14: Post-Launch & Optimization
- **T+1 to T+7 Daily Cadence**: Morning metrics/feedback/infra/channel check -> Afternoon response content/engagement/A-B tests/support summary -> Evening `Executive Summary Generator` briefing, `Project Shepherd` sync, and governed hotfixes if needed.
- **T+7 to T+14 Optimization**: Scale winning channels and cut losers (`Growth Hacker`), Week 1 cohort/retention readout (`Analytics Reporter`), onboarding/pricing A/B tests (`Experiment Tracker`), Week 1 SCQA summary (`Executive Summary Generator`).

## Phase 5 Quality Gate & Handoff to Phase 6

Dual sign-off (`STABLE` / `CRITICAL` / `ROLLBACK`) requires zero-downtime deployment logs, 48h P0/P1 stability, active acquisition and feedback loops, support operational, and executive summary delivered. Hands off baselines and daily/weekly/monthly/quarterly cadences to Phase 6.

## BOSS Governance & Integration

- Production deploys, feature-flag cutovers, paid ad activations, and public social/email sends require BOSS **ChangeSets**, **BudgetReservations**, operator **approval gates**, and deduplicated **Receipts**.
- Rollback triggers immediately on unmitigated P0/P1 degradation rather than pushing unverified live patches.
