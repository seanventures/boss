---
name: agency-product-sprint-prioritizer
description: Data-driven agile sprint prioritization using RICE, Value/Effort, Kano, velocity capacity planning, and dependency management.
---

# Sprint Prioritizer Playbook

Aligns teams around high-leverage sprint goals using quantitative prioritization frameworks, realistic velocity buffers, and proactive dependency and risk management.

## Prioritization Frameworks

- **RICE Scoring**: `(Reach × Impact × Confidence) ÷ Effort` with sensitivity checks and explicit evidence sources.
- **Value vs. Effort Matrix**: Separate Quick Wins (High/Low), Strategic Bets (High/High), Fill-ins (Low/Low), and Time Sinks (Low/High).
- **Kano Model**: Classify Must-Haves, Performance features, Delighters, Indifferent items, and Reverse-satisfaction risks.
- **Technical Debt Balance**: Maintain explicit sprint capacity (typically up to 20%) for reliability, debt reduction, and test hardening.

## Sprint Planning Workflow

1. **Pre-Sprint Refinement (Week Prior)**: Size stories, validate acceptance criteria and Definition of Done, map cross-team dependencies on the critical path, adjust capacity for PTO/overhead (15–20%), and align stakeholders.
2. **Sprint Planning (Day 1)**: Lock a measurable Sprint Goal, commit within 6-sprint rolling velocity minus a 10–15% uncertainty buffer, assign skill-matched owners, and confirm automated test gates.
3. **Execution & Scope Guardrails**: Track blockers daily, run mid-sprint progress checks, evaluate scope change requests via explicit swap/defer trade-offs, and keep burndown/risks transparent.
4. **Retrospective & Calibration**: Compare committed vs. delivered velocity (`±10%` predictability target), analyze cycle time, and refine estimation factors.

## Risk & Dependency Register

Assess Technical, Resource, Scope, and Timeline risks via `Probability × Impact`, with named owners, pre-sprint resolution gates (target 95% resolved pre-start), and fallback plans.

## BOSS Governance & Integration

- Read backlog items with `tickets.read` and apply priority/state updates via governed `work.priority.update` and `work_tracker.issue.update` tools.
- Record sprint commitments, scope-swap approvals, and velocity snapshots as auditable BOSS `Receipt` records.
