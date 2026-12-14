"""The built-in sample task: "Sample: weekly health from a dashboard" (BOSSAPP-1689).

One supported, read-only template a team can compare its own setup against: the demo dashboard
over the demo fleet, the neutral region groups, a weekly schedule, the Balanced noise profile
and the internal HTML report. ``describe()`` says what it is (the task definition, its trigger,
the workflow and its steps, what the report shows); ``use()`` makes a real task from it, with
whatever it needs that the org does not have yet (the demo regions and neutral groups, a metric
source over the Operations project's floor, the demo signal set). Nothing that exists is
changed. docs/product/VIGIL_SAMPLE_TASK.md is the same story in prose.

No numpy here: the API imports this module (the demo fleet is imported only inside ``use``).
"""
from __future__ import annotations

import copy
from typing import Any, Mapping

from sqlalchemy import text

SAMPLE_ID = "weekly-health-from-a-dashboard"
SAMPLE_NAME = "Sample: weekly health from a dashboard"
SAMPLE_SOURCE_NAME = "Demo fleet (BOSS metric floor)"
SAMPLE_SET_NAME = "Demo fleet dashboard"
DOC = "docs/product/VIGIL_SAMPLE_TASK.md"

#: The neutral groups the sample covers (regions.SAMPLE_FLEETS without the restricted one):
#: a sample never makes a restricted group.
SAMPLE_GROUPS: tuple[str, ...] = ("Highest traffic", "Newest regions", "All other regions")

#: The definition the sample makes, without the two ids ``use`` fills in (the demo signal set
#: and the metric source): exactly what POST /v1/vigil/tasks takes.
DEFINITION: dict[str, Any] = {
    "name": SAMPLE_NAME,
    "description": "Weekly health and anomaly review of the demo fleet, read from its Grafana "
                   "dashboard: thresholds from the panels, Balanced noise profile, HTML report.",
    "signal_set_id": "<the demo dashboard's signal set>",
    "source_id": "<the metric source over the Operations project's floor>",
    "region_selector": {"groups": list(SAMPLE_GROUPS)},
    "health_model": {"standard": True, "skills": []},
    "period": {"days": 7},
    "outputs": {"internal": True, "confluence": None},
    "run_as": "service",
    "approval": {"publish": "auto"},
    "settings": {"noise": {"profile": "balanced"}},
    "schedule": {"cadence": "weekly", "weekday": 0, "hour": 6, "minute": 0, "timezone": "UTC"},
}

TRIGGER: dict[str, Any] = {
    "schedule": "Mondays 06:00 UTC: the workflow's schedule starts a run for the 7 days that "
                "end then.",
    "run_now": "Run now (Tasks › the task) starts the same workflow for the latest 7 days; "
               "Dry run previews 3 regions and publishes nothing.",
    "api": ["POST /v1/vigil/tasks/{task_id}/run", "POST /v1/vigil/tasks/{task_id}/dry-run"],
}

#: What the report shows for the demo fleet under the Balanced profile (the incidents the demo
#: fleet injects in its final week, vigil/demo/fleet.py). Generic words: no customer, no service.
EXPECTED: dict[str, Any] = {
    "threshold_breaches": [
        "Sev2: the data-plane 5xx ratio in eu-central-1, about 8% against the 5% line, for about "
        "40 minutes (the injected error burst).",
        "Sev2: data-plane availability in eu-central-1 below its 99% line in the same window.",
        "Sev3: a short 5xx blip in eu-central-1 two days earlier (about 15 minutes past the 1% "
        "line), with availability past its line for the same 15 minutes. Strict does not "
        "report it; Sensitive also reports a second, 10-minute blip.",
    ],
    "problems": [
        "A memory leak after a release, starting in na-east-1 and reaching eu-west-1, "
        "ap-south-1 and sa-east-1 in waves: one problem, origin na-east-1.",
        "The 5xx burst in eu-central-1 (with its availability drop) as one problem.",
        "A data-plane traffic drop to about a third in ap-east-1 for about 90 minutes.",
        "A p99 latency rise in na-east-1 for about 45 minutes, below its Sev3 line: found by the "
        "statistical detectors and marked below threshold.",
    ],
    "pattern_shifts": ["The daily traffic peak in eu-north-1 moves four hours later for the "
                       "whole week (its own section, never an incident)."],
    "not_reported": ["A 30-minute scrape gap in na-west-1: missing data, not lost traffic, so "
                     "validation rejects it."],
    "files": ["report/v<N>.html", "report/v<N>.json", "report/v<N>.md"],
}


