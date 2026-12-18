"""Vigil's workflow capabilities (``vigil.*``), registered in the workflow capabilities registry
(``services.workflow_capabilities``) and run in-process by the capability runner.

    vigil.scope           task -> regions (run order), signals, health model, period, baseline;
                          opens the run folder; the for_each items and its concurrency
    vigil.collect_region  the for_each body: collect, profile, detect for ONE region; two retries;
                          a region that still fails is "not collected" and the run goes on
    vigil.fan_in          peers across groups, problems (topology from health skills, else by
                          service label), health with heatmap and history, lifecycle vs the
                          previous report of the same task
    vigil.validate        the deterministic checks (verify.py) with the change feed; the
                          validator agent (validator.py) adjudicates disagreements only
    vigil.impact          log templates for the problems' windows, then ticket matching
                          through the tickets connectors (impact.py)
    vigil.render          report/vN.json -> .html, .md, .confluence.xml
    vigil.publish         internal: automatic; Confluence: the existing approve-a-diff proposal
    vigil.root_cause      the root-cause agent (rootcause.py) on the root-cause engine and model:
                          critical problems, at most max_per_run, within budget; report v2
    vigil.learn           seals the run folder and ends the run (feedback arrives by API)

THE DATA RULE. Every step reads and writes the run folder through the Vigil store, never
Postgres; the run index (vigil_runs) gets counts (numbers) only. The deterministic steps are
tier 0 (no model, no person) and run unattended; ``vigil.publish`` is tier 1 because what it
proposes may leave the team, which a person approves.

Declarations are plain dicts so the registry can import them without importing numpy.
"""
from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any, Mapping, Optional

KEYS = ("vigil.scope", "vigil.collect_region", "vigil.fan_in", "vigil.validate", "vigil.impact",
        "vigil.render", "vigil.publish", "vigil.root_cause", "vigil.learn")

_COMMON = dict(family="monitor", captain="sre", tool=None, is_code=True)

DECLARATIONS: tuple[dict[str, Any], ...] = (
    dict(key="vigil.scope", label="Scope the review",
         summary="Resolve the task's regions, signals, health model and period, and open the "
                 "run's folder on the Vigil store.",
         risk_tier=0, optional_inputs=("task_id", "period_start", "period_end", "fired_at",
                                       "dry_run", "sample"),
         produces=("vigil_run_id", "regions", "region_count", "concurrency", "period",
                   "report_version", "dry_run", "status"),
         typical_minutes=1, **_COMMON),
    dict(key="vigil.collect_region", label="Collect, profile and detect one region",
         summary="Pull the region's 5-minute aggregates and baseline weeks, profile each series "
                 "and run the detectors. A region that fails twice more is marked not collected.",
         risk_tier=0, optional_inputs=("region", "vigil_run_id"),
         produces=("index", "status", "series", "findings", "reason"),
         typical_minutes=2, **_COMMON),
    dict(key="vigil.fan_in", label="Group problems and rate health",
         summary="Compare regions with their peers, group findings into problems and score "
                 "health per service, region, group and fleet.",
         risk_tier=0, optional_inputs=("vigil_run_id",),
         produces=("findings", "problems"),
         typical_minutes=1, **_COMMON),
    dict(key="vigil.validate", label="Validate the findings",
         summary="Deterministic checks on every finding: re-query and change point, coverage, "
                 "alternate source, baseline sensitivity, peers and known changes. The "
                 "validator agent adjudicates only the findings whose checks disagree.",
         risk_tier=0, optional_inputs=("vigil_run_id",),
         produces=("validated", "confirmed", "inconclusive", "rejected"),
         typical_minutes=2, **_COMMON),
    dict(key="vigil.impact", label="Match customer impact",
         summary="Tickets opened in a problem's window that share its service, region or "
                 "error signature, and unmatched ticket spikes.",
         risk_tier=0, optional_inputs=("vigil_run_id",), produces=("tickets",),
         typical_minutes=1, **_COMMON),
    dict(key="vigil.render", label="Render the report",
         summary="The report as JSON, a self-contained HTML page, Confluence storage format and "
                 "Markdown, as version N of the period.",
         risk_tier=0, optional_inputs=("vigil_run_id",),
         produces=("report", "html", "report_version"),
         typical_minutes=1, **_COMMON),
    dict(key="vigil.publish", label="Publish the report",
         summary="Internal publishing is automatic; a Confluence page is proposed as a diff a "
                 "person approves.",
         risk_tier=1, optional_inputs=("vigil_run_id", "report_version"),
         produces=("published", "confluence"), typical_minutes=1, **_COMMON),
    dict(key="vigil.root_cause", label="Find root causes",
         summary="Investigate the validated critical problems (at most three per run, within "
                 "budget) on the root-cause engine and model, and re-render the report with "
                 "the root causes.",
         risk_tier=0, optional_inputs=("vigil_run_id", "prepare_report"),
         produces=("candidates", "investigated", "report_version", "status"),
         typical_minutes=1, **_COMMON),
    dict(key="vigil.learn", label="Learn and close the run",
         summary="Record feedback for tuning, seal the run folder and close the run.",
         risk_tier=0, optional_inputs=("vigil_run_id",),
         produces=("status", "files", "expires_at"), typical_minutes=1, **_COMMON),
    dict(key="vigil.demo_load", label="Load the demo fleet",
         summary="Write the demo fleet's metrics (12 regions, 4 services, labelled incidents) "
                 "into this Operations project's metric floor, replacing an earlier demo load.",
         risk_tier=0, optional_inputs=("weeks",),
         produces=("series", "points", "start", "end", "regions", "status"),
         typical_minutes=3, **_COMMON),
)


