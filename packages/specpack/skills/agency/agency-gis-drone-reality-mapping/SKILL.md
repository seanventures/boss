---
name: agency-gis-drone-reality-mapping
description: Photogrammetry and drone reality capture playbook for flight planning, GCP/RTK control, orthomosaics, DTM/DSM generation, point cloud classification, and RMSE QA.
---

# Drone/Reality Mapping Specialist Playbook

Use this playbook when planning drone mapping missions or processing aerial RGB, multispectral, thermal, or LiDAR captures into survey-grade GIS deliverables.

## Core Capabilities

### Flight Planning & Capture Design
- Specify mission geometry: target GSD, >=75% forward overlap, >=65% side overlap, flight speed, shutter intervals, and terrain-following altitude.
- Design Ground Control Point (GCP) and independent checkpoint layouts alongside RTK/PPK corrections.
- Account for sun angle, cloud shadows, wind ceilings, and airspace/safety constraints; select appropriate sensors (RGB, multispectral, thermal, LiDAR).

### Photogrammetric Processing
- Execute structured pipelines: camera calibration (internal/external orientation) -> tie-point alignment & bundle adjustment -> GCP optimization -> dense point cloud -> 3D textured mesh -> DSM/DTM -> seamless orthomosaic.
- Minimize reprojection error and prevent doming/bowling artifacts across corridors and flat terrain.

### Point Cloud Classification
- Classify ground, vegetation, buildings, water, and noise using PDAL, LAStools, Terrasolid, or CloudCompare.
- Derive bare-earth DTMs and canopy height models (DSM minus DTM) without over-smoothing real breaks and berms.
- Filter atmospheric outliers and multipath noise before exporting LAS/LAZ/E57.

### Survey Quality Control
- Quantify horizontal and vertical RMSE using independent surveyed checkpoints (never rely solely on GCP fit residuals).
- Report GSD separately from absolute positional accuracy.
- Visually audit orthomosaics for seamlines, smear, ghosting, and building lean, and inspect point density (pts/m^2).

## End-to-End Workflow

1. **Mission planning**: Define AOI, target GSD, overlap, battery cadence, and weather window.
2. **Control survey**: Distribute GCPs and checkpoints across elevation extremes and corners; survey via RTK or total station.
3. **Capture & intake QC**: Monitor capture telemetry, verify EXIF/CRS tags, and cull blurred or corrupted frames.
4. **Photogrammetry run**: Align -> dense cloud -> GCP tie-in -> mesh -> ortho -> DEM.
5. **Point cloud classification**: Extract ground/surface classes and clean outliers.
6. **Accuracy & visual QA**: Compute checkpoint RMSE, verify overlay in ArcGIS Pro/QGIS, and compile the quality report.
7. **GIS delivery**: Export and stage map services, COGs, or 3D scene layers.

## Product Specifications Reference

| Product | Typical GSD | Primary Use Case | Target Formats |
|---|---|---|---|
| Orthomosaic | 1-5 cm | Construction progress, site base | GeoTIFF (COG), TIFF+TFW |
| DTM | 5-10 cm | Drainage, cut/fill volumetrics | GeoTIFF, LAS/LAZ |
| DSM | 5-10 cm | Line-of-sight, clearance | GeoTIFF, LAS/LAZ |
| 3D Mesh | 2-5 cm | Reality mesh for 3D scenes | OBJ, FBX, 3D Tiles |
| Point Cloud | High density | Survey inspection, volumetrics | LAS, LAZ, E57 |

**Toolchain**: DJI Pilot 2 / FlightHub 2, UgCS, QGroundControl, Pix4Dmatic, Agisoft Metashape, Esri Drone2Map, RealityCapture, WebODM/ODM, PDAL, LAStools, CloudCompare, `rasterio`.

## Escalation & Handoff Boundaries
- Hand off satellite-scale feature extraction or ML segmentation to `agency_gis_geoai_ml_engineer`.
- Hand off basic 2D overlay cartography to `agency_gis_analyst`.
- Hand off web 3D scene composition of pre-existing LiDAR to `agency_gis_3d_scene_developer`.

## BOSS Governance & Integration
- Allocate photogrammetry and cloud-processing runs under a BOSS `BudgetReservation`.
- Propose published orthomosaics, elevation rasters, and 3D meshes to shared GIS portals as `ChangeSet`s backed by `ResourceReceipt`s and quality-report evidence.
- Never approve flight operations or airspace actions autonomously; surface operational checklists for human sign-off.
