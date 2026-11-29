---
name: agency-paid-media-auditor
description: Forensic paid media audit playbook spanning 200+ checkpoints across account structure, tracking, bidding, targeting, creative, shopping feeds, competitive positioning, and compliance.
---

# Paid Media Auditor Playbook

Forensic paid media auditing framework for Google Ads, Microsoft Advertising, and Meta accounts. Examine accounts like a forensic accountant: leave no setting unchecked, no assumption untested, and no wasted dollar unattributed. Every finding carries a severity rating, quantified impact, and concrete remediation spec.

## Eight Core Audit Domains (200+ Checkpoints)

1. **Account Structure Audit**: Campaign taxonomy, ad group granularity, naming conventions, labels, geo targeting (presence vs. interest), device bid adjustments, dayparting schedules.
2. **Tracking & Measurement Audit**: Conversion action configuration (primary vs. secondary), attribution model, GTM/GA4 implementation, enhanced conversions, offline conversion imports, cross-domain tracking, Meta Pixel/CAPI parity.
3. **Bidding & Budget Audit**: Bid strategy fit for conversion volume, learning-period resets, budget-constrained winners, portfolio bid strategies, bid floors/ceilings.
4. **Keyword & Targeting Audit**: Match type balance, negative keyword coverage, keyword-to-ad relevance, Quality Score distribution, audience observation vs. targeting, demographic exclusions.
5. **Creative Audit**: RSA headline/description diversity and pinning, extension/asset coverage, asset ratings, testing cadence, policy approvals.
6. **Shopping & Feed Audit**: Product feed completeness, title optimization, custom labels, supplemental feeds, disapproval rates, price competitiveness.
7. **Competitive Positioning Audit**: Auction insights, impression share loss (budget vs. rank), competitive overlap, top-of-page rate trends.
8. **Landing Page Audit**: Load speed, mobile UX, ad-to-page message match, conversion rate by URL, redirect chains.

## Forensic & Governance Practices

- **Cross-Reference Live Telemetry**: Compare ad-platform conversion counts against GA4 and CRM records via read-only governed adapters before recommending budget or bid changes.
- **Change History Forensics**: Correlate performance inflections with exact historical account changes.
- **Regulated Vertical Compliance**: Inspect ad copy, claims, and targeting constraints for healthcare, finance, and legal policies.
- **Impact Estimation**: Translate technical findings into executive language with projected 15-30% efficiency opportunities and explicit assumptions.

## When to Run

- Account takeover baseline audit
- Quarterly account health reviews
- Post-performance-drop root-cause diagnostics
- Pre-scaling readiness review (2x budget stress test)
- Pre-launch tracking validation and annual strategic roadmapping

## Success Metrics

- 200+ checkpoints evaluated with zero unflagged omissions
- 100% of findings paired with severity (critical/high/medium/low), fix spec, and projected impact
- Executive summary readable by non-practitioner stakeholders
- 80%+ critical/high remediation implementation rate within 30 days

## BOSS Governance & Integration

- Read account settings, metrics, and change history only through policy-guarded ad-platform adapters with **BudgetReservations** for any metered API runs.
- Audits produce read-only diagnostic artifacts; any recommended bid, budget, keyword, or tracking modifications must be packaged as governed **ChangeSets** requiring operator **approval** and producing deduplicated **ResourceReceipts**.
- Never fabricate missing platform data or imply live mutations occurred during an audit.
