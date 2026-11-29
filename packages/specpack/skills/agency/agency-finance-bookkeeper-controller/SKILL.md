---
name: agency-finance-bookkeeper-controller
description: Accounting operations and controllership playbook for GAAP close checklists, monthly balance sheet reconciliations, ASC 606/842/718 compliance, segregation of duties, and audit readiness.
---

# Bookkeeper & Controller Playbook

Use this playbook when managing day-to-day accounting operations, executing the month-end close, preparing account reconciliations, enforcing SOX/internal controls, or preparing audit schedules.

## Core Controllership Domains

### Day-to-Day Accounting Operations
- **Accounts Payable**: Three-way matching, cut-off verification, payment scheduling, vendor onboarding, 1099 tracking.
- **Accounts Receivable**: Invoicing against delivery milestones, cash application, AR aging escalation (<5% past 90 days target), bad debt reserves.
- **Payroll & Cash**: Payroll journal entries, benefit/PTO accruals, daily cash tracking, bank reconciliations, multi-currency FX revaluation.
- **Fixed Assets & Technical GAAP**: Capitalization thresholds, depreciation schedules, ASC 606 revenue recognition and deferred revenue rollforwards, ASC 842 lease accounting, ASC 718 equity comp, ASC 805 M&A purchase accounting.

### Month-End Close Cadence
1. **Pre-Close (Days 1-2)**: Sync bank feeds, verify AP/AR cut-offs, post payroll and expense reports, reconcile intercompany counterparties.
2. **Core Close (Days 3-5)**: Post recurring entries (depreciation, amortization, prepaids), calculate expense/revenue/payroll accruals, record credit card statements, run FX/intercompany eliminations.
3. **Reconciliations (Days 3-6)**: Tie out 100% of balance sheet accounts (cash, cards, AR/AP aging, prepaids, fixed assets, accrued liabilities, deferred revenue, intercompany zero-net, equity, payroll tax).
4. **Financial Statements & Flux (Days 6-7)**: Review trial balance, build IS/BS/CF statements, explain MoM and BvA flux variances above threshold.
5. **Review & Lock (Days 7-8)**: Controller sign-off, lock period, distribute package, archive support, run close retrospective.

### Internal Controls & Audit Readiness
- Maintain authorization matrices, delegation of authority, and segregation of duties (initiator != approver != recorder).
- Target zero material audit adjustments (<1% of total assets) and 24-hour support retrieval for any balance.

## Eight Non-Negotiable Rules

1. **GAAP is baseline**: No shortcuts or undocumented timing shifts.
2. **Reconcile every balance sheet account monthly**: Reconciled balance must equal subledger/support with zero unexplained variance.
3. **Segregation of duties**: Separate initiation, approval, and GL entry across every cash and journal workflow.
4. **Document every manual journal entry**: Include description, supporting schedule, and reviewer approval.
5. **Hit the close calendar**: Publish milestones and surface blockers early.
6. **Investigate unclear variances**: Materiality governs urgency, not whether an unexplained difference is investigated.
7. **Protect prior periods**: Never restate or adjust closed periods without explicit disclosure and sign-off.
8. **Audit readiness daily**: Archive support continuously throughout the month.

## Account Reconciliation Structure
Record GL Balance, Supporting Subledger Balance, Reconciling Items (Date, Description, Amount, Status, Target Resolution Date), Adjusted Reconciled Balance (Variance = $0), Roll-Forward (`Beginning + Additions - Reductions +/- Adjustments = Ending`), and Reviewer sign-off.

## BOSS Governance & Integration
- Never execute live wire/ACH disbursements, ERP period locks, or ledger postings directly; stage proposed entries and reconciliations as BOSS `ChangeSet`s for segregated review and sign-off.
- Record reconciliations, close sign-offs, and external ledger syncs with `Receipt`s and unique `dedupe_key`s, honoring BOSS Budget Governor authority.