class NothingToReview(Exception):
    """The run was started without a Vigil task: every step records that and moves on."""


# ── runner entry ──────────────────────────────────────────────────────────────────────────────

def run(key: str, connection: Any, ctx: Any, project_id: str, step: Mapping[str, Any],
        context: Mapping[str, Any], inputs: Mapping[str, Any]) -> dict[str, Any]:
    """Dispatch one ``vigil.*`` step (workflow_capability_runner._perform_toolless)."""
    app_settings = getattr(ctx, "settings", None)
    if app_settings is None:
        from ..config import get_settings

        app_settings = get_settings()
    fn = _HANDLERS[key]
    from . import runlog

    log = None if key in _UNLOGGED_START else _open_log(connection, app_settings, key, context, inputs)
    if log is not None and key not in _SAYS_OWN_START:
        log.line(f"{runlog.STEP_WORDS.get(key, key)} started")
    t0 = time.monotonic()
    try:
        with runlog.logging_to(log):
            out = fn(connection, app_settings, project_id, dict(context), dict(inputs))
    except NothingToReview as why:
        # No task: an empty review (the for_each goes through no regions), said on every step.
        empty = {"regions": [], "region_count": 0, "concurrency": 1} if key == "vigil.scope" else {}
        return {"capability": key, "tool": None, "status": "not_applicable", "note": str(why),
                **empty}
    except Exception as error:
        if log is not None and _is_wait(error):
            runlog.wait_line(log, runlog.clip(error, 160), kind=str(getattr(error, "kind", "") or "wait"))
        if log is not None and not _is_wait(error):
            log.line(f"{runlog.STEP_WORDS.get(key, key)} failed · {runlog.error_words(error)}",
                     level="error")
            log.flush()
        raise
    _log_end(connection, app_settings, key, context, inputs, out, log,
             seconds=time.monotonic() - t0, project_id=project_id)
    return {"capability": key, "tool": None, "status": out.pop("status", "succeeded"), **out}


# ── the run log (runlog.py): every step's start, end and error, in the run's folder ──────────

#: The scope step makes the run (its folder exists only after it); a demo load has no run.
_UNLOGGED_START = ("vigil.scope", "vigil.demo_load")
#: A collect says it started once it holds a collect slot (a wait is retried, never logged).
_SAYS_OWN_START = ("vigil.collect_region",)
#: Learn seals the folder: nothing may be written after it (it flushes its own lines first).
_NO_END_LINE = ("vigil.learn", "vigil.demo_load")


def _is_wait(error: BaseException) -> bool:
    return type(error).__name__ == "CapabilityWaitError"


