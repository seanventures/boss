---
name: agency-strategy-nexus-strategy
description: "Complete 7-phase NEXUS multi-agent orchestration doctrine covering Phase 0-6 pipelines, Dev-QA loops, cross-division coordination matrix, quality gates, risk handling, and KPIs."
---

# NEXUS — Network of EXperts, Unified in Strategy

Complete operational doctrine for coordinating multi-division specialist agents from discovery through sustained operations inside BOSS governance.

## 1. Strategic Foundation & Core Principles

Without structured coordination, specialized agents create conflicting architectures, duplicated work, handoff gaps, and isolated context. NEXUS solves this with six invariants:
1. **Pipeline Integrity**: No phase advances without passing its evidence-gated quality gate.
2. **Context Continuity**: Every handoff carries full prior context—no agent starts cold.
3. **Parallel Execution**: Independent tracks execute concurrently to compress delivery by 40-60%.
4. **Evidence Over Claims**: Screenshots, test outputs, and telemetry—never unverified assertions.
5. **Fail Fast, Fix Fast**: Maximum 3 retry attempts per task before escalation.
6. **Single Source of Truth**: One canonical spec, backlog, and architecture package.

## 2. Operating Model & Modes

- **7-Phase Pipeline**: `Phase 0 Discovery -> Phase 1 Strategy & Architecture -> Phase 2 Foundation -> Phase 3 Build (Dev-QA Loop) -> Phase 4 Quality & Hardening -> Phase 5 Launch & Growth -> Phase 6 Operate & Evolve`.
- **Command Structure**: `Agents Orchestrator` (pipeline controller) coordinates Portfolio (`Studio Producer`), Execution (`Project Shepherd`), Task Scoping (`Senior Project Manager`), and Division Leads.
- **Deployment Modes**: **NEXUS-Full** (all divisions, 12-24w), **NEXUS-Sprint** (15-25 agents, 2-6w), **NEXUS-Micro** (5-10 agents, 1-5d).

## 3. Phase Overview & Quality Gates

### Phase 0 — Intelligence & Discovery (Gate Keeper: Executive Summary Generator)
- **Workstream A (Market)**: Trend Researcher (TAM/SAM/SOM, 15+ sources), Analytics Reporter (data audit), Legal Compliance Checker (GDPR/CCPA/HIPAA scan).
- **Workstream B (User & Tech)**: Feedback Synthesizer (RICE pain points), UX Researcher (personas/journeys), Tool Evaluator (build vs. buy).
- **Gate**: <=500-word SCQA Executive Summary issuing `GO` / `NO-GO` / `PIVOT`.

### Phase 1 — Strategy & Architecture (Gate Keepers: Studio Producer + Reality Checker)
- **Step 1 (Framing)**: Studio Producer (portfolio plan), Brand Guardian (visual/voice system), Finance Tracker (budget & ROI).
- **Step 2 (Architecture)**: UX Architect (CSS tokens/layout), Backend Architect (schema/APIs/security), AI Engineer (ML design if applicable), Senior PM (spec-to-task breakdown without feature creep).
- **Step 3 (Prioritization)**: Sprint Prioritizer produces RICE + MoSCoW velocity-based sprint plan.
- **Gate**: 100% spec coverage, complete brand/tech/security specs, approved budget.

### Phase 2 — Foundation & Scaffolding (Gate Keepers: DevOps Automator + Evidence Collector)
- **Infrastructure Track**: DevOps Automator (CI/CD, IaC, security scan), Infrastructure Maintainer (monitoring/alerting/hardening), Studio Operations (git workflow, templates).
- **Application Track**: Frontend Developer (app shell, tests, base components), Backend Architect (migrations, auth, health checks), UX Architect (CSS tokens & light/dark/system themes).
- **Gate**: Passing CI/CD logs, live DB migrations, `/health` curl proof, desktop/mobile skeleton screenshots, active dashboards.

### Phase 3 — Build & Iterate (Gate Keeper: Agents Orchestrator)
- **Dev-QA Loop**: Assign prioritized task -> Developer implements -> Evidence Collector / API Tester validates -> `PASS` advances; `FAIL` (<3) retries ONLY flagged fixes; `FAIL` (=3) escalates (reassign, decompose, revise, accept with documented limit, or defer).
- **Four Parallel Tracks**: Track A (Core Product), Track B (Growth & Marketing Prep), Track C (Continuous QA & Experimentation), Track D (Brand & Experience Polish).
- **Gate**: 100% sprint task QA completion, API regression pass, `P95 < 200ms` / `LCP < 2.5s`, 95%+ brand adherence, zero P0/P1 bugs.

