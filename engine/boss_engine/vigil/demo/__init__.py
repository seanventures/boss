"""The seeded Vigil demo fleet (BOSSAPP-1674): generation, labels, loading and its dashboard."""
from .fleet import DemoPlan, IncidentLabel, incident_labels, plan, regions_catalogue
from .load import demo_dashboard, demo_source, export_labels, load_demo, loaded_end

__all__ = ["DemoPlan", "IncidentLabel", "demo_dashboard", "demo_source", "export_labels", "incident_labels",
           "load_demo", "loaded_end", "plan", "regions_catalogue"]
