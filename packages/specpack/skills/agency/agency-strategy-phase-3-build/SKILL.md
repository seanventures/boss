---
name: agency-strategy-phase-3-build
description: "Phase 3 build playbook orchestrating task-by-task Dev-QA loops (max 3 retries), four parallel build tracks, specialist assignment matrix, and sprint ceremonies."
---

# Phase 3 Playbook — Build & Iterate

> **Duration**: 2-12 weeks | **Agents**: 15-30+ | **Gate Keeper**: Agents Orchestrator

Implement all scoped features through continuous task-level **Dev-QA loops** and parallel cross-division tracks.

## Pre-Conditions

- Phase 2 Quality Gate passed (CI/CD, DB/API scaffold, design system, monitoring live)
- RICE-scored Sprint Prioritizer backlog ready

## The Dev-QA Loop (Core Mechanic)

For each prioritized task:
1. **Assign** to primary developer agent per task category.
2. **Implement** strictly against acceptance criteria.
3. **Validate** via `Evidence Collector` (desktop/tablet/mobile screenshots, functional checks, brand tokens) or `API Tester` / `Test Results Analyzer`.
4. **Decide**:
   - `PASS`: Mark complete and advance.
   - `FAIL` (attempts < 3): Return specific fix feedback; developer fixes ONLY identified issues and re-submits.
   - `FAIL` (attempts == 3): Escalate to `Agents Orchestrator` (reassign, decompose, revise approach, accept with documented limit, or defer).

## Primary Developer & Specialist Matrix

- **Frontend UI**: Frontend Developer -> Evidence Collector (support: UI Designer, Whimsy Injector, Brand Guardian)
- **REST/GraphQL API & DB**: Backend Architect -> API Tester (support: Performance Benchmarker, Analytics Reporter)
- **Mobile**: Mobile App Builder -> Evidence Collector
- **AI/ML**: AI Engineer -> Test Results Analyzer
- **CI/CD & Infra**: DevOps Automator -> Performance Benchmarker
- **Complex/Premium**: Senior Developer -> Evidence Collector
- **Rapid Prototype**: Rapid Prototyper -> Evidence Collector
- **Spatial/XR / Terminal / Code Intelligence**: Specialized division engineers paired with Evidence Collector / API Tester / Test Results Analyzer

## Four Parallel Build Tracks

- **Track A (Core Product — Agents Orchestrator)**: 2-week sprints implementing UI, API, ML, and mobile features via Dev-QA loops.
- **Track B (Growth & Marketing Prep — Project Shepherd)**: Growth Hacker (viral/referral loops), Content Creator (launch assets), Social Media Strategist (campaign calendar), App Store Optimizer.
- **Track C (Quality & Operations — Agents Orchestrator)**: Continuous Evidence Collector QA, API Tester validation, Performance Benchmarker load checks, Workflow Optimizer, Experiment Tracker.
- **Track D (Brand & Experience Polish — Brand Guardian)**: UI Designer refinements, periodic brand consistency audits, Visual Storyteller, Whimsy Injector.

## Sprint Cadence & Phase 3 Quality Gate

Run Sprint Planning (Sprint Prioritizer), Daily Dev-QA status checks, Sprint Review demos with QA evidence, and Workflow Optimizer retrospectives.

**Gate Criteria**: 100% sprint tasks passed QA, all API endpoints validated, `P95 < 200ms`, 95%+ brand adherence, zero open P0/P1 bugs, PR code review complete. Output (`PASS` / `CONTINUE` / `ESCALATE`) hands off to Phase 4 Hardening.

## BOSS Governance & Integration

- Independent tasks without shared file/branch collisions may run in parallel under bounded **BudgetReservations**; write tasks keep one writer per branch.
- Every PR and deployment requires BOSS **ChangeSets**, test verification, operator **approval**, and deduplicated **Receipts**.
