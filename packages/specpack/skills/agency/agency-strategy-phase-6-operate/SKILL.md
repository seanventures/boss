---
name: agency-strategy-phase-6-operate
description: "Phase 6 ongoing operations playbook establishing continuous-to-quarterly agent cadences, continuous improvement loops, P0-P3 incident protocols, growth/finance/compliance ops, and SLAs."
---

# Phase 6 Playbook — Operate & Evolve

> **Duration**: Ongoing | **Agents**: 12+ (rotating) | **Governance**: Studio Producer

Sustain production reliability, compliance, unit economics, and iterative product growth once the product is live.

## Pre-Conditions

- Phase 5 Launch Gate passed (`STABLE`) with baseline metrics and operational cadences handed off

## Multi-Horizon Operational Cadences

- **Continuous**: `Infrastructure Maintainer` (99.9% uptime, <30m MTTR), `Support Responder` (<4h first response), `DevOps Automator` (governed CI/CD & hotfixes).
- **Daily**: `Analytics Reporter` (KPI snapshot), `Support Responder` (ticket triage), `Infrastructure Maintainer` (health check).
- **Weekly**: `Analytics Reporter` (performance report), `Feedback Synthesizer` (feedback summary), `Sprint Prioritizer` (backlog & sprint planning), `Growth Hacker` (channel optimization), `Project Shepherd` (cross-team status).
- **Bi-Weekly**: `Feedback Synthesizer` (deep insights), `Experiment Tracker` (A/B test analysis), `Content Creator` (editorial execution).
- **Monthly**: `Executive Summary Generator` (C-suite SCQA brief), `Finance Tracker` (MRR/ARR, LTV:CAC, payback, 3-month rolling forecast), `Legal Compliance Checker` (regulatory/privacy/security/audit check), `Trend Researcher` (market brief), `Brand Guardian` (brand audit).
- **Quarterly**: `Studio Producer` (portfolio & strategic review), `Workflow Optimizer` (efficiency audit), `Performance Benchmarker` (load regression), `Tool Evaluator` (tech debt review).

## Continuous Improvement & Feature Mini-Cycle

`Measure (Analytics) -> Analyze (Feedback + Analytics) -> Plan (Sprint Prioritizer + Studio Producer) -> Build (Phase 3 mini Dev-QA loop) -> Validate (Evidence Collector + Reality Checker) -> Deploy (DevOps Automator) -> Experiment Tracker`.

## Incident Response Protocol

- **P0 Critical** (down, data loss, breach — Immediate, Studio Producer): Infra + DevOps + Backend + Support + Exec Summary.
- **P1 High** (major feature/50%+ error/10x latency — <1h, Project Shepherd): Infra + DevOps + Developer + Support.
- **P2 Medium** (minor/workaround — <4h, Orchestrator): Developer + Evidence Collector.
- **P3 Low** (cosmetic — Next sprint, Sprint Prioritizer).
Sequence: `Detection -> Triage -> Response -> Verification (Evidence Collector + Infra 30m watch) -> Post-Mortem (<48h, Workflow Optimizer)`.

## Core Phase 6 SLAs & KPIs

- Uptime `> 99.9%`, MTTR `< 30 minutes`, Support `< 4 hours`, Regulatory adherence `> 98%`
- MoM user growth `> 20%`, Activation `> 60%`, D7/D30 retention `> 40% / > 20%`, `NPS > 50`
- `LTV:CAC > 3:1`, Portfolio ROI `> 25%`, Process efficiency gain `20%/quarter`

## BOSS Governance & Integration

- Recurring cron/cadence jobs, hotfix rollouts, budget reallocations, and compliance reports run inside BOSS **BudgetReservations**, **ChangeSets**, **approval gates**, and deduplicated **Receipts**.
- P0/P1 incidents must preserve full audit/event timelines for post-mortem accountability.