def workflow() -> dict[str, Any]:
    """The workflow every Vigil task runs (catalogue ``vigil_health_anomaly_report``) and its
    steps, read from the catalogue entry itself so this never drifts from it."""
    from . import catalogue

    def step(step_id: str, cap: str, _inputs: Any, nxt: Any = None) -> dict[str, Any]:
        return {"id": step_id, "capability": cap}

    entry = catalogue.entry(step, lambda _k: {})
    steps = [{"id": s["id"], "capability": s.get("capability") or s.get("kind")}
             for s in entry["steps"]]
    return {"key": entry["key"], "name": entry["name"], "project": "Operations",
            "steps": steps}


def describe() -> dict[str, Any]:
    """The sample, read-only: what "Use this sample" would make and how it runs."""
    return {"id": SAMPLE_ID, "name": SAMPLE_NAME, "read_only": True, "built_in": True,
            "summary": DEFINITION["description"], "definition": copy.deepcopy(DEFINITION),
            "trigger": copy.deepcopy(TRIGGER), "workflow": workflow(),
            "expected": copy.deepcopy(EXPECTED), "doc": DOC,
            "needs": ["The Operations project", "The demo fleet loaded (Getting started)"]}


def _existing_task(connection: Any, org_id: str) -> Any:
    return connection.execute(text(
        "SELECT id FROM vigil_tasks WHERE org_id = :o AND name = :n AND status <> 'archived' "
        "ORDER BY created_at LIMIT 1"), {"o": org_id, "n": SAMPLE_NAME}).scalar()


def use(connection: Any, app_settings: Any, org_id: str, *, actor: str) -> dict[str, Any]:
    """Make a real task from the sample (idempotent: a live task made from it is returned).
    Adds only what is missing: the neutral groups, the demo regions, a floor source over the
    Operations project and the demo signal set."""
    from . import operations, regions as rg, sources_config as sc, tasks
    from .demo import fleet
    from .demo.load import demo_dashboard

    found = _existing_task(connection, org_id)
    if found:
        return {"task": tasks.get_task(connection, org_id, found), "created": False, "made": {}}
    project = operations.ensure(connection, app_settings, org_id, actor=actor)
    made: dict[str, Any] = {"groups": [], "regions": [], "source": None, "signal_set": None}
    have = {g["name"] for g in rg.list_groups(connection, org_id, may_see_restricted=True)}
    for f in rg.SAMPLE_FLEETS:
        if f["name"] in SAMPLE_GROUPS and f["name"] not in have:
            rg.create_group(connection, org_id, {"name": f["name"], "tier": f["tier"],
                                                 "sort": f["sort"]})
            made["groups"].append(f["name"])
    known = {r["key"] for r in rg.list_regions(connection, org_id, may_see_restricted=True)}
    for r in fleet.regions_catalogue():
        if r["key"] in known:
            continue
        rg.create_region(connection, org_id, {
            "key": r["key"], "display_name": r["display_name"], "tier": r["tier"],
            "traffic_weight": r["traffic_weight"], "labels": r.get("labels") or {},
            "groups": [g for g in r.get("groups") or [] if g in SAMPLE_GROUPS]})
        made["regions"].append(r["key"])
    src = next((s for s in sc.list_sources(connection, org_id) if s["kind"] == "boss_floor"
                and (s.get("config") or {}).get("project_id") == project["project_id"]), None)
    if src is None:
        src = sc.create(connection, org_id, {
            "name": SAMPLE_SOURCE_NAME, "kind": "boss_floor",
            "config": {"project_id": project["project_id"], "scrape_interval_s": fleet.STEP_S}},
            actor=actor)
        made["source"] = src["id"]
    sset = next((s for s in tasks.list_signal_sets(connection, org_id)
                 if s.get("dashboard_uid") == tasks.DEMO_DASHBOARD_UID), None)
    if sset is None:
        sset = tasks.import_signal_set(connection, app_settings, org_id, actor=actor,
                                       name=SAMPLE_SET_NAME, dashboard=demo_dashboard())
        made["signal_set"] = sset["id"]
    definition = {**copy.deepcopy(DEFINITION), "signal_set_id": sset["id"],
                  "source_id": src["id"]}
    task = tasks.create_task(connection, app_settings, org_id, definition, actor=actor)
    return {"task": task, "created": True, "made": made}


def definition_for(signal_set_id: str, source_id: str) -> Mapping[str, Any]:
    """The sample's definition with real ids (for tests and the doc's example)."""
    return {**copy.deepcopy(DEFINITION), "signal_set_id": signal_set_id, "source_id": source_id}
