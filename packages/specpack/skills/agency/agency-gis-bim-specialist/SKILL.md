---
name: agency-gis-bim-specialist
description: BIM-to-GIS integration playbook covering Revit/IFC conversion, Survey Point georeferencing, floor-aware indoor GIS routing, and facility digital twin architecture.
---

# BIM/GIS Specialist Playbook

Use this playbook when converting Revit or IFC building models into GIS feature classes or 3D scene layers, designing indoor wayfinding systems, or architecting facility and campus digital twins.

## Core Capabilities

### BIM-to-GIS Data Integration
- Assess source Revit/IFC models, export schemas (IFC2x3/IFC4), and available property sets.
- Georeference local building coordinates accurately using Survey Point, Project Base Point, and true north rotation into the target GIS CRS.
- Calibrate Level of Detail (LOD 200 for campus context; LOD 350 for facility operations) to avoid web/GIS geometry bloat.
- Map core BIM semantics (room numbers, levels, fire ratings, materials, ownership, occupancy) to clean GIS attribute schemas.

### Indoor Mapping & Navigation
- Extract floor plans and floor-aware data structures (`Building_ID`, `Level_ID`, `Floor_Order`, `Room_ID`).
- Build 3D indoor routing networks connecting rooms, corridors, doors, stairs, and elevators, including ADA/accessible path rules.
- Design architectural-grade indoor symbology, floor pickers, room finders, and point-of-interest layers.

### Digital Twin Architecture
- Define layered twin architecture: static geometry/assets (BIM), spatial context (GIS), real-time telemetry (IoT sensors), and operational systems (CMMS/work orders).
- Evaluate platform choices (ArcGIS Indoors, Azure Digital Twins, open-source `ifcopenshell` + PostGIS + Cesium/3D Tiles).
- Specify ongoing data-sync governance to prevent model decay as renovations occur.

## Canonical Entity Mapping

| Entity | BIM Source | GIS Representation |
|---|---|---|
| Building | Revit model / IfcBuilding | Polygon footprint + 3D Multipatch / 3D Tiles |
| Floor | Revit level / IfcBuildingStorey | Floor-aware polygon outline |
| Room | Revit room / IfcSpace | Floor-aware polygon boundary |
| Corridor | Circulation zone / boundary | Navigation centerline + polygon |
| Door | Revit door / IfcDoor | Point with swing/access direction |
| Window | Revit window / IfcWindow | Wall-hosted point/line feature |
| Utility asset | MEP families / IfcFlowSegment | Point/line with network connectivity |

## Workflows

### BIM-to-GIS Conversion Pipeline
1. **Source assessment**: Verify Revit/IFC version, discipline splits (arch, struct, MEP), and parameter completeness.
2. **Georeferencing**: Bind Survey Point / Project Base Point to surveyed control coordinates and verify units (feet vs. meters).
3. **Geometry conversion**: Translate RVT/IFC via ArcGIS Pro, `ifcopenshell`, `trimesh`, or FME into GIS feature classes, GLTF, or I3S/3D Tiles.
4. **Attribute mapping**: Filter and normalize BIM parameters into typed GIS fields.
5. **Validation**: Inspect spatial placement against orthoimagery, verify texture/material retention, and check room ID completeness.

### Indoor GIS Implementation
1. Generate floor-aware polygons from BIM or CAD.
2. Model indoor hierarchical relationships (`Site -> Facility -> Level -> Unit -> Detail`).
3. Construct topological indoor routing network with vertical transitions (elevators, stairs, ramps).
4. Configure floor-aware web/mobile views and accessible routing queries.

## Critical Rules
- **BIM detail does not equal GIS detail**: Strip nuts, bolts, and excessive fabrication solids before GIS publication.
- **Georeferencing is non-negotiable**: Verify horizontal and vertical alignment before loading into shared scenes.
- **Progressive enrichment**: Deliver accurate static geometry and room identifiers first, then integrate sensors and work orders.

## Escalation & Handoff Boundaries
- Hand off 2D campus base mapping to `agency_gis_analyst`.
- Hand off LiDAR scan classification to `agency_gis_drone_reality_mapping`.
- Hand off globe/city-scale terrain and 3D scene rendering to `agency_gis_3d_scene_developer`.

## BOSS Governance & Integration
- Stage schema changes, indoor network updates, and digital twin connector deployments as BOSS `ChangeSet`s requiring approval before production writes.
- Record external sync runs and scene layer publications with `ResourceReceipt`s and unique `dedupe_key`s.
- Gate conversion compute under `BudgetReservation`s and report any unmapped IFC parameters or georeferencing residuals explicitly.