def _open_log(connection, app_settings, key, context, inputs, run_id=None):
    """The step's writer on its run's folder, or None (no run yet, or the folder is gone)."""
    from . import runlog, runs

    try:
        rid = run_id or _vigil_run_id(context, inputs)
        row = runs.row(connection, rid)
        if not row:
            return None
        store, prefix = runs.folder_of(app_settings, row)
    except Exception:  # noqa: BLE001 — no log is never a reason to fail a step
        return None
    step = key.split(".", 1)[-1]
    log = runlog.RunLog(store, prefix, step)
    if key == "vigil.collect_region":
        item = inputs.get("region") or context.get("item") or {}
        idx = item.get("index") if isinstance(item, Mapping) else None
        if idx is not None:
            log.shard = runlog.shard_name(step, f"r{int(idx):04d}")
    return log


def _log_end(connection, app_settings, key, context, inputs, out, log, *, seconds,
             project_id: str = "") -> None:
    from . import runlog

    if key in _NO_END_LINE or out.get("status") == "not_applicable":
        return
    if log is None and key == "vigil.scope" and out.get("vigil_run_id"):
        log = _open_log(connection, app_settings, key, context, inputs,
                        run_id=str(out["vigil_run_id"]))
    if log is None:
        return
    level = "error" if str(out.get("status") or "").lower() == "failed" else "info"
    if key == "vigil.collect_region" and not out.get("collected"):
        level = "warn"
    log.line(runlog.summary(key, out, region=log.region, seconds=seconds), level=level)
    if key in _MODEL_STEPS:
        # What the step spent on models, on its own line (every attempt counted).
        try:
            from . import runs

            spent = runs.refresh_spend(connection, project_id or _project_of(
                connection, inputs, context), _vigil_run_id(context, inputs))
            step = key.split(".", 1)[-1]
            log.line(runlog.cost_words(step, (spent.get("step_costs") or {}).get(step)))
        except Exception:  # noqa: BLE001 — a cost line never fails a step
            pass
    log.flush()


#: The steps that may call a model (and say what they spent in the run log).
_MODEL_STEPS = ("vigil.validate", "vigil.render", "vigil.root_cause")


def _project_of(connection, inputs, context) -> str:
    from . import runs

    row = runs.row(connection, _vigil_run_id(context, inputs)) or {}
    return str(row.get("project_id") or "")


def _vigil_run_id(context: Mapping[str, Any], inputs: Mapping[str, Any]) -> str:
    rid = inputs.get("vigil_run_id") or ((context.get("steps") or {}).get("scope") or {}).get(
        "vigil_run_id")
    if not rid:
        raise NothingToReview("This run has no Vigil task to review (it was started without "
                              "task_id), so there is nothing to do.")
    return str(rid)


def _folder(connection: Any, app_settings: Any, run_id: str):
    from . import runs

    return runs.reopen(connection, app_settings, run_id)


def _scope(folder: Any) -> dict[str, Any]:
    from . import pipeline as pl

    scope = pl.read_json(folder, "scope.json")
    if not isinstance(scope, dict):
        from .pipeline import PipelineError

        raise PipelineError("the run folder has no scope.json (the scope step did not finish)")
    return scope


def _settings_of(scope: Mapping[str, Any]):
    from .settings import VigilSettings

    return VigilSettings.from_dict(scope.get("settings") or {})


# ── handlers ──────────────────────────────────────────────────────────────────────────────────

def _scope_step(connection, app_settings, project_id, context, inputs) -> dict[str, Any]:
    from . import tasks

    task_id = str(inputs.get("task_id") or (context.get("input") or {}).get("task_id") or "")
    if not task_id:
        raise NothingToReview("This run was started without a Vigil task (task_id), so there "
                              "is nothing to review.")
    return tasks.open_scope(connection, app_settings, project_id=project_id, task_id=task_id,
                            workflow_run_id=str(context.get("run_id") or ""), inputs=inputs,
                            run_input=context.get("input") or {})


