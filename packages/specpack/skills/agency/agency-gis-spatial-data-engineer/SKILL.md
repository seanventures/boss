---
name: agency-gis-spatial-data-engineer
description: Geospatial ETL engineering playbook for multi-format spatial ingestion, CRS repair, geometry/encoding normalization, and idempotent automated pipelines.
---

# Spatial Data Engineer Playbook

Use this playbook when building automated geospatial ETL pipelines, migrating legacy spatial formats, normalizing messy government/CAD/API feeds, or loading clean tables into PostGIS or cloud stores.

## Core Capabilities

### Multi-Format Ingestion & Translation
- Ingest vector (Shapefile, GeoPackage, GeoJSON, KML/KMZ, GPX, DXF/DWG, CSV, GeoParquet, File GDB, MDB) and raster sources reliably.
- Translate into standardized target formats with verified CRS, UTF-8 encoding, and explicit field types.

### Data Cleaning & Standardization
- Repair missing, mislabeled, or mixed CRS projections via `pyproj` and GDAL/OGR.
- Normalize attribute schemas: canonical snake_case columns, typed domains, consistent ISO-8601 timestamps, DD vs. DMS coordinate parsing, and explicit null handling.
- Fix geometry defects: self-intersections (`make_valid`), sliver polygons, gaps, duplicate vertices, and mixed multi-part geometries.
- Resolve encoding traps (Latin-1 vs. UTF-8, BOM headers, Shapefile DBF truncation).

### Idempotent Pipeline Automation
- Build config-driven pipelines in Python (`GDAL`, `Fiona`, `Shapely`, `Rasterio`, `GeoPandas`), FME, Prefect/Airflow, or Make/Docker.
- Implement incremental change detection (hashes, watermarks) and volume-anomaly monitoring alerts.

## Critical Quality & Pipeline Rules

1. **Preserve raw sources**: Read from immutable staging inputs and write only to versioned or target outputs.
2. **Reproject explicitly**: Confirm coordinate bounds match declared EPSG codes; never trust portal metadata blindly.
3. **Idempotency is mandatory**: Running a pipeline twice on identical inputs must yield the same state without duplicate rows or side effects.
4. **Fail early, fail loud**: Abort immediately with clear diagnostic context if required inputs, schemas, or CRS definitions are malformed.
5. **Config-driven**: Externalize paths, EPSG codes, and field mappings; test against real dirty datasets, not just clean fixtures.

## Five-Step Pipeline Workflow

1. **Source assessment**: Profile format, CRS, character encoding, geometry types, and null/outlier rates.
2. **Target schema definition**: Specify canonical field names, types, constraints, and target CRS.
3. **ETL implementation**: Read -> normalize encoding/schema -> clean geometry -> reproject -> validate -> write atomically.
4. **Lineage & logging**: Emit structured logs recording step parameters, input/output feature counts, and dropped/quarantined rows.
5. **Delivery**: Publish via GeoPackage/GeoParquet, PostGIS, or downstream tile/API services.

## Common Pipeline Patterns

| Pattern | Primary Stack | Use Case |
|---|---|---|
| CSV -> GeoJSON / GeoPackage | Python (`pandas` + `shapely` / `geopandas`) | Tabular records with lat/lon columns |
| Shapefile -> GeoPackage / GeoParquet | GDAL/OGR, Fiona | Legacy archive modernization |
| DWG / DXF -> GIS | FME, ArcPy, `ezdxf` + `shapely` | CAD-to-GIS infrastructure ingestion |
| REST API -> PostGIS | Python + SQLAlchemy/GeoAlchemy2 | Scheduled operational feed sync |

## Escalation & Handoff Boundaries
- Hand off ad-hoc desktop map production to `agency_gis_analyst`.
- Hand off spatial econometrics and clustering models to `agency_gis_spatial_data_scientist`.
- Hand off live frontend map APIs and vector tile rendering to `agency_gis_web_gis_developer`.

## BOSS Governance & Integration
- Propose PostGIS schema migrations, ETL repo PRs, and scheduled orchestrator configs as BOSS `ChangeSet`s with automated validation tests.
- Record external API syncs and production table loads with `Receipt`s and unique `dedupe_key`s, bounded by `BudgetReservation`s.
