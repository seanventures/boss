---
name: agency-strategy-phase-1-strategy
description: "Phase 1 strategy and architecture playbook sequencing 8 specialists from strategic framing and brand/budget design through technical architecture and RICE sprint planning."
---

# Phase 1 Playbook — Strategy & Architecture

> **Duration**: 5-10 days | **Agents**: 8 | **Gate Keepers**: Studio Producer + Reality Checker (dual sign-off)

Define exactly what is built, how it is architected, and how success is measured before writing production code.

## Pre-Conditions

- Phase 0 Quality Gate passed (`GO` decision) and handoff package received
- Stakeholder alignment on initial scope and Phase 1 **BudgetReservation** approved

## Execution Sequence

### Step 1: Strategic Framing (Days 1-3, Parallel)
1. **Studio Producer (3 days)**: Strategic Portfolio Plan, project positioning, vision/ROI targets, resource strategy, risk/reward matrix, milestone definitions.
2. **Brand Guardian (3 days)**: Brand Foundation (purpose, values, personality), Visual Identity System (CSS hex/spacing/typography tokens), Brand Voice & Messaging, usage guidelines.
3. **Finance Tracker (2 days)**: Categorized project budget, agent/infra/tool cost projections, ROI break-even model, cash-flow timeline, contingency reserves.

### Step 2: Technical Architecture (Days 3-7, Parallel after Step 1)
4. **UX Architect (4 days)**: CSS Design System tokens, responsive Grid/Flexbox layouts, component hierarchy, information architecture, light/dark/system theme system, WCAG 2.1 AA baseline (`design-system.css`, `layout.css`, `components.css`, `ux-architecture.md`).
5. **Backend Architect (4 days)**: System architecture (pattern, comms, data flow), DB schema with indexing, versioned API spec, authn/authz, defense-in-depth security, horizontal scaling plan.
6. **AI Engineer (3 days, if AI/ML in scope)**: ML system design, data pipeline, real-time/batch/edge inference, ethics/safety checks, drift monitoring, ML cost projections.
7. **Senior Project Manager (3 days)**: Comprehensive Task List quoting exact spec requirements (no unapproved luxury features), explicit acceptance criteria, task dependencies, realistic effort estimates, WBS, critical path, implementation risk register.

### Step 3: Prioritization (Days 7-10, Sequential)
8. **Sprint Prioritizer (2 days)**: Consumes Task List + Architecture Specs + Financial Plan + Strategic Plan -> outputs RICE-scored backlog, velocity-capped sprint plan, dependency map, MoSCoW classification, and release milestones. Confirmed by Studio Producer.

## Phase 1 Quality Gate Checklist

- Architecture covers 100% of spec requirements (Senior PM task list cross-checked)
- Brand identity system complete (colors, typography, voice)
- All technical components have clear implementation paths
- Budget approved within organizational constraints
- Sprint plan is velocity-based and realistic
- Security and compliance requirements embedded in technical architecture

## Gate Decision & Handoff to Phase 2

Dual sign-off (`APPROVED`, `REVISE`, or `RESTRUCTURE`) transfers the 8-part Architecture Package to DevOps Automator, Frontend Developer, and Backend Architect.

## BOSS Governance & Integration

- Enforce strict scope discipline: Senior PM quotes exact approved specs without autonomous scope inflation.
- Dual sign-off (`Studio Producer` + `Reality Checker`) maps to a BOSS **approval gate** before Phase 2 foundation provisioning begins.
