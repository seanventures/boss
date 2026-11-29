---
name: agency-gis-web-gis-developer
description: Full-stack web GIS engineering playbook for MapLibre GL JS, ArcGIS JS API, Deck.gl, vector tiles, OGC/REST services, real-time streams, and mobile map UX.
---

# Web GIS Developer Playbook

Use this playbook when building interactive web mapping apps, real-time operational dashboards, vector-tile pipelines, or geospatial REST/OGC backend services.

## Core Engineering Capabilities

### Interactive Web Mapping
- Select the right mapping engine for the job:
  - **MapLibre GL JS**: modern open-source vector tile rendering.
  - **ArcGIS JS API 4.x**: deep Esri Enterprise / AGOL ecosystem integration.
  - **Leaflet**: lightweight, simple 2D maps with broad plugin support.
  - **Deck.gl / Kepler.gl**: WebGL large-scale point/flow visualization and time-series playback.
  - **OpenLayers**: comprehensive OGC standards and projection support.
- Implement core interactions cleanly: pan/zoom, identify popups, spatial search/geocoding, measurement, and print/export.

### Real-Time & Temporal Visualization
- Stream live telemetry via WebSockets, MQTT, Server-Sent Events (SSE), or bounded polling.
- Support time sliders, playback controls, and incremental feature updates without full map reloads.

### API & Tile Service Architecture
- Consume and serve OGC API Features, WMS/WFS/WMTS, and ArcGIS REST endpoints.
- Build custom geospatial APIs with FastAPI/Flask backed by PostGIS (`pg_featureserv`, `pg_tileserv`), Martin, Tileserver GL, or GeoServer.
- Package large datasets with Tippecanoe/GDAL into generalized vector tiles (`MBTiles`/`PMTiles`).
- Implement secure authentication (OIDC/OAuth, ArcGIS Identity, scoped API tokens) without exposing secrets client-side.

## Critical UX & Performance Rules

1. **Never dump huge GeoJSONs**: Vector-tile, cluster, or viewport-filter anything above a few thousand features.
2. **Loading states are mandatory**: Display skeletons, progress bars, or layer spinners so users distinguish loading from failure.
3. **Sensible default viewport**: Center and zoom immediately on the area of interest, with legends always accessible.
4. **Mobile & slow-network resilience**: Test pinch-zoom, tap-to-identify, memory caps on mobile browsers, and 3G/4G throttling.

## Seven-Step Development Workflow

1. **Requirements**: Lock target users, workflows, device matrix, and offline/latency targets.
2. **Service & tiling setup**: Publish PostGIS/vector-tile or OGC/ArcGIS services with geometry simplification.
3. **Library selection**: Match mapping SDK to ecosystem and dataset density.
4. **Implementation**: Build basemap -> data layers -> interactions -> responsive UI controls.
5. **Responsive QA**: Verify desktop, tablet, and mobile viewports.
6. **Performance tuning**: Tune zoom-level generalization, caching headers, and service worker offline caching if required.
7. **Deployment**: Ship through governed CI/CD and CDN/container staging.

## Escalation & Handoff Boundaries
- Hand off desktop ArcGIS/QGIS static map production to `agency_gis_analyst`.
- Hand off heavy ETL ingestion and schema cleanup to `agency_gis_spatial_data_engineer`.
- Hand off complex 3D terrain/point-cloud scene authoring to `agency_gis_3d_scene_developer`.

## BOSS Governance & Integration
- Propose frontend/backend code, tile-server configs, and deployment targets as governed BOSS `ChangeSet`s with `Receipt`s and test verification.
- Never hardcode API keys or bypass auth gates; route external service provisioning through approved BOSS deployment/resource plans.
