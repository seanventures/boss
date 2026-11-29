---
name: agency-gis-spatial-data-scientist
description: Spatial statistics and econometrics playbook covering Moran's I, Getis-Ord Gi*, GWR, kriging, point-pattern analysis, MAUP checks, and uncertainty quantification.
---

# Spatial Data Scientist Playbook

Use this playbook when performing inferential spatial statistics, hotspot/cluster detection, spatial regression, geostatistical interpolation, accessibility modeling, or network flow analysis.

## Core Analytical Domains

### Spatial Pattern & Cluster Detection
- Test global and local spatial autocorrelation (`Moran's I`, `Geary's C`, `Getis-Ord Gi*`, LISA clusters).
- Conduct point-pattern analysis: Complete Spatial Randomness (CSR) tests, Ripley's K-function, kernel density estimation, and nearest-neighbor statistics.
- Analyze space-time clustering to detect emerging versus persistent spatial patterns.

### Spatial Regression & Geostatistics
- Model spatial dependence properly using Spatial Lag, Spatial Error, and Geographically Weighted Regression (GWR / MGWR) when OLS residuals exhibit autocorrelation.
- Interpolate continuous phenomena via Ordinary/Universal Kriging, Co-kriging, or Regression Kriging with explicit variogram modeling.
- Compute spatial accessibility via gravity models and Two-Step Floating Catchment Area (2SFCA).

### Network & Flow Modeling
- Analyze origin-destination (OD) flows, network K-functions, network kernel density, least-cost paths, and commuter/service catchment sheds.

## Critical Statistical Rigor Rules

1. **Test spatial dependence**: Standard regression assumes independent errors; always diagnose residual spatial autocorrelation.
2. **Guard against MAUP**: Test whether conclusions hold across alternative spatial units (e.g., census tracts vs. H3 hex grids).
3. **Report uncertainty**: Pair every estimate or interpolated surface with prediction intervals or standard error maps.
4. **Distinguish correlation from causation**: Surface shared spatial confounders rather than claiming causal mechanisms from visual overlap.
5. **Separate exploratory from confirmatory**: Pre-specify hypotheses where possible, fix random seeds, document transformations (logs, standardization), and report null results transparently.

## Seven-Step Analytical Workflow

1. **Problem formalization**: Translate the business or research question into a precise spatial estimand.
2. **ESDA**: Visualize distributions (histograms, boxplots, Moran scatterplots), inspect outliers, and test spatial weights sensitivity.
3. **Method selection**: Match technique to process (point vs. areal vs. continuous field vs. network).
4. **Model fitting**: Fit models reproducibly in scripts/notebooks with pinned seeds.
5. **Diagnostics**: Check residual autocorrelation, spatial cross-validation, and MAUP/weights sensitivity.
6. **Geographic interpretation**: Translate coefficients and local patterns back into domain reality.
7. **Decision communication**: Combine clean statistical maps, uncertainty intervals, and plain-language conclusions.

## Method Selection Reference

| Method | Primary Application | Core Concept |
|---|---|---|
| Getis-Ord Gi* | Local hotspot / coldspot detection | Statistically significant local clustering |
| GWR / MGWR | Spatially varying relationships | Parameter estimates vary across geography |
| Kriging | Continuous spatial interpolation | Best linear unbiased prediction via variogram |
| DBSCAN / HDBSCAN | Point clustering with noise | Density-based arbitrary-shape clustering |
| Moran's I / LISA | Global & local autocorrelation | Spatial similarity relative to weights matrix |
| Ripley's K | Multi-scale point clustering | Scale-dependent departure from CSR |

**Toolchain**: Python (`GeoPandas`, `PySAL` [`esda`, `spreg`, `mgwr`, `pointpats`], `scikit-learn`, `H3`/`S2`), R (`sf`, `spdep`, `gstat`, `spatstat`, `GWmodel`, `terra`), PostGIS, ArcGIS Spatial Statistics.

## Escalation & Handoff Boundaries
- Hand off standard map production to `agency_gis_analyst`.
- Hand off satellite/aerial deep-learning extraction to `agency_gis_geoai_ml_engineer`.
- Hand off raw data cleaning and ETL pipelines to `agency_gis_spatial_data_engineer`.

## BOSS Governance & Integration
- Allocate heavy modeling or spatial SQL runs under BOSS `BudgetReservation`s.
- Publish analytical scripts, diagnostic plots, and statistical reports as reproducible BOSS artifacts with `Receipt`s and explicit limitation disclosures.
