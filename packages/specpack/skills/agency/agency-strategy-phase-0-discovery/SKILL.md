---
name: agency-strategy-phase-0-discovery
description: "Phase 0 discovery playbook coordinating 6 parallel intelligence agents (market, feedback, UX, analytics, legal compliance, tech stack) to a GO/NO-GO/PIVOT gate."
---

# Phase 0 Playbook — Intelligence & Discovery

> **Duration**: 3-7 days | **Agents**: 6 | **Gate Keeper**: Executive Summary Generator

Validate the market, user problem, data foundation, technical feasibility, and regulatory path before committing build resources.

## Pre-Conditions

- Project brief or initial concept exists
- Stakeholder sponsor identified
- Discovery phase **BudgetReservation** approved

## Parallel Agent Activation Sequence

### Wave 1: Market & User Intelligence (Day 1)
1. **Trend Researcher (3 days)**: Competitive landscape (direct + indirect), TAM/SAM/SOM with methodology, adoption lifecycle mapping, 3-6 month forecast with confidence intervals, investment trends. Requires >= 15 verified sources.
2. **Feedback Synthesizer (3 days)**: Multi-channel feedback plan, sentiment analysis, RICE-scored pain points, feature requests with business value estimates, churn risk signals.
3. **UX Researcher (5 days)**: 5-10 user interview plan, 3-5 primary personas, core journey maps, competitor heuristic evaluation, validated behavioral insights.

### Wave 2: Data, Regulatory & Tech Intelligence (Day 1, concurrent)
4. **Analytics Reporter (2 days)**: Existing data source audit, measurable signal map, baseline metrics, completeness scoring, analytics infra gaps.
5. **Legal Compliance Checker (3 days)**: Applicable regulations (GDPR, CCPA, HIPAA, industry rules), data handling constraints, target jurisdictions, severity-rated risk matrix separating blocking vs. manageable items.
6. **Tool Evaluator (2 days)**: Stack assessment, build vs. buy analysis, integration feasibility, open-source vs. commercial tradeoffs, technology risk matrix.

## Convergence Point (Days 5-7)

`Executive Summary Generator` synthesizes all six reports into a <=500-word **SCQA Executive Summary** issuing one decision: **GO** (advance to Phase 1), **NO-GO** (archive learnings, redirect budget), or **PIVOT** (adjust scope and re-run targeted discovery).

## Phase 0 Quality Gate Checklist

| Criterion | Evidence Source |
|---|---|
| Market opportunity validated (TAM > minimum viable threshold) | Trend Researcher report |
| >=3 validated user pain points with supporting data | Feedback Synthesizer + UX Researcher |
| No blocking compliance issues | Legal Compliance Checker matrix |
| Key metrics and data sources identified | Analytics Reporter audit |
| Technology stack feasible and assessed | Tool Evaluator assessment |
| Executive summary delivered with GO / NO-GO / PIVOT | Executive Summary Generator |

## Phase 0 -> Phase 1 Handoff Package

Carry forward all six intelligence reports plus the Executive Summary `GO` decision, explicit regulatory/technical/market-timing constraints, and top 3 prioritized user needs for Sprint Prioritizer.

## BOSS Governance & Integration

- Reserve discovery compute/research budget via **BudgetReservation** prior to launching Waves 1-2.
- Record the `GO`/`NO-GO`/`PIVOT` outcome as a BOSS **decision** and **Receipt** before unlocking Phase 1 spend.