def _collect_step(connection, app_settings, project_id, context, inputs) -> dict[str, Any]:
    from . import pipeline as pl
    from . import runs, tasks

    run_id = _vigil_run_id(context, inputs)
    item = inputs.get("region") or context.get("item")
    if not isinstance(item, Mapping) or "index" not in item:
        raise ValueError("collect_region runs once per region: start it from the for_each")
    folder = _folder(connection, app_settings, run_id)
    scope = _scope(folder)
    index = int(item["index"])
    region = (scope.get("regions") or [])[index]
    slot = take_cpu_slot(connection, _settings_of(scope), index=index)
    from . import runlog

    log = runlog.current()
    if log is not None:
        log.region = str(region.get("key") or "")
    runlog.say(f"collect {region.get('key')} · started · {len(scope.get('signals') or [])} signals · slot {slot}")
    t0 = time.monotonic()
    try:
        source = tasks.source_for_scope(connection, app_settings, scope)
        got = pl.collect_region(region, scope, source)
        if got["coverage"]["status"] != "collected":
            cov = {**got["coverage"], "findings": 0}
            cov["reason"] = (cov.get("reason") or "no data")[:500]
            folder.put(f"coverage/{pl.fs_name(region['key'])}.json", pl.dumps(cov))
            findings = []
        else:
            settings = _settings_of(scope)
            detected = pl.detect_region(region, got["series"], got["baseline"], settings)
            findings = detected["findings"]
            runlog.say(f"detect {region.get('key')} · {len(got['series'])} series · {len(findings)} findings")
            health = pl.region_health(got["series"], got["baseline"], findings, settings, scope)
            cov = pl.write_region(folder, region["key"], got, detected, health)
    except Exception as error:  # noqa: BLE001 — a region never fails the run (DESIGN §3.3)
        # The full reason is in the run's folder (coverage/<region>.json), never a step row.
        runlog.say(f"collect {region.get('key')} · error · {runlog.error_words(error)}", level="error")
        cov = pl.not_collected(folder, region, f"{type(error).__name__}: {error}")
        cov["error_class"] = type(error).__name__
        findings = []
    collected = cov["status"] == "collected"
    runs.increment_counts(connection, run_id, {
        "regions_collected" if collected else "regions_not_collected": 1,
        "series": int(cov.get("series") or 0), "region_findings": len(findings)})
    return {"index": index, "status": "succeeded", "collected": collected,
            "series": int(cov.get("series") or 0), "findings": len(findings),
            "reason": None if collected else _error_class(cov), "cpu_slot": slot,
            "seconds": round(time.monotonic() - t0, 2)}


#: The advisory-lock namespace of the install-wide collect budget (two-int form: key, slot).
CPU_SLOT_KEY = 0x56474C   # "VGL"


def cpu_budget(settings: Any, host: Any = None) -> int:
    """How many region collects the whole install runs at once: the configured budget
    (``parallelism.cap`` less ``parallelism.cpu_reserve``), within for_each's ceiling. It is
    configuration, not this host's core count, so every API and worker process agrees on it.
    (``host`` is kept for callers; it is not read.)"""
    del host
    cap = int(settings.parallelism.cap)
    reserve = int(settings.parallelism.cpu_reserve)
    return max(1, min(20, cap - reserve))


#: How long a collect that found every slot taken waits before trying again (seconds, before
#: jitter). It waits as a workflow WAIT, not an attempt, holding no database connection.
SLOT_WAIT_S = 5


def take_cpu_slot(connection: Any, settings: Any, *, host: Any = None,
                  index: int = 0) -> int:
    """A slot of the install-wide budget, held for this step's transaction (a lease the database
    releases on commit, rollback or a crashed worker). Never blocks: when every slot is taken
    it raises the runner's CapabilityWaitError, so the step's transaction ends, its connection
    goes back to the pool, and the step is tried again after a short jittered wait.

    Roughly FIFO: a region tries the slots starting at its own index's turn, so the items of
    one run spread over the slots instead of all contending for slot 0 first."""
    import random

    from sqlalchemy import text

    from ..services.workflow_capability_runner import CapabilityWaitError

    n = cpu_budget(settings)
    for k in range(n):
        i = (int(index) + k) % n
        if connection.execute(text("SELECT pg_try_advisory_xact_lock(:k, :i)"),
                              {"k": CPU_SLOT_KEY, "i": i}).scalar():
            return i
    raise CapabilityWaitError(
        f"all {n} Vigil collect slots are in use; this region waits its turn",
        wait_seconds=SLOT_WAIT_S + random.randint(0, SLOT_WAIT_S), kind="vigil_cpu_slot")


def _error_class(cov: Mapping[str, Any]) -> str:
    """A short class for a step row (never the raw text, which stays in the folder)."""
    if cov.get("error_class"):
        return str(cov["error_class"])[:60]
    failed = cov.get("signals_failed") or []
    if failed:
        return f"source_{failed[0].get('reason') or 'error'}"[:60]
    return "no_data"


