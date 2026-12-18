"""The catalogue workflow ``vigil_health_anomaly_report`` (DESIGN §7), installed only in an
org's Operations project (``requires: project_type operations``).

    scope ─► regions (for_each over the scoped regions, by tier, N at once: collect_region)
          ─► fan_in ─► validate ─► impact ─► root_cause ─► render ─► publish ─► learn

``regions`` runs one ``vigil.collect_region`` per region, in the order scope returned them (tier,
then traffic), as many at once as scope worked out from the host's free cores, the task's cap
and the source's rate limit (``concurrency_from``).
"""
from __future__ import annotations

from typing import Any, Callable

KEY = "vigil_health_anomaly_report"


def _run_ref() -> dict[str, str]:
    return {"from_step": "scope", "field": "vigil_run_id"}


def entry(step: Callable[..., dict], from_input: Callable[[str], dict]) -> dict[str, Any]:
    def s(step_id: str, cap: str, nxt: list[str], **inputs: Any) -> dict[str, Any]:
        return step(step_id, cap, {"vigil_run_id": _run_ref(), **inputs}, nxt=nxt)

    scope = step("scope", "vigil.scope", {
        "task_id": {**from_input("task_id"), "default": ""},
        "period_start": {**from_input("period_start"), "default": ""},
        "period_end": {**from_input("period_end"), "default": ""},
        "fired_at": {**from_input("fired_at"), "default": ""},
        "dry_run": {**from_input("dry_run"), "default": False},
        "sample": {**from_input("sample"), "default": 3},
    }, nxt=["regions"])
    collect = step("collect_region", "vigil.collect_region",
                   {"region": {"from_item": ""}, "vigil_run_id": _run_ref()}, nxt=[])
    return {
        "key": KEY,
        "name": "Health & Anomaly Report",
        "description": "Rate the fleet's health and find anomalies across every region a Vigil "
                       "task covers, validate them, and publish the report.",
        "objective": (
            "For the task's period, collect each region's signals (tier-0 regions first, several "
            "at once), detect anomalies with statistics at no model cost, compare each region "
            "with its peers, group findings into problems, rate health availability first, "
            "check every finding deterministically, and render the Health & anomaly report. "
            "Nothing leaves the team without a person's approval. Every metric, finding and "
            "report is a file on the Vigil store, never a database row."),
        "work_class": "any",
        "requires": {"project_type": "operations"},
        "more_tests": False,
        "steps": [
            scope,
            {"id": "regions", "kind": "for_each", "items": "steps.scope.output.regions",
             "body": "collect_region", "max_items": 1000, "concurrency": 4,
             "concurrency_from": "steps.scope.output.concurrency", "next": ["fan_in"]},
            collect,
            s("fan_in", "vigil.fan_in", ["validate"]),
            s("validate", "vigil.validate", ["impact"]),
            s("impact", "vigil.impact", ["root_cause"]),
            s("root_cause", "vigil.root_cause", ["render"], prepare_report=True),
            s("render", "vigil.render", ["publish"]),
            s("publish", "vigil.publish", ["learn"],
              report_version={"from_step": "render", "field": "report_version"}),
            s("learn", "vigil.learn", []),
        ],
    }


DEMO_KEY = "vigil_demo_fleet"


def demo_entry(step: Callable[..., dict], from_input: Callable[[str], dict]) -> dict[str, Any]:
    """``vigil_demo_fleet``: load the demo fleet (12 regions x 4 services, labelled incidents)
    into the Operations project's metric floor, so a first Vigil task has data to review. Run by
    the getting-started API (POST /v1/vigil/demo-fleet) or by hand."""
    return {
        "key": DEMO_KEY,
        "name": "Load the Vigil demo fleet",
        "description": "Seed the Operations project with the demo fleet's metrics (with known "
                       "incidents) to try Vigil on.",
        "objective": ("Write the demo fleet's five weeks of 5-minute metrics into this project's "
                      "metric floor through BOSS's own write path, replacing an earlier demo "
                      "load. No model is used and nothing leaves BOSS."),
        "work_class": "any",
        "requires": {"project_type": "operations"},
        "more_tests": False,
        "steps": [step("load", "vigil.demo_load", {
            "weeks": {**from_input("weeks"), "default": 5}}, nxt=[])],
    }


FIELD_TEXT: dict[str, dict[str, Any]] = {
    "weeks": {"type": "integer", "title": "Weeks of demo data (optional)",
              "description": "How many weeks of history the demo fleet gets (the baseline needs "
                             "four, plus the week under review).", "examples": [5]},
    "task_id": {"type": "string", "title": "Vigil task",
                "description": "The Vigil task to run (Tasks). Its schedule starts this for you.",
                "examples": ["vt_0123456789abcdef"]},
    "period_start": {"type": ["string", "integer"], "title": "Period start (optional)",
                     "description": "Where the period starts; by default the task's period "
                                    "length before its end.", "examples": ["2026-12-01T00:00:00Z"]},
    "period_end": {"type": ["string", "integer"], "title": "Period end (optional)",
                   "description": "Where the period ends; by default now.",
                   "examples": ["2026-12-08T00:00:00Z"]},
    "fired_at": {"type": "string", "title": "Fired at (optional)",
                 "description": "When the schedule fired; the period ends here.",
                 "examples": ["2026-12-08T06:00:00Z"]},
    "dry_run": {"type": "boolean", "title": "Dry run (optional)",
                "description": "Run on a sample of regions and publish nothing.",
                "examples": [False]},
    "sample": {"type": "integer", "title": "Dry-run sample (optional)",
               "description": "How many regions a dry run covers (the most important first).",
               "examples": [3]},
}

DEMO_BRIEF: dict[str, Any] = {
    "directive": ("Load the demo?",
                  "Seeds the Operations project with the demo fleet so a Vigil task has data."),
    "example": {"title": "Demo fleet", "directive": "Load the Vigil demo fleet."},
}

BRIEF: dict[str, Any] = {
    "directive": ("Which review?",
                  "Started by a Vigil task's schedule or its Run now: the task says which "
                  "regions, signals and health model."),
    "example": {"title": "Weekly fleet health",
                "directive": "Run the weekly health and anomaly review for the Highest traffic regions."},
}
