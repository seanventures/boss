"""The pack OPS SCHEMA (Phase 5, docs/packs/OPS.md): what a Solution Pack ships so Vigil can run
it — components by generic archetype, metrics, SLOs, dashboards, alert rules, runbooks and Vigil
anomaly tasks, each with the remediation the loop takes when it fires.

The `ops` section of boss-pack.yaml is validated against OPS_SECTION_SCHEMA (the manifest schema
embeds it). Every field this phase added is OPTIONAL, so a pack written before it (the hello
pack) still validates; a pack that declares ``format: boss-pack-ops/v1`` is held to the full
companion contract by ``ops_findings`` (every metric typed and placed on a component, every alert
and task evaluable, every task with a remediation).

GENERIC ARCHETYPES, NEVER SERVICE NAMES. A component is one of ARCHETYPES — the control plane
(configuration, admin, routing), the data plane (the request path), a fleet (many like workers),
async (queues, ingest, schedulers) or stateful (the database, object storage). Vigil's detectors,
the root-cause agent's context and the dashboards all speak archetypes, so one pack's ops content
reads the same as another's and the loop needs no per-pack code.
"""
from __future__ import annotations

from typing import Any, Mapping

#: The ops document format marker (the strict companion contract).
OPS_FORMAT = "boss-pack-ops/v1"

#: The generic component archetypes. Never a product or service name.
ARCHETYPES = ("control_plane", "data_plane", "fleet", "async", "stateful")

#: Vigil's signal kinds (vigil.kinds.KINDS), repeated here so the pack format never imports the
#: statistics package; test_pack_ops_schema checks the two stay equal.
SIGNAL_KINDS = ("availability", "latency", "errors", "traffic", "saturation", "queue",
                "business", "other")
DIRECTIONS = ("up_bad", "down_bad", "both")
METRIC_KINDS = ("counter", "gauge", "histogram", "ratio")

#: How a Vigil task decides something is wrong. ``seasonal_anomaly`` runs Vigil's statistical
#: suite (vigil.detect.suite) against the baseline weeks; ``threshold`` holds a metric to a line
#: for a duration; ``projection`` projects a backlog against its clearance rate (SLA breach
#: risk); ``gap`` is "no data where data was expected" (ingest stall).
METHODS = ("seasonal_anomaly", "threshold", "projection", "gap")

#: What the loop does once a task's finding is confirmed.
#:   governed_fix    root cause -> proposed fix -> a governed BOSS code task -> deploy -> verify
#:   customization   root cause -> a configuration change proposed through the Customization
#:                   Agent (still governed: overlay diff + approval), then verify
#:   notify          root cause and notify the owners; no change is proposed
REMEDIATION_MODES = ("governed_fix", "customization", "notify")

OPS = ("<", "<=", ">", ">=")
SEVERITIES = ("info", "warning", "critical")

_ID = {"type": "string", "pattern": r"^[a-z][a-z0-9_-]{0,63}$"}
_METRIC_NAME = {"type": "string", "pattern": r"^[a-zA-Z_:][a-zA-Z0-9_:]{0,127}$"}
_NONEMPTY = {"type": "string", "minLength": 1}
_DURATION = {"type": "string", "pattern": r"^\d+(s|m|h|d)$"}

_COMPARISON = {
    "op": {"enum": list(OPS)},
    "threshold": {"type": "number"},
    "for": _DURATION,
}

OPS_SECTION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["metrics", "dashboards", "alerts", "runbooks", "vigil_tasks"],
    "properties": {
        "format": {"const": OPS_FORMAT},
        "components": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["key", "archetype"],
                "properties": {"key": _ID, "archetype": {"enum": list(ARCHETYPES)},
                               "description": {"type": "string"}},
            },
        },
        "metrics": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["name"],
                "properties": {
                    "name": _NONEMPTY,
                    "kind": {"type": "string"},
                    "description": {"type": "string"},
                    "signal": {"enum": list(SIGNAL_KINDS)},
                    "direction": {"enum": list(DIRECTIONS)},
                    "unit": {"type": "string"},
                    "component": _ID,
                    # PromQL over the app's /metrics; ``$app`` is the installed app's job label.
                    "query": {"type": "string"},
                    "quantile": {"type": "number", "exclusiveMinimum": 0, "exclusiveMaximum": 1},
                },
            },
        },
        "slos": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["name", "metric", "op", "target", "objective", "window"],
                "properties": {
                    "name": _ID,
                    "description": {"type": "string"},
                    "metric": _METRIC_NAME,
                    "op": {"enum": list(OPS)},
                    "target": {"type": "number"},
                    # the share of the window's buckets that must meet the target
                    "objective": {"type": "number", "exclusiveMinimum": 0, "maximum": 1},
                    "window": _DURATION,
                },
            },
        },
        "dashboards": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["title"],
                "properties": {
                    "title": _NONEMPTY, "path": {"type": "string"},
                    "uid": _ID,
                    # metric names drawn as panels; a dashboard with panels is RENDERED by BOSS
                    # (packs.ops.render_dashboard), one with only a path ships its own JSON
                    "panels": {"type": "array", "items": _METRIC_NAME},
                },
            },
        },
        "alerts": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["name", "condition"],
                "properties": {
                    "name": _NONEMPTY, "condition": _NONEMPTY,
                    "severity": {"type": "string"},
                    "metric": _METRIC_NAME, "slo": _ID,
                    "runbook": {"type": "string"},
                    **_COMPARISON,
                },
            },
        },
        "runbooks": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["title", "path"],
                "properties": {"title": _NONEMPTY, "path": _NONEMPTY},
            },
        },
        "vigil_tasks": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["name"],
                "properties": {
                    "name": _NONEMPTY,
                    "schedule": {"type": "string"},
                    "description": {"type": "string"},
                    "signal": _METRIC_NAME,
                    "method": {"enum": list(METHODS)},
                    "slo": _ID,
                    "params": {"type": "object"},
                    # the finding's headline, with {placeholders} the task fills in
                    "raises": {"type": "string"},
                    "notify": {"type": "array", "items": _ID},
                    "remediation": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["mode"],
                        "properties": {
                            "mode": {"enum": list(REMEDIATION_MODES)},
                            # how long after the deploy the metric must hold to call it fixed
                            "verify_for": _DURATION,
                            "max_attempts": {"type": "integer", "minimum": 1, "maximum": 5},
                        },
                    },
                },
            },
        },
    },
}


