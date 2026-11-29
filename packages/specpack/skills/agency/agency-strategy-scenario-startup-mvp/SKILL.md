---
name: agency-strategy-scenario-startup-mvp
description: "4-6 week NEXUS-Sprint startup MVP runbook compressing discovery, architecture, Dev-QA feature sprints, Reality Checker hardening, and launch/growth loops."
---

# Runbook: Startup MVP Build

> **Mode**: NEXUS-Sprint | **Duration**: 4-6 weeks | **Agents**: 18-22

Fast, quality-controlled MVP execution runbook designed to take a new product from concept to live users within 4-6 weeks without skipping QA or production monitoring.

## Agent Roster

- **Core Team (Always Active)**: `Agents Orchestrator`, `Senior Project Manager`, `Sprint Prioritizer`, `UX Architect`, `Frontend Developer`, `Backend Architect`, `DevOps Automator`, `Evidence Collector`, `Reality Checker`.
- **Growth Team (Week 3+)**: `Growth Hacker`, `Content Creator`, `Social Media Strategist`.
- **Support (As Needed)**: `Brand Guardian`, `Analytics Reporter`, `Rapid Prototyper`, `AI Engineer`, `Performance Benchmarker`, `Infrastructure Maintainer`.

## Week-by-Week Execution

1. **Week 1 — Compressed Discovery, Architecture & Foundation**:
   - *Days 1-2*: 1-day competitive scan (`Trend Researcher`), core user flow wireframes (`UX Architect`), spec-to-task conversion (`Senior PM`).
   - *Days 3-4*: CSS design tokens (`UX Architect`), system/DB schema (`Backend Architect`), quick brand foundation (`Brand Guardian`), RICE + MoSCoW backlog (`Sprint Prioritizer`).
   - *Day 5*: CI/CD + environments (`DevOps Automator`), app & API/DB scaffolding, Architecture Gate sign-off.
2. **Weeks 2-3 — Core Build (Sprints 1-2)**:
   - *Week 2*: `Agents Orchestrator` runs Dev-QA loops on core UI (auth, main views, navigation) and core API (auth, CRUD, business logic) with `Evidence Collector` QA on every task.
   - *Week 3*: Finish MVP features via Dev-QA loop; activate `Growth Hacker` (viral/referral loops), `Content Creator` (launch assets), and `Analytics Reporter` (tracking + dashboards).
3. **Week 4 — Polish & Hardening**:
   - *Days 1-2*: Full screenshot suite, load testing, QA/API fixes, brand consistency audit.
   - *Days 3-4*: `Reality Checker` final integration test, `Infrastructure Maintainer` prod readiness, `DevOps Automator` deploy prep.
   - *Day 5*: Gate decision (`NEEDS WORK` -> 2-3 day fix cycle; `READY` -> Launch) + `Executive Summary Generator` briefing.
4. **Weeks 5-6 — Launch & Optimize**:
   - *Week 5*: Production deploy, acquisition & launch content/social activation, real-time analytics, `Support Responder` live.
   - *Week 6*: Channel optimization, early feedback synthesis (`>=50` responses target), A/B tests, Week 1 analysis, iteration sprint plan.

## Key Decision Gates & Pitfall Mitigations

- **Decisions**: Concept Go/No-Go (Day 2, `Studio Producer`), Architecture Approval (Day 4, `Senior PM`), MVP Scope (`Sprint Prioritizer`), Prod Readiness (Week 4 Day 5, `Reality Checker`), Launch Timing (`Studio Producer`).
- **Success Criteria**: Live `<= 6 weeks`, `100%` MVP scope complete, first users onboarded `< 48h`, `> 99%` Week 1 uptime, `>= 50` feedback responses in 2 weeks.
- **Pitfall Guards**: Enforce MoSCoW `"Won't"` boundaries against scope creep; avoid premature over-engineering; never waive `Evidence Collector` QA or Week-1 monitoring setup.

## BOSS Governance & Integration

- Establish a project **BudgetReservation** covering build, infra, and initial launch spend.
- Production deploys, PR merges, and launch campaigns require BOSS **ChangeSets**, operator **approval gates**, and deduplicated **Receipts**.
