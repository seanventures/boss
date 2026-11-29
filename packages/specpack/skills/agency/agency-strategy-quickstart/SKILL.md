---
name: agency-strategy-quickstart
description: "5-minute activation guide for NEXUS-Full, NEXUS-Sprint, and NEXUS-Micro multi-agent workflows with copyable orchestration briefs and scenario starters."
---

# NEXUS Quick-Start Guide

Activate a coordinated multi-agent pipeline in minutes using the right deployment mode, role roster, and quality gates.

## Choose Your Deployment Mode

| Objective | Mode | Agents | Timeline |
|---|---|---|---|
| Build a complete product from scratch | **NEXUS-Full** | All divisions | 12-24 weeks |
| Build a feature or MVP | **NEXUS-Sprint** | 15-25 | 2-6 weeks |
| Execute a targeted task (bug fix, campaign, audit, incident) | **NEXUS-Micro** | 5-10 | 1-5 days |

## NEXUS-Full: Complete Product Lifecycle

Activate the pipeline orchestrator across all seven phases with phase-gate evidence checks and max 3 retries per task:
- **Phase 0 (Discovery)**: Trend Researcher, Feedback Synthesizer, UX Researcher, Analytics Reporter, Legal Compliance Checker, Tool Evaluator.
- **Phase 1 (Strategy)**: Studio Producer, Senior Project Manager, Sprint Prioritizer, UX Architect, Brand Guardian, Backend Architect, Finance Tracker.
- **Phase 2 (Foundation)**: DevOps Automator, Frontend Developer, Backend Architect, UX Architect, Infrastructure Maintainer.
- **Phase 3 (Build)**: Dev-QA loops across engineering specialists + Evidence Collector.
- **Phase 4 (Harden)**: Reality Checker, Performance Benchmarker, API Tester, Legal Compliance Checker.
- **Phase 5 (Launch)**: Growth Hacker, Content Creator, marketing specialists, DevOps Automator.
- **Phase 6 (Operate)**: Analytics Reporter, Infrastructure Maintainer, Support Responder.

## NEXUS-Sprint: Feature or MVP Build

Skip Phase 0 when the market is already validated and start at Phase 1 with architecture and sprint planning:
- **PM**: Senior Project Manager, Sprint Prioritizer
- **Design**: UX Architect, Brand Guardian
- **Engineering**: Frontend Developer, Backend Architect, DevOps Automator
- **QA**: Evidence Collector, Reality Checker, API Tester
- **Analytics**: Analytics Reporter
- Enforce Dev-QA loops on every task and Reality Checker approval prior to production release.

## NEXUS-Micro: Targeted Task Flows

- **Bug Fix**: `Backend Architect` (diagnose & fix) -> `API Tester` (endpoint verification) -> `Evidence Collector` (visual regression check).
- **Marketing Campaign**: `Social Media Strategist` (lead) + `Content Creator`, channel specialists -> `Brand Guardian` (pre-publish approval) -> `Analytics Reporter` (daily tracking) -> `Growth Hacker` (weekly optimization).
- **Compliance Audit**: `Legal Compliance Checker` (GDPR/CCPA/HIPAA/policy scope) -> `Executive Summary Generator` (stakeholder report).
- **Performance Investigation**: `Performance Benchmarker` (diagnose latency/queries/load) -> `Infrastructure Maintainer` (optimize) -> `DevOps Automator` (governed rollout).
- **Market Research**: `Trend Researcher` (competitive landscape, sizing, forecast) -> `Executive Summary Generator` (executive brief).
- **UX Improvement**: `UX Researcher` (usability findings) -> `UX Architect` (design improvements) -> `Frontend Developer` (implement) -> `Evidence Collector` (verify).

## Core Concepts in 30 Seconds

1. **Quality Gates**: No phase advances without evidence-based approval.
2. **Dev-QA Loop**: Build -> test -> PASS to advance or FAIL to retry (max 3 before escalation).
3. **Structured Handoffs**: Full context transfer between agents—never start cold.
4. **Reality Checker**: Final integration gatekeeper defaulting to `NEEDS WORK`.
5. **Evidence Over Claims**: Screenshots, test runs, and telemetry—never assertions.

## Strategy Playbook Index

- `agency-strategy-nexus-strategy`: Master operational doctrine
- `agency-strategy-phase-0-discovery` through `agency-strategy-phase-6-operate`: Phase playbooks
- `agency-strategy-agent-activation-prompts` & `agency-strategy-handoff-templates`: Coordination kits
- `agency-strategy-scenario-startup-mvp`, `scenario-enterprise-feature`, `scenario-marketing-campaign`, `scenario-incident-response`: Pre-built scenario runbooks

## BOSS Governance & Integration

- Establish a **BudgetReservation** before launching multi-agent NEXUS-Full or NEXUS-Sprint workflows.
- Every deployment, PR merge, external publication, and config mutation requires a BOSS **ChangeSet**, operator **approval**, and deduplicated **Receipt**.
- Keep all context files and handoff packets inside governed project/artifact scopes.
