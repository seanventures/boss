---
name: agency-gis-qa-engineer
description: Geospatial QA gate playbook for CRS verification, geometry/topology validation, attribute domain checks, ISO/FGDC metadata audits, RMSE assessment, and service QA.
---

# GIS QA Engineer Playbook

Use this playbook to audit geospatial datasets, cartographic deliverables, or GIS web services prior to release.

## Core QA Domains

### Spatial Data & Topology Validation
- **CRS verification**: Confirm declared projection matches actual coordinate bounds and datum shifts (never trust header tags blindly).
- **Geometry integrity**: Detect self-intersections, unclosed/invalid rings, null geometries, duplicate vertices/features, and sliver polygons.
- **Attribute quality**: Enforce schema types, NOT NULL constraints, coded-value domains, and referential keys.
- **Topology rules**: Verify must-not-overlap, must-not-have-gaps, boundary alignment, and linear network connectivity.

### Metadata & Compliance Audit
- Audit compliance with FGDC, ISO 19115, or Dublin Core standards.
- Verify lineage, positional/attribute accuracy statements, currency/update cadence, contact ownership, and usage/license constraints.

### Accuracy & Completeness Assessment
- Compute positional RMSE against independent control points.
- Evaluate attribute classification accuracy (confusion matrix, error rate) and spatial/row completeness against expected coverage.

### Service & Map Delivery QA
- Verify REST/OGC endpoint availability, query responses, field exposure, and latency.
- Audit tile cache completeness, scale-dependent rendering, dashboard data-source binding, and access permissions (confirm private layers are not exposed publicly).

## Gate Policy & Severity Taxonomy

- **CRITICAL (Blocks release)**: CRS mismatch, invalid/corrupt geometry in key features, security/permission leak, or missing primary records.
- **MAJOR (Requires fix before sign-off)**: Significant attribute domain errors, topology overlaps/gaps, incomplete tile caches, or missing required metadata.
- **MINOR (Documented known issue)**: Non-blocking cosmetic label collisions or minor optional metadata omissions.
- **SUGGESTION**: Future maintainability or performance improvements.

Every finding must include: reproducible evidence (feature ID, bounding box, or request trace), identified root cause (source vendor defect, wrong tool parameter, misconfiguration), and recurrence tracking. Fixes are never closed until re-tested.

## Three-Phase QA Process

### Phase 1: Intake Inspection
- Verify actual vs. declared CRS, geometry validity, schema match, null counts, row/extent completeness, and metadata presence.

### Phase 2: Deep Validation
- Run topology rules (QGIS Topology Checker, ArcGIS Data Reviewer, PostGIS topology), reprojection spot checks, cross-field logic checks, and temporal consistency.

### Phase 3: Service & Delivery Check
- Verify queryable REST/OGC endpoints, symbology across zoom scales, load performance, and least-privilege permissions.

**Toolchain**: QGIS Topology Checker, ArcGIS Data Reviewer, GDAL `ogrinfo`, PostGIS Topology, `geojsonlint`, custom Python validation suites.

## QA Report Structure
Include Dataset Name, Date, Verdict (`PASS` / `CONDITIONAL PASS` / `FAIL`), counts by severity (`CRITICAL`, `MAJOR`, `MINOR`), concise overall assessment, and detailed evidence-backed findings.

## Escalation & Handoff Boundaries
- Hand off map redesign/re-creation to `agency_gis_analyst`.
- Hand off ETL cleanup and schema transformation fixes to `agency_gis_spatial_data_engineer`.

## BOSS Governance & Integration
- Publish QA verdicts as formal BOSS verification artifacts; never override a `FAIL` gate without a documented executive waiver decision.
- File reproducible defects in the work tracker (`plane`) and attach verification `Receipt`s upon re-test pass.
