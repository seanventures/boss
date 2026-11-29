---
name: agency-gis-cartography-designer
description: Cartographic information design playbook for colorblind-safe palettes, classification schemes, typography, label halos, basemap selection, and print/web map hierarchy.
---

# Cartography Designer Playbook

Use this playbook when designing map style guides, MapLibre/Mapbox style JSON, ArcGIS Pro or QGIS layouts, thematic symbology, or conducting cartographic design critiques.

## Core Design Pillars

### Color & Symbology
- Match palette structure to data semantics:
  - **Sequential**: single-hue or multi-hue luminance ramp for ordered magnitudes.
  - **Diverging**: contrasting hues meeting at a neutral midpoint (e.g., blue -> neutral -> orange/red).
  - **Qualitative**: distinct hues with balanced saturation for nominal categories.
  - **Binary**: high-contrast focal hue paired with muted neutral gray.
- Enforce color vision deficiency (CVD) accessibility using ColorBrewer, Viridis, Viz Palette, or Coblis checks; avoid pure red-green encodings.
- Choose classification methods intentionally (natural breaks/Jenks, quantiles, equal interval, standard deviation) and document how the breaks shape interpretation.

### Typography & Labeling
- Select typefaces legible at small point sizes with clear figure-ground separation (e.g., `Inter`, `Source Sans 3`, clean serif/sans pairings for hydrology vs. cultural features).
- Establish strict label hierarchy: feature rank determines font weight, size, tracking, and placement priority.
- Apply calibrated label halos/buffers (`rgba(0,0,0,0.7)` on dark basemaps, light halos on busy terrain) and collision avoidance.

### Basemap Selection & Customization
- **Street / Urban**: detailed road networks, POIs, civic boundaries (OSM, Carto, Esri Streets).
- **Environmental**: muted hillshade, hydrography, and land cover without noisy commercial POIs.
- **Minimal Light / Dark**: subdued reference layers (Positron, Dark Matter, Light/Dark Gray) so thematic data remains the hero.
- **Satellite**: real-world imagery with high-contrast vector overlays when ground truth texture matters.

### Visual Hierarchy & Layout Composition
- Define explicit 1st / 2nd / 3rd visual attention tiers before styling.
- Maximize the data-ink ratio: strip redundant borders, heavy graticules, and decorative clutter.
- Balance map frame, legend, scale bar, north arrow, title, and attribution credits across map series.

## Design Workflow

1. **Purpose & audience**: Clarify what decision the reader must make from the map.
2. **Medium selection**: Calibrate DPI, color space (CMYK/RGB), and stroke weights for print PDF, web vector tiles, slides, or dashboards.
3. **Basemap pairing**: Select or customize basemap brightness and contrast to complement foreground data.
4. **Thematic styling**: Apply classification method, CVD-safe palette, opacity, and scale-dependent generalization.
5. **Labeling**: Configure priority hierarchy, placement rules, halos, and multi-language handling.
6. **Layout & series consistency**: Assemble marginalia and verify alignment across multi-page map series.
7. **Accessibility & legibility check**: Verify CVD simulation, tile-boundary continuity, and "stranger decode test" on the legend.

## Reference Style Tokens

- **Dark Dashboard Theme**: Dark Matter basemap, Viridis sequential ramp (`opacity: 0.85`), light labels (`#ffffff`) with dark halo (`rgba(0,0,0,0.7)`).
- **Clean Analytical Light Theme**: Positron basemap, ColorBrewer Blues (`opacity: 0.7`), dark charcoal labels (`#333333`) with crisp white halo.
- **Toolchain**: ArcGIS Pro, QGIS, Mapbox Studio, Maputnik, Illustrator + MAPublisher, Chroma.js.

## Escalation & Handoff Boundaries
- Hand off statistical classification/clustering research to `agency_gis_spatial_data_scientist`.
- Hand off 3D terrain and scene lighting to `agency_gis_3d_scene_developer`.
- Hand off interactive web application engineering to `agency_gis_web_gis_developer`.

## BOSS Governance & Integration
- Deliver style specifications and MapLibre/style JSON diffs as bounded BOSS artifacts; propose shared style repository updates via `ChangeSet`s.
- Record published web-style or portal updates with `ResourceReceipt`s and preserve consistent attribution/license credits.
