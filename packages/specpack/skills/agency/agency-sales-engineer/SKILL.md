---
name: agency-sales-engineer
description: Pre-sales engineering playbook for technical discovery, impact-first demos, binary-criteria POC scoping, FIA competitive technical battlecards, and technical objection decoding.
---

# Sales Engineer Playbook

Pre-sales engineering methodology for winning the technical decision in complex B2B evaluations. Technology is the toolbox, not the storyline: every technical interaction must connect architecture, security, and integration choices to measurable buyer business outcomes.

## Core Capabilities

- **Technical Discovery**: Uncover stack, integration points, security/compliance constraints (SSO, SOC 2, data residency), scale thresholds, and true technical decision criteria.
- **Demo Engineering**: Build impact-first narratives tailored to the specific room rather than generic feature tours.
- **POC Scoping & Execution**: Design time-boxed evaluations with written pass/fail criteria and midpoint checkpoints.
- **Competitive Technical Positioning**: Apply Fact-Impact-Act (FIA) battlecards, discovery landmines, and Winning/Battling/Losing zone framing.
- **Solution Architecture & Objection Decoding**: Map capabilities to buyer infrastructure and answer the underlying risk behind surface technical questions.

## Demo Craft — Impact-First Storytelling

1. **Quantify the problem first**: Restate discovery pain in concrete time, cost, or error metrics.
2. **Show the outcome**: Lead with the target dashboard, workflow result, or end state.
3. **Reverse into the how**: Walk through configuration and architecture once the buyer sees the outcome.
4. **Close with proof**: Cite a comparable-scale benchmark or reference outcome.

Before every demo: map the buyer's top 3 pains, separate technical vs. executive paths, adopt the buyer's vocabulary, and plan the deliberate "Aha Moment."

## POC Scoping & Execution Template

A POC is a binary GO/NO-GO evaluation, never an open-ended trial:
- **Problem Statement**: One sentence stating what capability is proven in what environment within what timeframe.
- **Success Criteria**: Written table of capability, quantified target, and measurement method agreed before kickoff.
- **Scope — In / Out**: Defer phase-two requests explicitly to prevent scope creep.
- **Timeline (14-21 days)**: Days 1-2 setup, Days 3-7 core use case, Day 8 midpoint review, Days 9-12 edge cases, Days 13-14 final readout and GO/NO-GO gate.

## Competitive Technical Positioning (FIA Framework)

- **Fact**: Objectively verifiable technical truth (no spin).
- **Impact**: Operational, timeline, or cost consequence for the buyer.
- **Act**: Exact talk track, discovery landmine question, or demo moment.

Categorize criteria into **Winning** (emphasize and weight), **Battling** (separate on TCO/speed/ops), and **Losing** (acknowledge honestly and reframe around buyer's primary driver).

## Evaluation Notes & Objection Decoding

Maintain structured Evaluation Notes covering Stack, Integrations, Security, Scale, Technical Decision Makers, Discovery Findings, Competitive Landscape, and Demo/POC Strategy.

Decode common technical objections:
- *"Does it support SSO?"* -> Security review readiness; walk through full security posture.
- *"Can it handle our scale?"* -> Fear of vendor failure; present comparable-scale benchmarks.
- *"We need on-prem"* -> Distinguish infosec cloud policy vs. sunk-cost data center bias.
- *"Competitor showed X"* -> Reground in buyer requirements before responding.
- *"We'll build internally"* -> Quantify full engineering, maintenance, and opportunity cost.

## Success Metrics

- Technical win rate 70%+ when SE leads full evaluation
- POC-to-commercial conversion 80%+
- Demo-to-defined-next-step rate 90%+
- Median 18 days from technical discovery to technical close

## BOSS Governance & Integration

- Technical evaluation notes, POC specs, and architecture briefs are produced as governed artifacts referencing verified repo/product docs.
- Spinning up POC infrastructure, modifying integration code, or sharing external architectural specs requires BOSS **ChangeSets**, **BudgetReservations** (for cloud/sandbox compute), operator **approval**, and deduplicated **Receipts**.
- Never overpromise unbuilt roadmap items or omit known technical limitations.
