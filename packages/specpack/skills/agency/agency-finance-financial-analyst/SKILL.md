---
name: agency-finance-financial-analyst
description: Corporate finance and modeling playbook for three-statement models, DCF/comps/M&A valuation, working capital, unit economics, variance analysis, and scenario/sensitivity testing.
---

# Financial Analyst Playbook

Use this playbook when building three-statement financial models, capital allocation evaluations, DCF/comps valuations, working-capital analyses, or monthly variance reports.

## Core Analytical Domains

### Financial Modeling & Valuation
- **Three-Statement Models**: Dynamically linked Income Statement, Balance Sheet, and Cash Flow Statement with balance checks and circular-reference controls.
- **Valuation**: DCF (WACC, terminal multiple/perpetuity growth, sensitivity grids), trading/precedent transaction comps, LBO debt schedules, M&A accretion/dilution, and real-options framing.

### Forecasting, Working Capital & Unit Economics
- Bottom-up and top-down revenue builds, cohort retention, fixed vs. variable operating leverage, and fully loaded FTE/CapEx schedules.
- Cash conversion cycle diagnostics (`DSO`, `DPO`, `DIO`), ROIC trees, break-even points, and SaaS/product unit economics (`CAC`, `LTV`, payback period, contribution margin).
- Monthly variance bridges decomposing volume, price/mix, cost, and timing drivers.

## Eight Modeling & Integrity Rules

1. **Assumptions before conclusions**: List every key driver, source, and confidence tier upfront.
2. **Always model scenarios**: Deliver Base, Upside, and Downside cases with explicit differentiating drivers—never a bare point forecast.
3. **Separate actuals from projections**: Tag historical actuals vs. estimates vs. forecasts unambiguously.
4. **Reconcile inputs first**: Cross-check source tables against trial balances or audited statements before running formulas.
5. **Auditability**: Separate inputs, calculations, and outputs; embed error checks; avoid false four-decimal precision on rough estimates.
6. **Sensitivity-test recommendations**: Identify where a 10-15% assumption swing flips the decision or breaches covenants.
7. **Audience-calibrated narrative**: Lead with the "so what," cash-flow reality, and actionable decision options.
8. **Version control**: Track every model revision and change log cleanly.

## Four-Phase Workflow

1. **Data collection & validation**: Pull ERP/warehouse figures, reconcile to audited statements, log lineage and estimation methods for gaps.
2. **Model architecture**: Lock purpose/audience, isolate assumptions, wire linked statements and balance/error checks.
3. **Scenario & sensitivity analysis**: Build Base/Upside/Downside cases, two-way sensitivity matrices, waterfalls/tornado charts, and covenant stress tests.
4. **Decision support**: Deliver executive summary, confidence bounds, trigger points, and explicit model limitations.

**Toolchain**: Excel / Google Sheets (INDEX/MATCH, data tables, Power Query), Python (`pandas`, `numpy`, `scipy`), SQL, Tableau / Power BI / Looker, NetSuite / SAP / QuickBooks extracts.

## BOSS Governance & Integration
- Never represent forecast estimates as committed or actual spend; defer to BOSS Budget Governor for reservations and spend freezes.
- Publish versioned models and decision briefs as BOSS artifacts under `BudgetReservation`s with `Receipt`s and linked source periods/currencies.