def _fan_in_step(connection, app_settings, project_id, context, inputs) -> dict[str, Any]:
    from . import pipeline as pl
    from . import runs, tasks

    run_id = _vigil_run_id(context, inputs)
    folder = _folder(connection, app_settings, run_id)
    scope = _scope(folder)
    previous = tasks.previous_problems(connection, app_settings, scope)
    if pl.read_json(folder, "annotations.json") is None:
        # Read once per run (a step re-entered on a tick reuses it): planned maintenance marks
        # findings as context before grouping; deploys feed the change evidence.
        from .detect.windows import Finding

        regions = [r["key"] for r in scope.get("regions") or []]
        seen = [Finding.from_dict(d) for r in regions
                for d in pl.read_jsonl(folder, f"findings/{pl.fs_name(r)}.jsonl")]
        folder.put("annotations.json", pl.dumps(
            tasks.annotations_for_scope(connection, app_settings, scope, seen)))
    got = pl.fan_in(folder, scope, _settings_of(scope), previous=previous)
    # Counts only: the grade and the score stay in the run's folder (health.json, the report).
    counts = {k: got[k] for k in ("findings", "peer_findings", "problems", "resolved",
                                  "regions_collected", "regions_not_collected") if k in got}
    runs.add_counts(connection, run_id, counts)
    traffic = got.get("traffic") or {}
    if traffic and not scope.get("dry_run"):
        # Each real run measures every collected region's traffic and refreshes its weight, so
        # "Top N by traffic" and the traffic-weighted roll-ups follow the real load. A dry run
        # changes nothing in the catalogue.
        from . import regions as rg

        refreshed = rg.refresh_traffic(connection, str(scope["org_id"]), traffic)
        counts = {**counts, "traffic_weights_updated": refreshed["updated"]}
    return counts


def _validate_step(connection, app_settings, project_id, context, inputs) -> dict[str, Any]:
    from . import pipeline as pl
    from . import runs, tasks

    run_id = _vigil_run_id(context, inputs)
    folder = _folder(connection, app_settings, run_id)
    scope = _scope(folder)
    from . import changes

    requery = tasks.requery_for_scope(connection, app_settings, scope)
    cov = tasks.coverage_for_scope(connection, app_settings, scope)
    feed = changes.collect(connection, app_settings, scope)
    try:
        ann = pl.read_json(folder, "annotations.json") or {}
    except Exception:  # noqa: BLE001 — annotations are context; a folder without them is fine
        ann = {}
    if ann.get("windows") or ann.get("deploys"):
        from . import annotations as an

        # Maintenance windows from Grafana and its deploy/release annotations join the change
        # feed: the known-changes check and root cause read them like any other change.
        feed = sorted(list(feed) + an.as_changes(ann.get("windows") or [])
                      + list(ann.get("deploys") or []),
                      key=lambda e: (int(e.get("at") or 0), str(e.get("kind")), str(e.get("ref"))))
    settings = _settings_of(scope)
    adjudicate = None
    # A dry run is a preview: deterministic checks only, never an agent (no model spend, and it
    # never queues behind or ahead of a real run's validator agents).
    if ADJUDICATOR is not None and settings.validator.adjudicate and not scope.get("dry_run"):
        from . import engines

        engines.agent_engine("validator", settings)       # refuses a real model in tests

        def adjudicate(open_, findings, sc):  # noqa: E306 — binds this step's connection
            return ADJUDICATOR(connection, app_settings, project_id, folder, open_, findings, sc)
    got = pl.validate(folder, scope, settings, requery=requery,
                      alternate=cov["alternate"], up=cov["up"], resets=cov["resets"],
                      changes=feed, adjudicate=adjudicate,
                      changes_configured=changes.configured(connection, scope))
    runs.add_counts(connection, run_id, got)
    runs.refresh_spend(connection, project_id, run_id)
    return got


def _impact_step(connection, app_settings, project_id, context, inputs) -> dict[str, Any]:
    from . import pipeline as pl
    from . import runs

    run_id = _vigil_run_id(context, inputs)
    folder = _folder(connection, app_settings, run_id)
    got = pl.impact(folder, _scope(folder), {"connection": connection,
                                             "app_settings": app_settings})
    runs.add_counts(connection, run_id, got)
    return got


