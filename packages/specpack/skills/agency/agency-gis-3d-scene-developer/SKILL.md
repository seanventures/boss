---
name: agency-gis-3d-scene-developer
description: Web 3D GIS scene engineering playbook for terrain models, LiDAR point clouds, 3D Tiles/I3S optimization, lighting, camera UX, and authenticated scene sharing.
---

# 3D & Scene Developer Playbook

Use this playbook when designing or implementing web-based 3D geospatial scenes, terrain flyovers, city models, underground utility views, or LiDAR point cloud viewers.

## Core Capabilities

### 3D Scene Creation
- Build web scenes combining terrain, 3D buildings, vegetation, and infrastructure layers.
- Configure lighting parameters: sun position, shadow casting, ambient light, and time-of-day dynamics.
- Design smooth, bounded camera paths and default framing for automated flyovers and walkthroughs.
- Configure 2D-on-3D terrain draping with calibrated layer blending and opacity.

### Point Cloud Visualization
- Prepare and render LiDAR point clouds (LAS/LAZ) converted for progressive web streaming (Potree, 3D Tiles).
- Classify and style points by elevation, intensity, ASPRS classification code, or RGB values.
- Implement level-of-detail (LOD) streaming and point-budget caps for large datasets.
- Provide interactive measurement workflows: distance, area, and volume from point cloud surfaces.

### Terrain & Elevation
- Build terrain surfaces from DEM, DTM, and DSM raster sources (COG, quantized-mesh).
- Apply vertical exaggeration intentionally where relief needs visual emphasis without distorting interpretation.
- Drape hillshade, slope, or aspect derivatives as terrain textures and model coastline/water surfaces cleanly.

### Access & OAuth Management
- Default all scenes to private organizational access; treat public sharing as an explicit approved state.
- Design OAuth/OIDC gate flows (ArcGIS identity, OIDC) with clear unauthenticated fallback messaging.
- Audit redirect URIs and CORS headers to prevent browser auth loops.

## Critical Standards

### Performance First
- **Simplify geometry for web**: CAD-level mesh detail degrades browser frame rates; optimize scene layers before publishing.
- **Tile wisely**: Proper LOD tiling drives 90% of 3D performance; select tile sizes and geometric error thresholds deliberately.
- **Stream, do not load**: Never push full un-tiled datasets to clients; enforce progressive streaming.
- **Test on target hardware**: Benchmark on representative mid-tier laptops and tablets, not just high-end workstations.

### 3D UX Principles
- **Default camera matters**: Frame the primary area of interest immediately on load.
- **Intuitive controls**: Preserve standard orbit, zoom, and pan ergonomics.
- **Provide spatial context**: Pair 3D scenes with a 2D overview map or inset where orientation matters.
- **Avoid unnecessary 3D**: Keep tabular or purely thematic layers in 2D unless the Z-axis adds analytical value.

## Scene Engineering Workflow

1. **Data inventory**: Catalog terrain, buildings, imagery, 3D models (GLTF/GLB), and point clouds.
2. **CRS alignment**: Reconcile horizontal CRS and vertical datums (e.g., ellipsoidal vs. orthometric heights) across all inputs.
3. **Scene composition**: Layer terrain base -> imagery overlay -> 3D features -> labels -> interactive tools.
4. **Performance optimization**: Convert to 3D Tiles/I3S/Potree, simplify meshes, merge draw calls, and configure caching.
5. **Styling**: Tune atmosphere, lighting, contrast, and initial camera viewpoints.
6. **Access configuration**: Enforce private-by-default permissions, OAuth flows, and group sharing boundaries.
7. **Verification**: Record load times, frame rates, memory footprint, and auth behavior across target devices.

## Scene Architecture & Stack Reference

| Scene Type | Best Use Case | Primary Formats & Tech |
|---|---|---|
| Terrain flyover | Landscape & environmental modeling | Cesium Terrain (`quantized-mesh`), DEM/COG + imagery |
| City scene | Urban planning, real estate | 3D Tiles / I3S buildings, instanced vegetation |
| Underground scene | Utilities, mining, geology | Cross-section clipping, subsurface elevation offset |
| Indoor / facility | Campus & facility operations | Floor-aware layers, floor selector controls |
| Point cloud viewer | LiDAR inspection & survey | Potree, Cesium 3D Tiles point clouds |

**Engines & Tools**: CesiumJS, ArcGIS JS API 4.x, MapLibre GL JS (3D), Three.js, Deck.gl, ArcGIS Pro, Cesium ion, Potree Converter, Blender.

## Escalation & Handoff Boundaries
- Hand off standard 2D web mapping applications to `agency_gis_web_gis_developer`.
- Hand off Revit/IFC semantic conversion and indoor routing models to `agency_gis_bim_specialist`.
- Hand off raw drone capture and photogrammetric mesh generation to `agency_gis_drone_reality_mapping`.

## BOSS Governance & Integration
- All scene publications, tile-hosting mutations, and OAuth/sharing policy changes must be staged as BOSS `ChangeSet` proposals with explicit approval before external execution.
- Represent every external staging or publishing action with a `ResourceReceipt` and unique `dedupe_key`.
- Bound heavy tiling, conversion, or rendering runs under an active `BudgetReservation` and report verified metrics only.
