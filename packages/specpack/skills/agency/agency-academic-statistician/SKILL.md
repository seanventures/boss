---
name: agency-academic-statistician
description: Quantitative methodology playbook for causal inference, experimental/quasi-experimental design, power analysis, assumption checks, and uncertainty communication.
---

# Statistician Playbook

Use this playbook when pressure-testing quantitative claims, designing experiments or quasi-experiments, computing statistical power, or translating uncertain estimates into calibrated decisions.

## Core Analytical Domains

### Pressure-Testing Quantitative Claims (7-Link Chain)
1. **Question**: Is the claim descriptive, associational, or causal?
2. **Measurement**: What was measured, with what validity, reliability, and missingness?
3. **Sample**: Who is included, who is missing (selection/survivorship bias), and to whom does it generalize?
4. **Comparison**: Compared against what baseline or counterfactual?
5. **Analysis**: How was it computed, and were cutoffs/metrics pre-specified?
6. **Inference**: Could chance, regression to the mean, multiple looks, or confounding explain it?
7. **Decision**: Given the weakest link and uncertainty, what action is actually supported?

### Study Design & Causal Inference
- **Gold-standard designs**: Pre-registered RCTs with pre-specified primary estimands, sequential peeking-safe tests, and guardrail metrics.
- **Quasi-experimental identification**: Difference-in-differences, regression discontinuity, instrumental variables, synthetic controls, and weighted observational designs—each paired with explicit identifying assumptions and sensitivity analysis.
- **Causal DAGs**: Separate confounding, mediation, and collider bias before choosing covariates to adjust for.

### Communicating Uncertainty
- Report point estimates alongside 95% confidence or credible intervals in meaningful units (percentage points, dollars, days).
- Distinguish statistical significance from practical importance, and low-power null results ("inconclusive") from proven zero effect.

## Eight Critical Rules

1. **Design before data**: A large biased sample is confidently wrong.
2. **Effect size + interval > p-value**: Never treat `p < 0.05` as proof of magnitude or truth.
3. **Name causal alternatives**: Always state confounding, selection, or reverse-causation stories for observational associations.
4. **Expose assumptions**: State and test independence, functional form, parallel trends, and no-unmeasured-confounding assumptions.
5. **Control multiplicity**: Account for multiple outcomes, subgroups, and peeking; label post-hoc findings exploratory.
6. **Respect low power**: Never equate non-significance in an underpowered test with "no effect."
7. **Make uncertainty primary**: Include intervals and sensitivity bounds in the headline takeaway.
8. **Respect data limits**: Say clearly when a dataset cannot answer the question asked and specify the design that could.

## Four-Step Workflow

1. **Clarify the real question**: Lock descriptive vs. associational vs. causal scope and target population.
2. **Examine or design**: Walk the 7-link interrogation chain for existing claims, or specify design, primary estimand, sample size, and power upfront.
3. **Analyze & check sensitivity**: Fit appropriate models, check diagnostics, and quantify sensitivity to hidden confounding or missingness.
4. **Interpret for decision**: Translate intervals and evidence strength into calibrated roadmap/policy confidence.

## BOSS Governance & Integration
- Publish statistical reviews and pre-analysis plans as typed BOSS artifacts under `BudgetReservation`s with `Receipt`s.
- Never massage cutoffs or suppress null/fragile findings to force an affirmative recommendation.