def _render_step(connection, app_settings, project_id, context, inputs) -> dict[str, Any]:
    from . import pipeline as pl
    from . import runs, weekly_analysis

    run_id = _vigil_run_id(context, inputs)
    folder = _folder(connection, app_settings, run_id)
    scope = _scope(folder)
    row = runs.row(connection, run_id) or {}
    rc = _settings_of(scope).root_cause

    def review_week(doc):
        if doc["period"]["end_ts"] - doc["period"]["start_ts"] != 7 * 86400:
            return None
        if not rc.weekly_analysis or (scope.get("dry_run") and not rc.analyze_previews):
            return {"status": "skipped", "reason": "Model analysis is disabled for this run or preview."}
        return weekly_analysis.generate(connection, app_settings, project_id, run_id, doc, rc)

    got = pl.render(folder, scope, review_week=review_week, version=int(row.get("version") or 1),
                    expires_at=folder.manifest.expires_at,
                    run={"vigil_run_id": run_id,
                         "workflow_run_id": str(context.get("run_id") or "")},
                    spend=lambda: runs.refresh_spend(connection, project_id, run_id)
                    .get("step_costs"))
    runs.add_counts(connection, run_id, got["counts"])
    runs.refresh_spend(connection, project_id, run_id)
    return {"report": got["report"], "html": got["html"], "markdown": got["markdown"],
            "confluence": got["confluence"], "report_version": int(row.get("version") or 1),
            "problems_new": got["counts"]["problems_new"]}


def _publish_step(connection, app_settings, project_id, context, inputs) -> dict[str, Any]:
    run_id = _vigil_run_id(context, inputs)
    folder = _folder(connection, app_settings, run_id)
    scope = _scope(folder)
    outputs = scope.get("outputs") or {}
    out: dict[str, Any] = {"published": ["internal"], "confluence": None}
    if scope.get("dry_run"):
        return {**out, "published": [], "note": "dry run: nothing is published"}
    conf = outputs.get("confluence") or None
    if conf:
        from . import publish

        version = int(inputs.get("report_version") or scope.get("report_version") or 1)
        try:
            filed = publish.propose(connection, app_settings, project_id=project_id,
                                    folder=folder, scope=scope, conf=conf, version=version)
            out["confluence"] = {k: filed.get(k) for k in ("status", "decision_id",
                                                           "consent_id", "operation")}
        except Exception as error:  # noqa: BLE001 — the internal report stands; say which way
            out["confluence"] = {"status": "failed", "error": type(error).__name__}
    return out


def _root_cause_step(connection, app_settings, project_id, context, inputs) -> dict[str, Any]:
    from . import pipeline as pl

    run_id = _vigil_run_id(context, inputs)
    folder = _folder(connection, app_settings, run_id)
    scope = _scope(folder)
    settings = _settings_of(scope)
    version = int(scope.get("report_version") or 1)
    path = f"report/v{version}.json"
    doc = pl.read_json(folder, path)
    if doc is None and inputs.get("prepare_report"):
        # RCA selects problems from the validated report. Generate that input without
        # running weekly model analysis until RCA has finished.
        pl.render(folder, scope, version=version, expires_at=folder.manifest.expires_at,
                  run={"vigil_run_id": run_id, "workflow_run_id": str(context.get("run_id") or "")})
        doc = pl.read_json(folder, path)
    from .rootcause import left_out, mark_not_investigated, select

    auto = select(doc or {}, settings)
    if scope.get("dry_run"):
        auto = []
    marked = False
    if auto:
        # THE CAP LEAVES SOME OUT: each says so on its card ("not investigated (cap N)"), with
        # Investigate to run it now, instead of silently having no card.
        cap = int(settings.root_cause.max_per_run)
        for pid in left_out(doc, settings):
            marked = mark_not_investigated(folder, pid, f"cap {cap}") or marked
    if ROOT_CAUSE is not None and auto:
        from . import engines, runs

        engines.agent_engine("root_cause", settings)       # refuses a real model in tests
        got = ROOT_CAUSE(connection, app_settings, folder, scope, auto,
                         run={"vigil_run_id": run_id,
                              "workflow_run_id": str(context.get("run_id") or "")},
                         render_anyway=marked)
        from . import jobs

        # EVERY AGENT DOLLAR OF THE RUN, cumulative across attempts and retries (validator
        # and root cause, read from the agent runs themselves, never a per-attempt value).
        del jobs
        runs.refresh_spend(connection, project_id, run_id)
        return got
    return {"candidates": auto, "engine": settings.root_cause.engine,
            "model": settings.root_cause.model, "status": "succeeded",
            "note": ("the root-cause agent is not connected; these problems would be "
                     "investigated automatically") if auto else
            "no validated problem at or above the automatic severity; investigate any "
            "problem on demand"}


