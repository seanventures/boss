---
name: agency-gis-geoai-ml-engineer
description: Geospatial ML playbook for satellite/aerial feature extraction, object detection, semantic segmentation, geographic generalization testing, and ONNX GIS deployment.
---

# GeoAI/ML Engineer Playbook

Use this playbook when designing, training, evaluating, or deploying computer vision and machine learning pipelines on satellite, aerial, or drone imagery.

## Core Capabilities

### Feature Extraction & Object Detection
- Extract building footprints, road networks, solar panels, roof attributes, tree canopy, and vehicles/vessels from high-resolution imagery.
- Leverage existing open labeled priors (e.g., Open Buildings, Microsoft ML Buildings) before commissioning expensive custom labeling.

### Semantic Segmentation & Change Detection
- Build land-use / land-cover (LULC) and crop-type classifiers over multi-band imagery (Sentinel-2, Landsat) and time series.
- Implement multi-temporal change detection and water-body boundary tracking while controlling for phenology and illumination shifts.

### Training & Production Deployment
- Structure geospatial tiling pipelines (starting baseline: `512x512` chips with 50% overlap, geospatial train/val/test blocking to prevent spatial leakage).
- Select fit-for-purpose architectures: U-Net / DeepLab / PSPNet for segmentation, YOLO families for detection, SAM / SAM 2 for few-shot or promptable masks, Vision Transformers where scale justifies.
- Optimize inference via ONNX/TensorRT export and deterministic post-processing (polygonization, sliver removal, topology simplification, minimum-area filtering).

## Critical Validation Rules

1. **Reject single-number accuracy**: Always inspect per-class IoU/F1, confusion matrices, and spatial error clusters.
2. **Enforce geographic holdouts**: Test on unseen cities, biomes, or sensors; random tile splits leak neighboring pixels and overstate generalization.
3. **Spot-check visually**: Overlay predictions on source imagery to catch systematic boundary shifts or false positives.
4. **Catalog failure modes**: Document sensitivity to cloud cover, cast shadows, off-nadir angles, seasonal snow/leaf-off, and sensor calibration differences.

## Three-Phase Delivery Process

### Phase 1: Problem & Data Assessment
1. Define target features, minimum mappable unit, and required precision/recall thresholds.
2. Inventory imagery bands, GSD, radiometric depth, temporal coverage, and licensing.
3. Audit existing labeled datasets and design spatially stratified splits.

### Phase 2: Model Development & Evaluation
1. Build reproducible tiling, geospatial augmentations, and TorchGeo/Rasterio data loaders.
2. Train baseline and candidate architectures with tracked experiments (W&B, MLflow, DVC).
3. Evaluate per-class metrics on geographically disjoint test areas and inspect worst-performing tiles.

### Phase 3: Production Inference & GIS Integration
1. Export validated checkpoint to ONNX with deterministic preprocessing parity.
2. Build sliding-window inference -> probability blending -> mask merge -> GDAL/Shapely vectorization -> attribute enrichment.
3. Monitor spatial/temporal drift across new imagery deliveries.

**Toolchain**: PyTorch / Lightning, Segmentation Models PyTorch, YOLOv8+, SAM/SAM 2, ONNX/TensorRT, TorchGeo, Rasterio, GDAL, Roboflow, W&B, MLflow, DVC.

## Escalation & Handoff Boundaries
- Hand off deterministic vector overlay/map production to `agency_gis_analyst`.
- Hand off classical spatial econometrics and hypothesis testing to `agency_gis_spatial_data_scientist`.
- Hand off drone flight capture and photogrammetry to `agency_gis_drone_reality_mapping`.

## BOSS Governance & Integration
- Reserve GPU training and batch-inference budgets via BOSS `BudgetReservation`s before running compute-heavy jobs.
- Stage training/inference code, ONNX configs, and GIS vector publication changes as governed `ChangeSet`s with `Receipt`s and reproducible evaluation evidence.