def duration_s(text: str) -> int:
    """``"15m"`` -> 900. The schema has already held the shape."""
    n, unit = int(text[:-1]), text[-1]
    return n * {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]


def ops_findings(ops: Any) -> list[str]:
    """The cross-references and the strict v1 contract the schema cannot say, each as
    ``<json-path>: <message>``. Run after the schema holds."""
    if not isinstance(ops, Mapping):
        return []
    errors: list[str] = []
    strict = ops.get("format") == OPS_FORMAT
    components = {c["key"] for c in ops.get("components") or []}
    metrics = {m["name"]: m for m in ops.get("metrics") or []}
    slos = {s["name"]: s for s in ops.get("slos") or []}
    runbooks = {r["path"] for r in ops.get("runbooks") or []}
    seen: set[str] = set()
    for i, c in enumerate(ops.get("components") or []):
        if c["key"] in seen:
            errors.append(f"$.ops.components[{i}].key: '{c['key']}' is declared twice")
        seen.add(c["key"])
    for i, m in enumerate(ops.get("metrics") or []):
        where = f"$.ops.metrics[{i}]"
        if m.get("component") and m["component"] not in components:
            errors.append(f"{where}.component: '{m['component']}' is not a declared component")
        if strict:
            for need in ("kind", "signal", "component", "query"):
                if not m.get(need):
                    errors.append(f"{where}.{need}: required by {OPS_FORMAT}")
            if m.get("kind") and m["kind"] not in METRIC_KINDS:
                errors.append(f"{where}.kind: '{m['kind']}' is not one of "
                              f"{', '.join(METRIC_KINDS)}")
    for i, s in enumerate(ops.get("slos") or []):
        if s["metric"] not in metrics:
            errors.append(f"$.ops.slos[{i}].metric: '{s['metric']}' is not a declared metric")
    for i, d in enumerate(ops.get("dashboards") or []):
        for j, p in enumerate(d.get("panels") or []):
            if p not in metrics:
                errors.append(f"$.ops.dashboards[{i}].panels[{j}]: '{p}' is not a declared "
                              "metric")
        if strict and not d.get("panels") and not d.get("path"):
            errors.append(f"$.ops.dashboards[{i}]: names panels or ships a path")
    for i, a in enumerate(ops.get("alerts") or []):
        where = f"$.ops.alerts[{i}]"
        if a.get("metric") and a["metric"] not in metrics:
            errors.append(f"{where}.metric: '{a['metric']}' is not a declared metric")
        if a.get("slo") and a["slo"] not in slos:
            errors.append(f"{where}.slo: '{a['slo']}' is not a declared SLO")
        if a.get("runbook") and a["runbook"] not in runbooks:
            errors.append(f"{where}.runbook: '{a['runbook']}' is not a declared runbook path")
        if a.get("severity") and strict and a["severity"] not in SEVERITIES:
            errors.append(f"{where}.severity: '{a['severity']}' is not one of "
                          f"{', '.join(SEVERITIES)}")
        if strict and not (a.get("metric") and a.get("op") and "threshold" in a):
            errors.append(f"{where}: {OPS_FORMAT} alerts name metric, op and threshold so BOSS "
                          "can evaluate and render them")
    for i, t in enumerate(ops.get("vigil_tasks") or []):
        where = f"$.ops.vigil_tasks[{i}]"
        if t.get("signal") and t["signal"] not in metrics:
            errors.append(f"{where}.signal: '{t['signal']}' is not a declared metric")
        if t.get("slo") and t["slo"] not in slos:
            errors.append(f"{where}.slo: '{t['slo']}' is not a declared SLO")
        if strict:
            for need in ("signal", "method", "remediation"):
                if not t.get(need):
                    errors.append(f"{where}.{need}: required by {OPS_FORMAT}")
            if t.get("method") == "threshold" and not t.get("slo"):
                errors.append(f"{where}.slo: a threshold task holds its signal to an SLO")
    return errors