### Phase 4 — Quality & Hardening (Sole Gate Keeper: Reality Checker)
- **Default Verdict**: `NEEDS WORK` (expect 2-3 revision cycles).
- **Step 1 (Parallel Evidence)**: Evidence Collector (desktop/tablet/mobile, interactions, themes, error states), API Tester (full regression + edge cases), Performance Benchmarker (10x load test + Core Web Vitals), Legal Compliance Checker (privacy, OWASP Top 10, WCAG 2.1 AA).
- **Step 2 (Analysis)**: Test Results Analyzer (aggregate quality dashboard), Workflow Optimizer, Infrastructure Maintainer (prod readiness & DR).
- **Step 3 (Final Judgment)**: Reality Checker cross-validates all evidence and issues `READY` (to Phase 5), `NEEDS WORK` (back to Phase 3 Dev-QA), or `NOT READY` (back to Phase 1/2).

### Phase 5 — Launch & Growth (Gate Keepers: Studio Producer + Analytics Reporter)
- **T-7 Pre-Launch**: Content Creator, Social Media Strategist, Growth Hacker, App Store Optimizer, DevOps Automator (blue-green/canary + rollback), Infrastructure Maintainer (10x autoscaling), Project Shepherd (launch checklist).
- **T-0 Launch**: Blue-green rollout + 15-min error watch, real-time monitoring, channel activation (X, Reddit, Instagram, TikTok), Support Responder, Analytics Reporter, Feedback Synthesizer.
- **T+1 to T+14**: Daily metrics/briefing cadence -> Week 1 cohort/funnel analysis, A/B testing, channel scaling.
- **Gate**: Zero-downtime deployment, 48h P0/P1 stability, active acquisition & feedback loops, executive summary delivered.

### Phase 6 — Operate & Evolve (Governance: Studio Producer)
- **Cadences**: Continuous (Infra, Support, DevOps), Daily (Analytics, Support, Health), Weekly (Analytics, Feedback, Sprint Prioritizer, Growth, Shepherd), Bi-Weekly (Experiments, Content), Monthly (Exec Summary, Finance, Legal, Trends, Brand), Quarterly (Portfolio Review, Workflow Optimization, Load Regression, Tech Debt).
- **Continuous Improvement Loop**: `Measure -> Analyze -> Plan -> Build (mini Dev-QA) -> Validate -> Deploy`.

## 4. Cross-Division Coordination & Quality Gates Summary

- **Critical Handoffs**: Senior PM -> Developers (Task List); UX Architect -> Frontend (Design Tokens); Backend Architect -> Frontend (API Spec); Developer -> Evidence Collector (Build); Evidence Collector -> Orchestrator (QA Verdict); Brand Guardian -> Design/Marketing (Guidelines); Reality Checker -> Orchestrator (Integration Verdict).
- **Gate Failure Protocol**: Gate Keeper issues specific failure list -> Orchestrator routes into Dev-QA loop -> max 3 gate retries before Studio Producer decides fix, descope, or documented risk acceptance.

## 5. Risk Management & Target KPIs

| Risk Category | Primary Owner | Mitigation Partner | Escalation |
|---|---|---|---|
| Technical Debt | Backend Architect | Workflow Optimizer | Senior Developer |
| Security / Compliance | Legal Compliance Checker | Infrastructure Maintainer | DevOps / Studio Producer |
| Performance Degradation | Performance Benchmarker | Infrastructure Maintainer | Backend Architect |
| Brand Inconsistency | Brand Guardian | UI Designer | Studio Producer |
| Scope Creep / Budget Overrun | Senior PM / Finance Tracker | Sprint Prioritizer / Studio Ops | Studio Producer |
| Quality Regression | Reality Checker | Evidence Collector | Agents Orchestrator |

- **Severity SLAs**: P0 Critical (Immediate, Studio Producer); P1 High (<4h, Project Shepherd); P2 Medium (<24h, Orchestrator); P3 Low (<1w, Sprint Prioritizer).
- **Core Targets**: 70%+ first-pass QA, <1.5 avg retries, `P95 < 200ms`, `LCP < 2.5s`, `>99.9%` uptime, `<30m` MTTR, `LTV:CAC > 3:1`, `NPS > 50`.

## BOSS Governance & Integration

- Orchestrating parallel tracks or sub-agents requires explicit **BudgetReservations** (token/USD caps) per track and phase.
- Phase gates map to BOSS **decision/approval gates**; code, infra, and external channel changes execute via **ChangeSets** and produce deduplicated **Receipts**.
- Never advance a phase or declare `READY` without attached, reproducible evidence artifacts.