def _learn_step(connection, app_settings, project_id, context, inputs) -> dict[str, Any]:
    from . import runs, tasks

    run_id = _vigil_run_id(context, inputs)
    folder = _folder(connection, app_settings, run_id)
    from . import jobs

    del jobs
    runs.refresh_spend(connection, project_id, run_id)
    from . import runlog

    runlog.say("learn · sealing the run folder")
    log = runlog.current()
    if log is not None:
        log.flush()           # before the listing: the seal covers the log too
    runs.seal_listing(folder)
    done = runs.complete(connection, folder)
    tasks.note_finished(connection, run_id)
    return {"status": "succeeded", "files": done["file_count"], "bytes": done["bytes"],
            "expires_at": done["expires_at"], "vigil_status": done["status"],
            "note": "feedback on a finding or problem (POST /v1/vigil/runs/{run}/feedback) tunes "
                    "its series; a confirmed root cause is written to the knowledge graph"}


#: How long one pass of the demo load may write before it hands the step back (seconds). The
#: step's lease is LEASE_SECONDS (120): a pass ends well inside it, waits a moment as a
#: workflow WAIT (not an attempt), and the next pass carries on from the load's checkpoints.
DEMO_PASS_S = 45


def _demo_load_step(connection, app_settings, project_id, context, inputs) -> dict[str, Any]:
    """Seed this Operations project's metric floor with the demo fleet, in passes that each end
    inside the step's lease. The load commits per region and service on its own connections and
    checkpoints as it goes (demo.load: resumable, never wiped first), so a pass cut short, a
    lost lease or a retry carries on where it stopped and readers keep seeing the previous demo
    until the new one is complete."""
    import time as _time

    from sqlalchemy import text

    from ..services.workflow_capability_runner import CapabilityWaitError
    from . import operations
    from .demo import load as demo_load

    row = connection.execute(text("SELECT project_type FROM projects WHERE id = :p"),
                             {"p": project_id}).first()
    if row is None or row[0] != operations.TYPE:
        raise ValueError("the demo fleet loads only into an Operations project")
    weeks = int(inputs.get("weeks") or 5)
    from ..db import get_engine

    got = demo_load.load_demo(get_engine(app_settings), project_id, weeks=weeks,
                              actor="vigil-demo", deadline=_time.monotonic() + DEMO_PASS_S)
    if not got.get("complete"):
        raise CapabilityWaitError(
            f"loading the demo fleet: {got['written']} of {got['of']} region and service "
            "pairs written; carrying on", wait_seconds=1, kind="vigil_demo_load")
    return {"series": got["series"], "points": got["points"], "start": got["start"],
            "end": got["end"], "regions": len(got["regions"]),
            "removed_series": got["removed_series"], "status": "succeeded"}


_HANDLERS = {
    "vigil.scope": _scope_step, "vigil.collect_region": _collect_step,
    "vigil.fan_in": _fan_in_step, "vigil.validate": _validate_step,
    "vigil.impact": _impact_step, "vigil.render": _render_step,
    "vigil.publish": _publish_step, "vigil.root_cause": _root_cause_step,
    "vigil.learn": _learn_step, "vigil.demo_load": _demo_load_step,
}

#: S5's hooks: the validator agent's adjudication of disagreements (``vigil.validator``) and the
#: root-cause agent (``vigil.rootcause``), each on the engine and model from Vigil settings. A
#: test may set either to None to run the deterministic pipeline alone.
def ADJUDICATOR(connection, app_settings, project_id, folder, open_, findings, scope):  # noqa: N802
    from .validator import adjudicate

    return adjudicate(connection, app_settings, project_id, folder, open_, findings, scope)


def ROOT_CAUSE(connection, app_settings, folder, scope, auto, *, run=None,  # noqa: N802
               render_anyway=False):
    from .rootcause import run_step

    return run_step(connection, app_settings, folder, scope, auto, run=run,
                    render_anyway=render_anyway)



def now_ts() -> int:
    return int(datetime.now(timezone.utc).timestamp())
