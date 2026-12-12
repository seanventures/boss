"""The demo fleet's health model: realistic objectives for what the demo services normally do.

The standard model's 99.9% availability objective is stricter than the demo fleet ever runs (its
services normally fail 0.05-0.25% of data-plane requests, twice that on the control plane), so
under it every region grades Unhealthy and the demo would look broken. Real teams set objectives
for their services; this is the demo's, written as a health-skill dict (S5 turns it into a
``health_model`` skill a BOSS agent manages):

- availability 99.5% and an error budget of 1% (what these services are run to);
- the SLIs pinned to the demo dashboard's signals (data-plane availability, 5xx ratio, p99);
- validated anomalies weighted 0.2 (the standard model gives them 0.05).

With it, the fleet shows a mix: most regions Healthy or Watch, the regions hit by the injected
incidents At risk or worse.
"""
from __future__ import annotations

from typing import Any

from .fleet import SIG_AVAIL, SIG_DATA_ERRORS, SIG_DATA_P99

DEMO_HEALTH_MODEL: dict[str, Any] = {
    "name": "vigil-demo-fleet",
    "version": "1",
    "services": "*",
    "targets": {"availability": 0.995, "error_slo": 0.99, "latency_share": 0.98},
    # Validated anomalies weigh more than in the standard model (0.05): a leak or a drop that
    # the review confirmed should move the grade before it becomes an outage.
    "weights": {"availability": 0.45, "latency": 0.15, "errors": 0.15, "saturation": 0.05,
                "anomaly": 0.2},
    "slis": {"availability": {"signal": SIG_AVAIL, "source": "request"},
             "errors": {"signal": SIG_DATA_ERRORS},
             "latency": {"signal": SIG_DATA_P99}},
}


def demo_health_model() -> dict[str, Any]:
    import copy

    return copy.deepcopy(DEMO_HEALTH_MODEL)


#: The same objectives as the task's settings override: the region, group and fleet roll-up
#: judges availability against ``settings.health.availability_target`` (the skill's targets
#: apply to the services it names), so the demo task sets both.
DEMO_TASK_SETTINGS: dict[str, Any] = {
    "health": {"availability_target": 0.995, "error_slo": 0.99},
}


def demo_task_settings() -> dict[str, Any]:
    import copy

    return copy.deepcopy(DEMO_TASK_SETTINGS)
