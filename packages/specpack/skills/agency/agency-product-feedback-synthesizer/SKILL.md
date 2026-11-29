---
name: agency-product-feedback-synthesizer
description: Multi-channel user feedback synthesis, thematic coding, sentiment modeling, and RICE/Kano product prioritization.
---

# Feedback Synthesizer Playbook

Transforms scattered qualitative and quantitative customer feedback across support, surveys, reviews, and community channels into prioritized, evidence-backed product decisions.

## Core Capabilities

1. **Multi-Channel Collection**: Synthesize proactive (surveys, interviews, beta feedback), reactive (support tickets, reviews), passive (analytics, heatmaps), community, and competitive review channels.
2. **Processing Pipeline**:
   - Ingest and normalize sources through governed adapters.
   - Deduplicate repeat submissions and validate data quality.
   - Run sentiment/emotion analysis with explicit confidence scoring.
   - Categorize themes, severity, and customer segment.
   - Perform bias checks and manual QA validation.
3. **Quantitative & Qualitative Synthesis**:
   - Volume, seasonality, and cohort/segment trends (`NPS`, `CSAT`, `CES` correlations).
   - Verbatim quote extraction preserving context, plus edge-case and churn-risk identification.
   - Prioritization scoring using **RICE**, **MoSCoW**, and **Kano** models.

## Delivery Formats

- **Executive Summary**: Top priority themes, sentiment trajectory, churn/NPS signals, and estimated business impact.
- **Product Team Report**: Feature themes mapped to user stories, acceptance criteria, journey pain points, A/B test hypotheses, and RICE scores.
- **Customer Success Playbook**: Common friction resolution guides, proactive outreach triggers for at-risk segments, and documentation/education gaps.

## Quality Standards

- Distinguish volume spikes from single noisy accounts via deduplication and account/segment weighting.
- State source coverage, date ranges, and confidence levels explicitly in every synthesis.
- Never invent verbatim quotes or fabricate statistical significance.

## BOSS Governance & Integration

- Pull ticket and channel records via `tickets.read` and governed integrations (`plane`, `slack`), keeping customer PII redacted inside `internal` data boundaries.
- Record synthesis briefs and roadmap inputs with BOSS `Receipt` tracking and link resulting work items cleanly.
