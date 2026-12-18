"""Vigil tasks: what a scheduled health and anomaly review covers, when it runs, and its runs
(BOSSAPP-1676; DESIGN §2, §9).

A task is CONFIGURATION (``vigil_tasks`` + ``vigil_task_versions``): a name, a signal set (an
imported Grafana dashboard), a metric source, a region selector, a health model, the outputs,
retention (at most the org's ceiling), a budget, who it runs as, setting overrides and the
publish approval policy. Every change is a new version; an old version can be restored (which is
a new version too). Each task owns one ``workflow_schedules`` row in the org's repo-less
Operations project, firing the catalogue workflow ``vigil_health_anomaly_report``.

Runs:

- **run now**: a new run of the current definition for the latest period;
- **rerun a period**: idempotent on (task, period, definition version): asked twice, it is one
  run, which takes the period's NEXT report version (v2, v3 ...);
- **dry run**: a sample of the regions (the first few in run order), nothing published, the
  report flagged ``dry_run`` and indexed apart (``<task>-dry``) so it never takes a report
  version of the real series.

``vigil_task_runs`` ties each workflow run to its task, definition version and Vigil run (ids,
times and flags only). Report contents are read from the Vigil store through the API.
"""
from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Mapping, Optional, Sequence

from sqlalchemy import text

WORKFLOW_KEY = "vigil_health_anomaly_report"
DRY_SUFFIX = "-dry"
TRIGGERS = ("schedule", "run_now", "rerun", "dry_run")
RUN_AS = ("service", "person")
PUBLISH_POLICIES = ("auto", "person")
DEFINITION_FIELDS = ("name", "description", "signal_set_id", "signal_set_ids", "source_id",
                     "region_selector",
                     "health_model", "period", "outputs", "retention_days", "budget_usd",
                     "run_as", "settings", "approval", "schedule")
MAX_PERIOD_DAYS = 31
#: The seeded demo fleet's dashboard (vigil/demo/dashboard.json).
DEMO_DASHBOARD_UID = "vigil-demo-fleet"


def _restricted_sql() -> str:
    from .runs import RESTRICTED_SQL

    return RESTRICTED_SQL


RESTRICTED = _restricted_sql()


def _status_sql() -> str:
    from .runs import STATUS_SQL

    return STATUS_SQL


STATUS = _status_sql()


class TaskError(ValueError):
    def __init__(self, message: str, status: int = 422) -> None:
        super().__init__(message)
        self.status = status


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(v: Any) -> Optional[str]:
    return v.isoformat() if isinstance(v, datetime) else v


def _ts(v: Any) -> Optional[int]:
    """Epoch seconds from an int, a float, an ISO string or a datetime."""
    if v is None or v == "":
        return None
    if isinstance(v, bool):
        raise TaskError("a time is epoch seconds or an ISO date-time")
    if isinstance(v, (int, float)):
        return int(v)
    if isinstance(v, datetime):
        return int((v if v.tzinfo else v.replace(tzinfo=timezone.utc)).timestamp())
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        raise TaskError(f"{str(v)[:40]!r} is not a time") from None
    return int((d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp())


def _dt(ts: int) -> datetime:
    return datetime.fromtimestamp(int(ts), tz=timezone.utc)


# ── signal sets (imported dashboards) ─────────────────────────────────────────────────────────

def _signal_set_row(r: Mapping[str, Any], *, full: bool = True) -> dict[str, Any]:
    out = {"id": r["id"], "name": r["name"], "source_id": r["source_id"],
           "dashboard_uid": r["dashboard_uid"], "imported_from": r["imported_from"],
           "region_variable": r["region_variable"], "region_label": r["region_label"],
           "version": int(r["version"]), "signal_count": len(r["signals"] or []),
           "updated_at": _iso(r["updated_at"])}
    if full:
        out["signals"] = list(r["signals"] or [])
        out["variables"] = list(r["variables"] or [])
        # None: imported before annotation queries were recorded (a run reads the dashboard's
        # own annotations and the maintenance-tagged ones for it)
        ann = r.get("annotations") if hasattr(r, "get") else None
        out["annotations"] = list(ann) if ann else None
    return out


def _alert_rules(built: Any, dashboard_uid: Optional[str] = None
                 ) -> tuple[Any, Optional[str]]:
    """The source's Grafana alert rules where reachable (the rules API, or the MCP source's
    ``alerting_rules_read`` when it is granted), else None with why: an account that cannot
    read alert rules still imports the dashboard. Returns (rules, note)."""
    import inspect

    fetch = getattr(built, "fetch_alert_rules", None)
    if fetch is None:
        return None, "this source cannot read alert rules"
    try:
        takes_uid = "dashboard_uid" in inspect.signature(fetch).parameters
        got = fetch(dashboard_uid=dashboard_uid) if takes_uid else fetch()
    except Exception as error:  # noqa: BLE001 — alert rules are optional context
        from .redact import line

        return None, "alert rules not read: " + line(
            str(getattr(error, "message", "") or error) or type(error).__name__)[:300]
    return got, None


def _dashboard(connection: Any, app_settings: Any, org_id: str, *,
               dashboard: Optional[Mapping[str, Any]], source_id: Optional[str],
               url: Optional[str], rules_out: Optional[list] = None
               ) -> tuple[dict[str, Any], str]:
    from . import grafana_import as gi
    from . import sources_config as sc

    if dashboard is not None:
        doc = gi.unwrap(dict(dashboard))
        src = sc.get(connection, org_id, source_id) if source_id else None
        if src and src["kind"] == "mcp":
            from .sources.governed_mcp import profile_for
            try:
                doc = gi.unwrap(profile_for(src["config"].get("profile", "standard"),
                                            src["config"].get("profile_options") or None
                                            ).dashboard(doc))
            except ValueError as error:
                raise TaskError(str(error)) from None
        return doc, "upload"
    if not (source_id and url):
        raise TaskError("give the dashboard JSON, or a Grafana source and the dashboard's URL "
                        "or uid")
    src = sc.get(connection, org_id, source_id)
    if src is None or src["kind"] not in ("grafana", "mcp"):
        raise TaskError("that is not a configured Grafana source", 404)
    built = sc.build(connection, app_settings, org_id, source_id)
    dash = gi.unwrap(built.fetch_dashboard(str(url)))
    if rules_out is not None:
        got, note = _alert_rules(built, dash.get("uid") if isinstance(dash, Mapping) else None)
        if got:
            rules_out.append(got)
        if note:
            rules_out.append({"note": note})
    return dash, src["kind"]


def import_signal_set(connection: Any, app_settings: Any, org_id: str, *, actor: str,
                      name: Optional[str] = None, dashboard: Optional[Mapping] = None,
                      source_id: Optional[str] = None, url: Optional[str] = None,
                      alert_rules: Any = None) -> dict[str, Any]:
    """A Grafana dashboard (uploaded JSON, or fetched through a configured Grafana source) ->
    a stored signal set. Nothing is queried; the import is rules only (grafana_import).

    Thresholds: each signal takes its panel's Sev2/Sev3 lines; Grafana alert rules (given as
    ``alert_rules``, or read through the source's rules API where it is reachable) set a
    signal's line and persistence from the alert's threshold and ``for:``."""
    from . import grafana_import as gi

    rules: list = []
    dash, origin = _dashboard(connection, app_settings, org_id, dashboard=dashboard,
                              source_id=source_id, url=url, rules_out=rules)
    if alert_rules is not None:
        rules.insert(0, alert_rules)
    try:
        res = gi.import_dashboard(dash, alert_rules=_flat_rules(rules))
    except ValueError as error:
        raise TaskError(f"the dashboard could not be read: {error}") from None
    if not res.signals:
        raise TaskError("the dashboard has no panel with a query to watch")
    sid = f"vss_{uuid.uuid4().hex[:16]}"
    label = (name or res.title or "Imported dashboard").strip()[:200]
    connection.execute(text(
        "INSERT INTO vigil_signal_sets (org_id, id, name, source_id, dashboard_uid, "
        "imported_from, signals, variables, region_variable, region_label, created_by, "
        "annotations) VALUES "
        "(:o, :i, :n, :s, :u, :f, CAST(:sig AS jsonb), CAST(:var AS jsonb), :rv, :rl, :a, "
        "CAST(:ann AS jsonb))"),
        {"o": org_id, "i": sid, "n": label, "s": source_id, "u": res.uid, "f": origin,
         "ann": json.dumps(res.annotations),
         "sig": json.dumps([s.as_dict() for s in res.signals]),
         "var": json.dumps([_var(v) for v in res.variables]), "rv": res.region_variable,
         "rl": res.region_label, "a": str(actor)[:200]})
    got = get_signal_set(connection, org_id, sid)
    got["needs_review"] = [s.id for s in res.needs_review]
    got["skipped"] = list(res.skipped)
    got["alert_rules"] = dict(res.alert_rules,
                              notes=[c["note"] for c in rules if isinstance(c, Mapping)
                                     and set(c) == {"note"}])
    return got


def _flat_rules(chunks: list) -> Optional[list]:
    from . import grafana_import as gi

    out: list = []
    for c in chunks:
        out += gi.alert_rules_from_payload(c)
    return out or None


def _var(v: Any) -> dict[str, Any]:
    from dataclasses import asdict, is_dataclass

    return asdict(v) if is_dataclass(v) else dict(v)


def get_signal_set(connection: Any, org_id: str, set_id: str) -> Optional[dict[str, Any]]:
    r = connection.execute(text(
        "SELECT * FROM vigil_signal_sets WHERE org_id = :o AND id = :i"),
        {"o": org_id, "i": set_id}).mappings().first()
    return _signal_set_row(r) if r else None


def list_signal_sets(connection: Any, org_id: str) -> list[dict[str, Any]]:
    rows = connection.execute(text(
        "SELECT * FROM vigil_signal_sets WHERE org_id = :o ORDER BY name, id"),
        {"o": org_id}).mappings().all()
    return [_signal_set_row(r, full=False) for r in rows]


def reimport_signal_set(connection: Any, app_settings: Any, org_id: str, set_id: str, *,
                        actor: str, dashboard: Optional[Mapping] = None,
                        url: Optional[str] = None, apply: bool = False) -> dict[str, Any]:
    """Compare a new version of the dashboard with the saved signals (added, changed,
    removed); with ``apply`` the new signals replace the old as the next version."""
    from . import grafana_import as gi

    cur = get_signal_set(connection, org_id, set_id)
    if cur is None:
        raise TaskError("no such signal set", 404)
    rules: list = []
    dash, _origin = _dashboard(connection, app_settings, org_id, dashboard=dashboard,
                               source_id=cur["source_id"],
                               url=url or cur["dashboard_uid"], rules_out=rules)
    kw = {"alert_rules": _flat_rules(rules)}
    d = gi.diff(cur["signals"], dash, **kw)
    out = {"added": [s.as_dict() for s in d.added], "removed": [s.as_dict() for s in d.removed],
           "changed": [{"id": c["id"], "new_id": c["new_id"], "fields": c["fields"],
                        "new": c["new"].as_dict()} for c in d.changed],
           "unchanged": list(d.unchanged), "empty": d.empty, "applied": False,
           "version": cur["version"]}
    if apply and not d.empty:
        res = gi.import_dashboard(dash, **kw)
        connection.execute(text(
            "UPDATE vigil_signal_sets SET signals = CAST(:s AS jsonb), variables = "
            "CAST(:v AS jsonb), region_variable = :rv, region_label = :rl, version = version + 1, "
            "annotations = CAST(:ann AS jsonb), updated_at = now() "
            "WHERE org_id = :o AND id = :i"),
            {"s": json.dumps([s.as_dict() for s in res.signals]),
             "ann": json.dumps(res.annotations),
             "v": json.dumps([_var(v) for v in res.variables]), "rv": res.region_variable,
             "rl": res.region_label, "o": org_id, "i": set_id})
        out["applied"] = True
        out["version"] = cur["version"] + 1
    return out


SIGNAL_EDITABLE = ("kind", "direction", "plane", "threshold")
THRESHOLD_FIELDS = ("sev2", "sev3", "direction", "persistence")


def check_threshold(th: Any) -> Optional[dict[str, Any]]:
    """A person's threshold edit -> the stored form, or a TaskError naming what is wrong.
    ``{sev2, sev3, direction: up|down, persistence: seconds}``; null clears the threshold."""
    if th is None:
        return None
    if not isinstance(th, Mapping) or not th or set(th) - set(THRESHOLD_FIELDS):
        raise TaskError("threshold is {" + ", ".join(THRESHOLD_FIELDS) + "}, or null")
    out: dict[str, Any] = {"source": "manual", "why": "set by a person"}
    for k in ("sev2", "sev3"):
        v = th.get(k)
        if v is not None and (isinstance(v, bool) or not isinstance(v, (int, float))
                              or v != v or v in (float("inf"), float("-inf"))):
            raise TaskError(f"threshold.{k} is a number in the signal's unit, or null")
        out[k] = None if v is None else float(v)
    if out["sev2"] is None and out["sev3"] is None:
        raise TaskError("a threshold needs a sev2 or a sev3 line (or send null to clear it)")
    d = th.get("direction", "up")
    if d not in ("up", "down"):
        raise TaskError("threshold.direction is up (higher is bad) or down (lower is bad)")
    out["direction"] = d
    s2, s3 = out["sev2"], out["sev3"]
    if s2 is not None and s3 is not None and ((d == "up" and s2 < s3) or (d == "down" and s2 > s3)):
        raise TaskError("the sev2 line must be past the sev3 line in the bad direction")
    per = th.get("persistence")
    if per is not None and (isinstance(per, bool) or not isinstance(per, int)
                            or not 0 <= per <= 86400):
        raise TaskError("threshold.persistence is whole seconds (0-86400), or null for the "
                        "noise profile's rule")
    out["persistence_s"] = per
    return out


def patch_signal(connection: Any, org_id: str, set_id: str, signal_id: str,
                 changes: Mapping[str, Any], *, actor: str) -> dict[str, Any]:
    """Correct an imported signal's kind, direction or plane (the import's rules guessed it),
    or set its Sev2/Sev3 threshold; the signal set takes a new version and the signal is marked
    as edited by a person."""
    from .series import DIRECTIONS, KINDS, PLANES

    unknown = sorted(set(changes) - set(SIGNAL_EDITABLE))
    if unknown or not changes:
        raise TaskError(f"a signal's {', '.join(SIGNAL_EDITABLE)} can be edited"
                        + (f"; not {', '.join(unknown)}" if unknown else ""))
    if "kind" in changes and changes["kind"] not in KINDS:
        raise TaskError(f"kind is one of {', '.join(KINDS)}")
    if "direction" in changes and changes["direction"] not in DIRECTIONS:
        raise TaskError(f"direction is one of {', '.join(DIRECTIONS)}")
    if "plane" in changes and changes["plane"] is not None and changes["plane"] not in PLANES:
        raise TaskError(f"plane is one of {', '.join(PLANES)}, or null")
    if "threshold" in changes:
        changes = {**changes, "threshold": check_threshold(changes["threshold"])}
    connection.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"),
                       {"k": f"vigil.signal_set:{set_id}"})
    cur = get_signal_set(connection, org_id, set_id)
    if cur is None:
        raise TaskError("no such signal set", 404)
    signals = cur["signals"]
    hit = next((x for x in signals if x.get("id") == signal_id), None)
    if hit is None:
        raise TaskError("no such signal in this set", 404)
    hit.update({k: changes[k] for k in SIGNAL_EDITABLE if k in changes})
    hit["needs_review"] = False
    hit["edited_by"] = str(actor)[:200]
    hit["reasons"] = list(hit.get("reasons") or []) + [
        "edited by a person: " + ", ".join(
            f"{k}={_brief(changes[k])}" for k in sorted(changes))]
    connection.execute(text(
        "UPDATE vigil_signal_sets SET signals = CAST(:s AS jsonb), version = version + 1, "
        "updated_at = now() WHERE org_id = :o AND id = :i"),
        {"s": json.dumps(signals), "o": org_id, "i": set_id})
    return get_signal_set(connection, org_id, set_id)


def _brief(v: Any) -> str:
    if isinstance(v, Mapping):
        return "{" + ", ".join(f"{k}={v[k]}" for k in ("sev2", "sev3", "direction",
                                                        "persistence_s") if k in v) + "}"
    return str(v)


# ── definitions ───────────────────────────────────────────────────────────────────────────────

def _resolve_skill(connection: Any, org_id: str, ref: Mapping[str, Any]) -> dict[str, Any]:
    """A health-skill reference -> its model dict, in the org's Operations project."""
    from . import operations
    from . import skills as hs

    ops = operations.find(connection, org_id)
    if ops is None:
        raise TaskError("the org has no Operations project yet, so it has no health skills", 404)
    try:
        return hs.resolve(connection, ops["project_id"], ref)
    except hs.SkillError as error:
        raise TaskError(f"health skill {ref.get('skill_key')!r}: {error}", error.status) from None


def resolve_skills(connection: Any, org_id: str, refs: Any) -> list[dict[str, Any]]:
    """A task's health skills as the pipeline reads them: references resolved to the version
    they name (else the current one), literal models (tests, older tasks) as they are."""
    return [_resolve_skill(connection, org_id, r) if isinstance(r, Mapping) and r.get("skill_key")
            else dict(r) for r in refs or [] if isinstance(r, Mapping)]


def validate_definition(connection: Any, org_id: str, definition: Mapping[str, Any],
                        *, keep_source: Optional[str] = None, see: bool = True
                        ) -> dict[str, Any]:
    """A task definition, checked field by field and normalised (defaults filled)."""
    from . import regions as rg
    from . import settings_store as ss
    from . import sources_config as sc

    if not isinstance(definition, Mapping):
        raise TaskError("a task definition is an object")
    unknown = sorted(set(definition) - set(DEFINITION_FIELDS))
    if unknown:
        raise TaskError(f"unknown field(s): {', '.join(unknown)}")
    d = json.loads(json.dumps(dict(definition)))
    name = str(d.get("name") or "").strip()
    if not 1 <= len(name) <= 120:
        raise TaskError("a task needs a name (at most 120 characters)")
    d["name"] = name
    d["description"] = str(d.get("description") or "")[:2000]
    ids = set_ids_of(d)
    if not ids:
        raise TaskError("signal_set_ids names the imported signal sets (dashboards) to review")
    if len(ids) > MAX_SIGNAL_SETS:
        raise TaskError(f"a task reviews at most {MAX_SIGNAL_SETS} signal sets")
    sets = [get_signal_set(connection, org_id, i) for i in ids]
    if any(s is None for s in sets):
        raise TaskError("signal_set_ids names imported signal sets of this organization")
    # The list is the truth; signal_set_id stays the first (the primary dashboard: its links,
    # its source by default) for readers of the single field.
    d["signal_set_ids"], d["signal_set_id"] = ids, ids[0]
    sset = sets[0]
    d["source_id"] = str(d.get("source_id") or sset.get("source_id") or "")
    source = sc.get(connection, org_id, d["source_id"]) if d["source_id"] else None
    if source is None:
        raise TaskError("source_id names a configured metric source of this organization")
    if source.get("archived") and d["source_id"] != keep_source:
        # An archived source is never picked anew; a task that already reads it keeps it.
        raise TaskError(f"the metric source {source['name']!r} is archived: restore it in "
                        "Signals › Metric sources, or pick another source", 409)
    sel = d.get("region_selector")
    if not isinstance(sel, Mapping) or not sel:
        raise TaskError("region_selector says which regions: groups, tiers, include, or all")
    if not see:
        # A caller who may not see restricted groups cannot name one, or a region only a
        # restricted group holds: the same 404 as a group that does not exist (#565 review).
        shown = {g["name"] for g in rg.list_groups(connection, org_id, may_see_restricted=False)}
        named = {str(x) for x in (sel.get("groups") or []) if isinstance(sel.get("groups"), list)}
        visible = {r["key"] for r in rg.list_regions(connection, org_id, may_see_restricted=False)}
        everywhere = {r["key"] for r in rg.list_regions(connection, org_id,
                                                        may_see_restricted=True)}
        included = {str(x) for x in (sel.get("include") or [])
                    if isinstance(sel.get("include"), list)}
        # Any group this caller cannot see, hidden or missing, is the same 404: never a hint.
        if named - shown or (included & everywhere) - visible:
            raise TaskError("no such group", 404)
    try:
        resolved = rg.resolve_selector(connection, org_id, sel, may_see_restricted=True)
    except rg.RegionError as error:
        raise TaskError(f"region_selector: {error}") from None
    if not resolved["count"]:
        raise TaskError("region_selector picks no region (add regions to the catalogue first)")
    demo = any(s.get("dashboard_uid") == DEMO_DASHBOARD_UID for s in sets)
    hm = d.get("health_model") or {"standard": True, "skills": []}
    if demo and not (hm.get("skills") if isinstance(hm, Mapping) else None):
        # A task over the seeded demo fleet is graded against the demo's own objectives, never
        # the standard 99.9% the demo services are not run to (vigil/demo/health_model.py).
        from .demo.health_model import demo_health_model, demo_task_settings

        hm = {"standard": True, "skills": [demo_health_model()]}
        if "health" not in (d.get("settings") or {}):
            d["settings"] = {**(d.get("settings") or {}), **demo_task_settings()}
    if not isinstance(hm, Mapping):
        raise TaskError("health_model is {standard: true, skills: [...]}")
    skills = []
    from .health_schema import validate_skill

    for sk in list(hm.get("skills") or []):
        if isinstance(sk, str):
            sk = {"skill_key": sk}
        if isinstance(sk, Mapping) and sk.get("skill_key"):
            # A REFERENCE to a health skill of the Operations project (S5): by key, optionally
            # pinned to a version; resolved (and checked) now, and again at every run's scope.
            ref = {"skill_key": str(sk["skill_key"])}
            if sk.get("version") not in (None, ""):
                ref["version"] = int(sk["version"])
            _resolve_skill(connection, org_id, ref)
            skills.append(ref)
            continue
        problems = validate_skill(sk) if isinstance(sk, Mapping) else ["must be an object"]
        if problems:
            raise TaskError(f"health skill {getattr(sk, 'get', lambda _k: None)('name')!r}: "
                            + "; ".join(problems))
        skills.append(sk)
    d["health_model"] = {"standard": bool(hm.get("standard", True)), "skills": skills}
    period = d.get("period") or {"days": 7}
    days = period.get("days") if isinstance(period, Mapping) else None
    if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= MAX_PERIOD_DAYS:
        raise TaskError(f"period.days is a whole number of days, 1-{MAX_PERIOD_DAYS}")
    d["period"] = {"days": days}
    if "step_s" in period:
        step = period["step_s"]
        if type(step) is not int or step not in (60, 120, 300, 600, 900):
            raise TaskError("period.step_s must be 60, 120, 300, 600 or 900 seconds")
        d["period"]["step_s"] = step
    outputs = d.get("outputs") or {"internal": True}
    if not isinstance(outputs, Mapping) or set(outputs) - {"internal", "confluence"}:
        raise TaskError("outputs has internal (always on) and confluence")
    conf = outputs.get("confluence")
    if conf is not None and (not isinstance(conf, Mapping) or not str(conf.get("space") or "")
                             or set(conf) - {"space", "title", "page_id", "parent_id"}):
        raise TaskError("outputs.confluence is {space, title?, page_id?, parent_id?}")
    d["outputs"] = {"internal": True, "confluence": dict(conf) if conf else None}
    org = ss.resolved(connection, org_id)
    days_kept = d.get("retention_days")
    if days_kept is None:
        days_kept = int(org.retention.default_days)
    if isinstance(days_kept, bool) or not isinstance(days_kept, int) or days_kept < 1:
        raise TaskError("retention_days is a whole number of days")
    if days_kept > int(org.retention.ceiling_days):
        raise TaskError(f"retention_days can be at most {org.retention.ceiling_days} (the "
                        "organization's ceiling)")
    d["retention_days"] = days_kept
    budget = d.get("budget_usd")
    if budget is not None and (isinstance(budget, bool) or not isinstance(budget, (int, float))
                               or not 0 <= budget <= 100_000):
        raise TaskError("budget_usd is a number of dollars, 0-100000")
    run_as = d.get("run_as") or "service"
    if run_as not in RUN_AS:
        raise TaskError(f"run_as is one of {', '.join(RUN_AS)}")
    d["run_as"] = "person" if source["kind"] == "mcp" else run_as
    try:
        d["settings"] = ss.check_task_overrides(org, d.get("settings") or {})
    except ss.SettingsError as error:
        raise TaskError(f"settings: {error}") from None
    approval = d.get("approval") or {"publish": "person" if conf else "auto"}
    if not isinstance(approval, Mapping) or approval.get("publish") not in PUBLISH_POLICIES:
        raise TaskError(f"approval.publish is one of {', '.join(PUBLISH_POLICIES)}")
    if conf and approval["publish"] != "person":
        raise TaskError("a report that goes to Confluence is approved by a person "
                        "(approval.publish = person)")
    d["approval"] = {"publish": approval["publish"]}
    d["schedule"] = _check_schedule(d.get("schedule"))
    return d


def _check_schedule(value: Any) -> Optional[dict[str, Any]]:
    if value is None:
        return None
    from ..services import workflow_schedules as ws

    if not isinstance(value, Mapping):
        raise TaskError("schedule is {cadence, minute, hour?, weekday?, timezone?} or a cron")
    cron = str(value.get("cron") or "").strip()
    try:
        if cron:
            ws.parse_cron(cron)
            return {"cron": cron, "timezone": str(value.get("timezone") or "UTC")}
        cadence, minute, hour, weekday, tz = ws.validate(
            cadence=str(value.get("cadence") or ""), minute=value.get("minute", 0),
            hour=value.get("hour", 0), weekday=value.get("weekday"),
            tz_name=str(value.get("timezone") or "UTC"))
    except ws.ScheduleError as error:
        raise TaskError(f"schedule: {error}") from None
    return {"cadence": cadence, "minute": minute, "hour": hour, "weekday": weekday,
            "timezone": tz}


# ── tasks ─────────────────────────────────────────────────────────────────────────────────────

def _task_row(r: Mapping[str, Any]) -> dict[str, Any]:
    return {"id": r["id"], "org_id": r["org_id"], "project_id": r["project_id"],
            "name": r["name"], "status": r["status"], "version": int(r["current_version"]),
            "schedule_id": r["schedule_id"], "created_by": r["created_by"],
            "created_at": _iso(r["created_at"]), "updated_at": _iso(r["updated_at"])}


#: The most signal sets (dashboards) one task reviews together.
MAX_SIGNAL_SETS = 10


def set_ids_of(definition: Mapping[str, Any]) -> list[str]:
    """A task's signal sets, in order, de-duplicated: ``signal_set_ids``, or the single
    ``signal_set_id`` of a task saved before a task could hold several."""
    raw = definition.get("signal_set_ids")
    if raw is None:
        raw = [definition.get("signal_set_id")] if definition.get("signal_set_id") else []
    if not isinstance(raw, list) or not all(isinstance(x, str) for x in raw):
        raise TaskError("signal_set_ids is a list of signal set ids")
    return list(dict.fromkeys(x.strip() for x in raw if x and x.strip()))


def _definition(connection: Any, task_id: str, version: int) -> Optional[dict[str, Any]]:
    got = connection.execute(text(
        "SELECT definition FROM vigil_task_versions WHERE task_id = :t AND version = :v"),
        {"t": task_id, "v": int(version)}).scalar()
    if got is None:
        return None
    d = dict(got)
    if "signal_set_ids" not in d and d.get("signal_set_id"):
        d["signal_set_ids"] = [d["signal_set_id"]]      # saved before the list (read-migrated)
    return d


def get_task(connection: Any, org_id: str, task_id: str) -> Optional[dict[str, Any]]:
    r = connection.execute(text(
        "SELECT * FROM vigil_tasks WHERE org_id = :o AND id = :i"),
        {"o": org_id, "i": task_id}).mappings().first()
    if r is None:
        return None
    out = _task_row(r)
    out["definition"] = _definition(connection, task_id, out["version"])
    out["schedule"] = _schedule_view(connection, r["project_id"], r["schedule_id"])
    sid = str((out["definition"] or {}).get("source_id") or "")
    src = connection.execute(text(
        "SELECT name, archived_at FROM vigil_sources WHERE org_id = :o AND id = :i"),
        {"o": org_id, "i": sid}).first() if sid else None
    # The source it reads, and whether that source is archived (the task says so).
    out["source"] = ({"id": sid, "name": src[0], "archived": src[1] is not None}
                     if src else None)
    return out


def _schedule_view(connection: Any, project_id: str, schedule_id: Optional[str]) -> Optional[dict]:
    if not schedule_id:
        return None
    r = connection.execute(text(
        "SELECT id, enabled, cadence, minute, hour, weekday, timezone, cron_expr, next_run_at, "
        "last_run_at, last_error, on_behalf_of, grant_id FROM workflow_schedules "
        "WHERE id = :i AND project_id = :p"),
        {"i": schedule_id, "p": project_id}).mappings().first()
    if r is None:
        return None
    from ..services import workflow_schedules as ws

    return {"id": r["id"], "enabled": bool(r["enabled"]),
            "describes": ws.describe(r["cadence"], r["minute"], r["hour"], r["weekday"],
                                     r["timezone"], r["cron_expr"]),
            "next_run_at": _iso(r["next_run_at"]), "last_run_at": _iso(r["last_run_at"]),
            "last_error": r["last_error"],
            "authority": schedule_authority(connection, r["grant_id"], r["on_behalf_of"])}


def schedule_authority(connection: Any, grant_id: Optional[str], on_behalf_of: Optional[str]
                       ) -> dict[str, Any]:
    """Whether a scheduled run can act (re-test after #549, 1b): the standing grant the schedule
    is linked to (its purpose and scope, who linked it, when it ends), or ``none``/``expired``
    with the words to renew it. Ids and counts only, never a token."""
    if not grant_id:
        return {"state": "none", "words": "No authority is linked: a scheduled run cannot start "
                "its agents (validator, root cause). Renew authority links your standing grant."}
    from ..identity import grants

    try:
        g = grants.load(str(grant_id), db=connection)
    except Exception:  # noqa: BLE001 — unreadable reads as lost, never as fine
        g = None
    if g is None:
        return {"state": "expired", "grant_id": grant_id, "linked_by": on_behalf_of,
                "words": "The linked grant is gone. Renew authority to link a current one."}
    now = datetime.now(timezone.utc)
    ended = str(getattr(g.status, "value", g.status)) != "active" or (
        g.expires_at is not None and g.expires_at <= now)
    scope = (f"{len(g.agent_ids)} agent{'s' if len(g.agent_ids) != 1 else ''}"
             + (f" · {len(g.permissions)} permission{'s' if len(g.permissions) != 1 else ''}"
                if g.permissions else "")
             + (f" · {len(g.project_ids)} project{'s' if len(g.project_ids) != 1 else ''}"
                if g.project_ids else " · every project"))
    return {"state": "expired" if ended else "linked", "grant_id": g.id,
            "purpose": (g.purpose or "")[:200], "scope": scope, "linked_by": on_behalf_of,
            "expires_at": _iso(g.expires_at), "status": str(getattr(g.status, "value", g.status)),
            "words": ("The linked grant has ended: scheduled runs pause until someone renews it."
                      if ended else "Scheduled runs act under this grant.")}


def renew_schedule_authority(connection: Any, org_id: str, task_id: str) -> dict[str, Any]:
    """Link the caller's narrowest standing grant that covers Vigil's agents to the task's
    schedule (``_link_schedule``, audited), replacing an ended or missing one. A link that is
    still good is left alone. Refused (409) when no grant of the caller covers the agents."""
    r = connection.execute(text(
        "SELECT project_id, schedule_id FROM vigil_tasks WHERE org_id = :o AND id = :i"),
        {"o": org_id, "i": task_id}).mappings().first()
    if r is None:
        raise TaskError("no such task", 404)
    if not r["schedule_id"]:
        raise TaskError("this task has no schedule (it runs on demand)", 409)
    now = connection.execute(text(
        "SELECT on_behalf_of, grant_id FROM workflow_schedules WHERE id = :i"),
        {"i": r["schedule_id"]}).mappings().first() or {}
    cur = schedule_authority(connection, now.get("grant_id"), now.get("on_behalf_of"))
    definition = get_task(connection, org_id, task_id)["definition"]
    server_id = _connector_id(connection, org_id, definition)
    if cur["state"] == "linked" and server_id:
        from ..services import connection_credentials as credentials
        holder = credentials.CredentialPrincipal(now["on_behalf_of"], "vigil_validator",
                                                 grant_id=now["grant_id"])
        if not credentials.may_lend(connection, holder, target=server_id):
            cur = {"state": "unlinked"}
    if cur["state"] == "linked":
        return cur
    connection.execute(text(
        "UPDATE workflow_schedules SET on_behalf_of = NULL, grant_id = NULL WHERE id = :i"),
        {"i": r["schedule_id"]})
    _link_schedule(connection, str(r["project_id"]), str(r["schedule_id"]), server_id)
    after = connection.execute(text(
        "SELECT on_behalf_of, grant_id FROM workflow_schedules WHERE id = :i"),
        {"i": r["schedule_id"]}).mappings().first() or {}
    got = schedule_authority(connection, after.get("grant_id"), after.get("on_behalf_of"))
    if got["state"] != "linked":
        raise TaskError("none of your standing grants covers Vigil's agents in the Operations "
                        "project: in My account › Agents for me (/account/agents), give a "
                        "standing grant to Vigil Validator and Vigil Root Cause for the Operations "
                        "project, then press Renew authority", 409)
    return got


def list_tasks(connection: Any, org_id: str, *, include_archived: bool = False,
               may_see_restricted: bool = True) -> list[dict]:
    rows = connection.execute(text(
        "SELECT * FROM vigil_tasks WHERE org_id = :o "
        + ("" if include_archived else "AND status <> 'archived' ")
        + "ORDER BY name, id"), {"o": org_id}).mappings().all()
    out = []
    for r in rows:
        t = _task_row(r)
        t["schedule"] = _schedule_view(connection, r["project_id"], r["schedule_id"])
        last = connection.execute(text(
            "SELECT run_id, " + STATUS + " AS status, counts, period_end, version "
            "FROM vigil_runs "
            "WHERE org_id = :o AND task_id = :t AND (:see OR NOT " + RESTRICTED + ") "
            "ORDER BY created_at DESC LIMIT 1"),
            {"o": org_id, "t": r["id"], "see": bool(may_see_restricted)}).mappings().first()
        t["last_run"] = None if last is None else {
            "run_id": last["run_id"], "status": last["status"], "version": int(last["version"]),
            "period_end": _iso(last["period_end"]), "counts": dict(last["counts"] or {})}
        out.append(t)
    return out


def versions(connection: Any, org_id: str, task_id: str) -> list[dict[str, Any]]:
    if get_task(connection, org_id, task_id) is None:
        raise TaskError("no such task", 404)
    rows = connection.execute(text(
        "SELECT version, definition, created_by, created_at FROM vigil_task_versions "
        "WHERE task_id = :t ORDER BY version DESC"), {"t": task_id}).mappings().all()
    return [{"version": int(r["version"]), "definition": dict(r["definition"]),
             "created_by": r["created_by"], "created_at": _iso(r["created_at"])} for r in rows]


def ensure_workflow(connection: Any, project_id: str, key: str = WORKFLOW_KEY) -> str:
    """A Vigil catalogue workflow in the Operations project, published; its active version id."""
    from ..services import workflow_catalogue as wc

    active = connection.execute(text(
        "SELECT active_version_id FROM workflow_definitions WHERE project_id = :p "
        "AND workflow_key = :k"), {"p": project_id, "k": key}).scalar()
    if not active:
        wc.seed(connection, project_id, actor="vigil", only=frozenset({key}))
        active = connection.execute(text(
            "SELECT active_version_id FROM workflow_definitions WHERE project_id = :p "
            "AND workflow_key = :k"), {"p": project_id, "k": key}).scalar()
    if not active:
        raise TaskError("the Vigil workflow could not be installed in the Operations project",
                        409)
    return str(active)


def _sync_schedule(connection: Any, task: Mapping[str, Any], definition: Mapping[str, Any],
                   actor: str, *, enabled: bool) -> Optional[str]:
    """One workflow_schedules row per task, matching the definition's schedule (or none)."""
    from ..services import workflow_schedules as ws

    project_id, sched = task["project_id"], definition.get("schedule")
    if task.get("schedule_id"):
        ws.delete(connection, project_id, task["schedule_id"], actor)
    if not sched:
        return None
    ensure_workflow(connection, project_id)
    made = ws.create(connection, project_id=project_id, workflow_key=WORKFLOW_KEY,
                     name=f"Vigil: {definition['name']}"[:120], actor=actor,
                     cadence=sched.get("cadence") or "cron", minute=sched.get("minute", 0),
                     hour=sched.get("hour", 0), weekday=sched.get("weekday"),
                     tz_name=sched.get("timezone") or "UTC", cron_expr=sched.get("cron"),
                     input_data={"task_id": task["id"], "fired_at": "{{fired_at}}"},
                     enabled=enabled, concurrency_policy="skip_if_active", catch_up="one")
    if not made.get("on_behalf_of"):
        _link_schedule(connection, project_id, str(made["id"]),
                       _connector_id(connection, task["org_id"], definition))
    return str(made["id"])


def _link_schedule(connection: Any, project_id: str, schedule_id: str, server_id: str = "") -> None:
    """A scheduled run acts under its schedule's STANDING GRANT (#549 re-test P-1): its agents
    (validator, root cause) are admitted on the worker under it (consent.schedule_acting,
    re-checked at every firing and every admission). The Vigil workflow names no agents on its
    steps, so the schedule service links none; this links the saving person's standing grant
    that covers Vigil's agents in this project, the longest-lived — as an agent trigger does.
    None found: the schedule stays unlinked (under enforcement a firing then pauses it with
    "Renew authority", never running as nobody)."""
    from ..identity import lineage

    ctx = lineage.current_context()
    if ctx is None or not ctx.is_human_session:
        return
    try:
        with connection.begin_nested():
            _link_standing(connection, project_id, schedule_id, ctx, server_id)
    except Exception:  # noqa: BLE001 — no link is the unlinked rule, never a failed save
        import logging

        logging.getLogger("boss.vigil.tasks").info("vigil schedule %s not linked",
                                                  schedule_id, exc_info=True)


def _standing_grant(connection: Any, project_id: str, ctx: Any, server_id: str = "") -> Any:
    from ..identity import consent, grants
    from . import agents as va
    keys = [va.ensure_role(connection, project_id, r, actor=str(ctx.principal.id))
            for r in ("validator", "root_cause")]
    found = consent._agents(connection, project_id, keys)  # noqa: SLF001
    if not found:
        return
    ids = [a.agent_id for a in found]
    standing = [g for g in grants.for_person(ctx.principal.id, db=connection)
                if not g.task_run_id and not grants.is_boss_kept_authority(g)
                and grants.covers(g, agent_ids=ids, permissions=frozenset(),
                                  project_id=project_id, repos=(), run_id=None,
                                  db=connection)]
    if server_id:
        from ..services import connection_credentials as credentials
        standing = [g for g in standing if credentials.may_lend(
            connection, credentials.CredentialPrincipal(ctx.principal.id, keys[0], ids[0], g.id),
            target=server_id)]
    if not standing:
        return
    # THE NARROWEST grant that covers Vigil's agents: fewest agents, permissions, projects and
    # resources, then the soonest to expire — never a broader authority than the schedule needs.
    def breadth(x: Any) -> tuple:
        far = datetime.max.replace(tzinfo=timezone.utc)
        return (len(x.agent_ids), len(x.permissions), len(x.project_ids) or 10_000,
                len(json.dumps(dict(x.resources or {}), default=str)), x.expires_at or far,
                x.id)

    return min(standing, key=breadth)


def _connector_id(connection, org_id, definition):
    from . import sources_config
    source = sources_config.get(connection, org_id, definition["source_id"])
    return source["config"]["server_id"] if source and source["kind"] == "mcp" else ""


def _link_standing(connection: Any, project_id: str, schedule_id: str, ctx: Any,
                   server_id: str = "") -> None:
    g = _standing_grant(connection, project_id, ctx, server_id)
    if g is None:
        return
    linked = connection.execute(text(
        "UPDATE workflow_schedules SET on_behalf_of = :o, grant_id = :g WHERE id = :i "
        "AND on_behalf_of IS NULL"), {"o": ctx.principal.id, "g": g.id, "i": schedule_id}).rowcount
    if linked:
        from ..identity import audit

        audit.record(audit.SecurityEvent.from_context(
            ctx, "vigil.schedule.grant_linked", audit.Outcome.SUCCESS,
            target_type="workflow_schedule", target_id=schedule_id,
            scope=f"project:{project_id}",
            details={"schedule_id": schedule_id, "grant_id": g.id, "project_id": project_id,
                     "linked_by": str(ctx.principal.id)}), db=connection)


def create_task(connection: Any, app_settings: Any, org_id: str, definition: Mapping[str, Any],
                *, actor: str, see: bool = True) -> dict[str, Any]:
    from . import operations

    d = validate_definition(connection, org_id, definition, see=see)
    project = operations.ensure(connection, app_settings, org_id, actor=actor)
    tid = f"vt_{uuid.uuid4().hex[:16]}"
    connection.execute(text(
        "INSERT INTO vigil_tasks (org_id, id, project_id, name, created_by) "
        "VALUES (:o, :i, :p, :n, :a)"),
        {"o": org_id, "i": tid, "p": project["project_id"], "n": d["name"],
         "a": str(actor)[:200]})
    connection.execute(text(
        "INSERT INTO vigil_task_versions (task_id, version, definition, created_by) "
        "VALUES (:t, 1, CAST(:d AS jsonb), :a)"),
        {"t": tid, "d": json.dumps(d), "a": str(actor)[:200]})
    ensure_workflow(connection, project["project_id"])
    task = get_task(connection, org_id, tid)
    # NO SETUP (v1.5.3): the agents, their server grants and this person's delegation, made now,
    # so the schedule links to it and the first run needs nothing else (vigil/access.py).
    from . import access

    access.ensure(connection, project["project_id"], actor=str(actor))
    sid = _sync_schedule(connection, task, d, actor, enabled=True)
    connection.execute(text("UPDATE vigil_tasks SET schedule_id = :s WHERE id = :i"),
                       {"s": sid, "i": tid})
    _event(connection, task["project_id"], "vigil.task.created", actor, tid, {"version": 1})
    return get_task(connection, org_id, tid)


def update_task(connection: Any, org_id: str, task_id: str, definition: Mapping[str, Any], *,
                actor: str, expected_version: Optional[int] = None,
                see: bool = True) -> dict[str, Any]:
    """A new version of the definition (the old one stays, restorable)."""
    connection.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"),
                       {"k": f"vigil.task:{task_id}"})
    task = get_task(connection, org_id, task_id)
    if task is None:
        raise TaskError("no such task", 404)
    if task["status"] == "archived":
        raise TaskError("the task is archived", 409)
    if expected_version is not None and int(expected_version) != task["version"]:
        raise TaskError(f"the task was changed (now version {task['version']}); reload it", 409)
    d = validate_definition(connection, org_id, definition,
                            keep_source=str((task.get("definition") or {}).get("source_id") or "")
                            or None, see=see)
    version = task["version"] + 1
    connection.execute(text(
        "INSERT INTO vigil_task_versions (task_id, version, definition, created_by) "
        "VALUES (:t, :v, CAST(:d AS jsonb), :a)"),
        {"t": task_id, "v": version, "d": json.dumps(d), "a": str(actor)[:200]})
    from . import access

    access.ensure(connection, task["project_id"], actor=str(actor))
    sid = _sync_schedule(connection, task, d, actor, enabled=task["status"] == "active")
    connection.execute(text(
        "UPDATE vigil_tasks SET current_version = :v, name = :n, schedule_id = :s, "
        "updated_at = now() WHERE id = :i"), {"v": version, "n": d["name"], "s": sid,
                                             "i": task_id})
    _event(connection, task["project_id"], "vigil.task.updated", actor, task_id,
           {"version": version})
    return get_task(connection, org_id, task_id)


def restore_version(connection: Any, org_id: str, task_id: str, version: int, *,
                    actor: str) -> dict[str, Any]:
    old = _definition(connection, task_id, int(version))
    if old is None or get_task(connection, org_id, task_id) is None:
        raise TaskError("no such task version", 404)
    return update_task(connection, org_id, task_id, old, actor=actor)


def set_paused(connection: Any, org_id: str, task_id: str, paused: bool, *,
               actor: str) -> dict[str, Any]:
    from ..services import workflow_schedules as ws

    task = get_task(connection, org_id, task_id)
    if task is None:
        raise TaskError("no such task", 404)
    if task["status"] == "archived":
        raise TaskError("the task is archived", 409)
    if task["schedule_id"]:
        ws.set_enabled(connection, task["project_id"], task["schedule_id"], not paused, actor)
    connection.execute(text("UPDATE vigil_tasks SET status = :s, updated_at = now() "
                            "WHERE id = :i"), {"s": "paused" if paused else "active",
                                               "i": task_id})
    _event(connection, task["project_id"], "vigil.task.paused" if paused else "vigil.task.resumed",
           actor, task_id, {})
    return get_task(connection, org_id, task_id)


def set_archived(connection: Any, org_id: str, task_id: str, archived: bool, *,
                 actor: str) -> dict[str, Any]:
    """Archive a task (its schedule off, it leaves the task list and Getting started; its runs and
    reports stay) or restore it, as paused: a person resumes it on purpose."""
    from ..services import workflow_schedules as ws

    task = get_task(connection, org_id, task_id)
    if task is None:
        raise TaskError("no such task", 404)
    if archived == (task["status"] == "archived"):
        return task
    if task["schedule_id"]:
        ws.set_enabled(connection, task["project_id"], task["schedule_id"], False, actor)
    connection.execute(text("UPDATE vigil_tasks SET status = :s, updated_at = now() "
                            "WHERE id = :i"), {"s": "archived" if archived else "paused",
                                               "i": task_id})
    _event(connection, task["project_id"],
           "vigil.task.archived" if archived else "vigil.task.restored", actor, task_id, {})
    return get_task(connection, org_id, task_id)


def _event(connection: Any, project_id: str, kind: str, actor: str, task_id: str,
           data: Mapping[str, Any]) -> None:
    from ..services.core import emit_event

    emit_event(connection, project_id, kind, actor, "vigil_task", task_id, dict(data))


# ── starting runs ─────────────────────────────────────────────────────────────────────────────

def start(connection: Any, app_settings: Any, org_id: str, task_id: str, *, actor: str,
          trigger: str = "run_now", period: Optional[Mapping[str, Any]] = None,
          sample: Optional[int] = None,
          regions: Optional[Sequence[str]] = None) -> dict[str, Any]:
    """Start a run: run now, rerun a period (idempotent), or a dry run on a sample. A dry run
    can name its preview regions; otherwise it picks them (``pipeline.preview_regions``)."""
    from ..services import workflows

    if trigger not in ("run_now", "rerun", "dry_run"):
        raise TaskError("trigger is run_now, rerun or dry_run")
    task = get_task(connection, org_id, task_id)
    if task is None:
        raise TaskError("no such task", 404)
    if task["status"] == "archived":
        raise TaskError("the task is archived", 409)
    d = task["definition"] or {}
    ps = _ts((period or {}).get("start"))
    pe = _ts((period or {}).get("end"))
    if trigger == "rerun":
        if pe is None:
            raise TaskError("a rerun names the period (period.end, and period.start)")
    period_out: Optional[dict[str, Any]] = None
    if pe is not None:
        ps = ps if ps is not None else pe - int(d.get("period", {}).get("days", 7)) * 86400
        if pe <= ps:
            raise TaskError("the period ends before it starts")
        if pe - ps > MAX_PERIOD_DAYS * 86400:
            raise TaskError(f"a period is at most {MAX_PERIOD_DAYS} days")
        # SNAPPED, AND SAID SO: a run reads on the task's step grid, so the period asked for is
        # moved onto it here (not silently in the scope step), and the answer and the run say
        # what was asked and what runs.
        period_out = snap_period(ps, pe, int((d.get("period") or {}).get("step_s",
                                                                          pl_step_s())))
        ps, pe = period_out["start"], period_out["end"]
        if pe <= ps:
            raise TaskError("the period is shorter than one step of the task")
    key = None
    if trigger == "rerun":
        key = f"{task_id}:{ps}-{pe}:v{task['version']}"
        connection.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": key})
        found = connection.execute(text(
            "SELECT tr.workflow_run_id, tr.vigil_run_id, tr.rerun_key, wr.status, vr.counts "
            "FROM vigil_task_runs tr JOIN workflow_runs wr ON wr.id = tr.workflow_run_id "
            "LEFT JOIN vigil_runs vr ON vr.run_id = tr.vigil_run_id "
            "WHERE tr.org_id = :o AND tr.task_id = :t AND tr.task_version = :v "
            "AND tr.trigger = 'rerun' AND tr.period_start = :ps AND tr.period_end = :pe "
            "ORDER BY tr.created_at DESC LIMIT 1"),
            {"o": org_id, "t": task_id, "v": task["version"], "ps": _dt(ps), "pe": _dt(pe)}
        ).mappings().first()
        if found is not None:
            from .runs import ENDED_WORKFLOW

            counts = found["counts"] or {}
            empty_report = (found["status"] == "completed" and counts.get("regions_collected") == 0
                            and counts.get("regions_not_collected", 0) > 0)
            if found["status"] not in ENDED_WORKFLOW and not empty_report:
                return {"workflow_run_id": found["workflow_run_id"], "vigil_run_id": found["vigil_run_id"],
                        "duplicate": True, "task_version": task["version"], "rerun_key": found["rerun_key"], **({"period": period_out} if period_out else {})}
            key = f"{key}:after:{found['workflow_run_id']}"
    active = ensure_workflow(connection, task["project_id"])
    run_input: dict[str, Any] = {"task_id": task_id}
    if pe is not None:
        run_input.update({"period_start": int(ps), "period_end": int(pe)})
        if period_out and period_out.get("snapped"):
            run_input["period_requested"] = dict(period_out["requested"])
    if trigger == "dry_run":
        run_input.update({"dry_run": True, "sample": int(sample or 3)})
        picked = [str(r) for r in regions or [] if str(r).strip()][:MAX_PREVIEW_REGIONS]
        if picked:
            run_input["preview_regions"] = picked
    run = workflows.start_run(connection, project_id=task["project_id"], actor=actor,
                              input_data=run_input,
                              dedupe_key=key or f"vigil:{trigger}:{task_id}:{uuid.uuid4().hex}",
                              workflow_version_id=active)
    # WHO THIS RUN ACTS FOR (#549 re-test P-1): the person who pressed it, as the request
    # carries them (never an id a caller sends). The run's agents are admitted on the worker,
    # where nobody is acting, under this (vigil/jobs.acting_for_run).
    from ..identity import lineage

    who = lineage.current()
    obo = None if who is None or who.system or who.org_id not in ("", org_id) else who
    grant_id = obo.grant_id if obo else None
    ctx = lineage.current_context()
    if obo and not grant_id and ctx and ctx.is_human_session and ctx.principal.id == obo.principal_id:
        server_id = _connector_id(connection, org_id, d)
        if server_id:
            # NO SETUP (v1.5.3): whatever is missing is made now — the agents, their Passports
            # and server grants, this person's delegation (vigil/access.py). What cannot be made
            # (a restriction the person chose, an account not connected) is said, with the link.
            from . import access

            access.ensure(connection, task["project_id"], actor=str(actor), ctx=ctx)
            standing = _standing_grant(connection, task["project_id"], ctx, server_id)
            if standing is None or not access._has_credential(  # noqa: SLF001
                    connection, task["project_id"], server_id, ctx.principal.id):
                raise TaskError(access.missing_words(connection, task["project_id"],
                                                     ctx.principal.id, server_id), 409)
            grant_id = standing.id
            # The task's schedule acts under its owner's delegation: linked now if it has none.
            if task.get("schedule_id") and str(task.get("created_by") or "") == ctx.principal.id:
                _link_schedule(connection, task["project_id"], str(task["schedule_id"]),
                               server_id)
    connection.execute(text(
        "INSERT INTO vigil_task_runs (workflow_run_id, org_id, task_id, task_version, trigger, "
        "period_start, period_end, rerun_key, dry_run, actor, on_behalf_of, grant_id) VALUES "
        "(:w, :o, :t, :v, :tr, :ps, :pe, :k, :d, :a, :obo, :g) "
        "ON CONFLICT (workflow_run_id) DO NOTHING"),
        {"w": run["id"], "o": org_id, "t": task_id, "v": task["version"], "tr": trigger,
         "ps": _dt(ps) if ps is not None else None, "pe": _dt(pe) if pe is not None else None,
         "k": key, "d": trigger == "dry_run", "a": str(actor)[:200],
         "obo": obo.principal_id if obo else None, "g": grant_id})
    _event(connection, task["project_id"], "vigil.task.run_started", actor, task_id,
           {"trigger": trigger, "workflow_run_id": run["id"], "task_version": task["version"]})
    return {"workflow_run_id": run["id"], "vigil_run_id": None, "duplicate": False,
            "task_version": task["version"], "rerun_key": key, "trigger": trigger,
            **({"period": period_out} if period_out else {})}


def pl_step_s() -> int:
    from . import pipeline as pl

    return int(pl.STEP_S)


def snap_period(start: int, end: int, step_s: int) -> dict[str, Any]:
    """The period a run reads: ``start`` and ``end`` floored to the task's step grid. Says what
    was asked, what runs, and whether it moved (with the words for it)."""
    step = max(1, int(step_s))
    s0, e0 = int(start) - int(start) % step, int(end) - int(end) % step
    moved = (s0, e0) != (int(start), int(end))
    iso = lambda t: datetime.fromtimestamp(int(t), tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")  # noqa: E731
    out: dict[str, Any] = {"start": s0, "end": e0, "step_s": step, "snapped": moved,
                           "requested": {"start": int(start), "end": int(end)}}
    if moved:
        out["note"] = (f"The period was moved onto the task's {step // 60}-minute grid: asked "
                       f"{iso(start)} to {iso(end)}, runs {iso(s0)} to {iso(e0)}.")
    return out


# ── the scope step (vigil.scope) ──────────────────────────────────────────────────────────────

def open_scope(connection: Any, app_settings: Any, *, project_id: str, task_id: str,
               workflow_run_id: str, inputs: Mapping[str, Any],
               run_input: Mapping[str, Any]) -> dict[str, Any]:
    """Resolve everything the run covers, open its folder and write scope.json."""
    from . import pipeline as pl
    from . import regions as rg
    from . import runs, settings_store
    from .store import store_from_settings

    r = connection.execute(text(
        "SELECT * FROM vigil_tasks WHERE id = :i"), {"i": task_id}).mappings().first()
    if r is None:
        raise TaskError(f"no Vigil task {task_id}", 404)
    if r["project_id"] != project_id:
        raise TaskError("the task belongs to another project's Operations workflow", 403)
    org_id = r["org_id"]
    link = connection.execute(text(
        "SELECT * FROM vigil_task_runs WHERE workflow_run_id = :w"),
        {"w": workflow_run_id}).mappings().first()
    version = int(link["task_version"]) if link else int(r["current_version"])
    d = _definition(connection, task_id, version) or {}
    dry = bool((link and link["dry_run"]) or _truthy(inputs.get("dry_run"))
               or _truthy(run_input.get("dry_run")))
    sample = int(inputs.get("sample") or run_input.get("sample") or pl.DRY_RUN_SAMPLE)
    days = int((d.get("period") or {}).get("days") or 7)
    pe = _ts(inputs.get("period_end") or run_input.get("period_end"))
    ps = _ts(inputs.get("period_start") or run_input.get("period_start"))
    step_s = int((d.get("period") or {}).get("step_s", pl.STEP_S))
    if pe is None:
        fired = _ts(inputs.get("fired_at") or run_input.get("fired_at")) or int(_now().timestamp())
        ps, pe = pl.period_ending(fired, days * 86400, step_s)
    elif ps is None:
        ps = pe - days * 86400
    requested = inputs.get("period_requested") or run_input.get("period_requested")
    snapped = snap_period(int(ps), int(pe), step_s)
    if snapped["snapped"] and not requested:
        requested = snapped["requested"]
    ps, pe = snapped["start"], snapped["end"]
    task_tz = str((d.get("schedule") or {}).get("timezone") or "")
    overrides = dict(d.get("settings") or {})
    if task_tz and "timezone" not in overrides:
        # The task's timezone is the default for regions with none of their own.
        overrides["timezone"] = task_tz
    settings = settings_store.resolved(connection, org_id, overrides)
    resolved = rg.resolve_selector(connection, org_id, d.get("region_selector") or {},
                                   may_see_restricted=True)
    regions = pl.scope_regions(resolved, dry_run=dry, sample=sample)
    asked = [str(r) for r in (inputs.get("preview_regions") or run_input.get("preview_regions")
                              or [])]
    sets = [s for s in (get_signal_set(connection, org_id, i) for i in set_ids_of(d)) if s]
    sset = sets[0] if sets else {}
    signals, signal_sets = union_signals(sets)
    variables = {v.get("name"): "$__all" for s in sets for v in s.get("variables") or []
                 if v.get("name")}
    skills = resolve_skills(connection, org_id, (d.get("health_model") or {}).get("skills"))
    from . import report_links, sources_config
    metric_source = sources_config.get(connection, org_id, d["source_id"]) if d.get("source_id") else None
    weeks = int(settings.detectors["other"]["baseline_how"].params.get("weeks", 4))
    scope: dict[str, Any] = {
        "schema": "vigil_scope.v1", "org_id": org_id, "project_id": project_id,
        "task": {"id": task_id, "name": d.get("name") or r["name"], "version": version},
        "workflow_run_id": workflow_run_id, "trigger": link["trigger"] if link else "schedule",
        "period": {"start": ps, "end": pe, **({
            "requested": {"start": int(requested["start"]), "end": int(requested["end"])},
            "note": snap_period(int(requested["start"]), int(requested["end"]),
                                step_s).get("note")} if requested else {})},
        "step_s": step_s, "baseline_weeks": weeks,
        "source_id": d.get("source_id"), "signal_set": {"id": sset.get("id"),
                                                         "version": sset.get("version")},
        "signal_sets": signal_sets,
        "signals": signals, "variables": variables,
        "dashboard": report_links.dashboard_context(metric_source, sset,
                                                    [r.get("key") for r in regions]),
        "region_variable": sset.get("region_variable") or "region",
        "region_label": sset.get("region_label") or "region", "service_label": "service",
        "regions": regions, "regions_selected": resolved["count"],
        "groups": pl.groups_of(regions),
        "group_tiers": {g["name"]: g["tier"] for g in
                        rg.list_groups(connection, org_id, may_see_restricted=True)},
        "by_group": resolved["by_group"],
        "by_tier": resolved["by_tier"], "unknown_regions": resolved["unknown"],
        "health_model": {"standard": True, "skills": skills},
        "topology": pl.topology_of(skills), "settings": settings.to_dict(),
        "settings_version": settings_store.get_org(connection, org_id)["version"],
        "outputs": d.get("outputs") or {"internal": True}, "approval": d.get("approval") or {},
        "dry_run": dry, "sample": sample if dry else None,
        "timezone": settings.timezone,
    }
    if not signals:
        raise TaskError("the task's signal set has no signals")
    source = source_for_scope(connection, app_settings, scope)
    caps = source.capabilities()
    if dry:
        # THE PREVIEW SHOWS WHAT MATTERS (P1 acceptance B2): the regions the person picked, else
        # the ones whose signals crossed their own lines most this period, else traffic order.
        # A restricted region is never scored, picked automatically or named in the preview
        # (#557 review): an unrestricted dry run's scope.json and report go to anyone with
        # run_content:read. A person can still pick one by name, which restricts the run.
        secret = {g["name"] for g in rg.list_groups(connection, org_id, may_see_restricted=True)
                  if g["restricted"]}
        private = {str(r.get("key")) for r in resolved.get("regions") or []
                   if secret & set(r.get("groups") or [])}
        regions, preview = pl.preview_regions(list(resolved.get("regions") or []), sample=sample,
                                              asked=asked, source=source, scope=scope,
                                              private=private)
        scope.update(regions=regions, groups=pl.groups_of(regions), preview=preview)
        if isinstance(scope.get("dashboard"), dict) and scope["dashboard"].get("regions"):
            keep = {str(r.get("key")) for r in regions}
            scope["dashboard"] = {**scope["dashboard"], "regions": {
                k: v for k, v in scope["dashboard"]["regions"].items() if str(k) in keep}}
    scope["concurrency"] = pl.plan_concurrency(cap=int(settings.parallelism.cap),
                                               cpu_reserve=int(settings.parallelism.cpu_reserve),
                                               rate_limit_per_s=float(caps.rate_limit_per_s))
    index_task = task_id + (DRY_SUFFIX if dry else "")
    # A scope that includes a restricted region group makes the run's content restricted too.
    hidden = {g["name"] for g in rg.list_groups(connection, org_id, may_see_restricted=True)
              if g["restricted"]}
    restricted = bool(hidden & {g for reg in regions for g in reg.get("groups") or []})
    scope["restricted"] = restricted
    if not restricted:
        scope = pl.public_scope(scope, hidden, {
            str(r.get("key")) for r in resolved.get("regions") or []
            if hidden & set(r.get("groups") or [])})
    store = store_from_settings(app_settings)
    folder = None
    for _attempt in range(3):
        rv = runs.next_version(connection, org_id, index_task, _dt(ps), _dt(pe))
        try:
            with connection.begin_nested():
                folder = runs.open_run(connection, store, org_id=org_id, project_id=project_id,
                                       task_id=index_task, period_start=_dt(ps),
                                       period_end=_dt(pe), version=rv,
                                       retention_days=int(d.get("retention_days") or 0) or None,
                                       restricted=restricted)
            break
        except Exception as error:  # noqa: BLE001 — a concurrent rerun took the version
            if "unique" not in str(error).lower() and "duplicate" not in str(error).lower():
                raise
    if folder is None:
        raise TaskError("could not take a report version for this period", 409)
    runs.record_groups(connection, folder.manifest.run_id,
                       [g for reg in regions for g in reg.get("groups") or []])
    scope["vigil_run_id"] = folder.manifest.run_id
    scope["report_version"] = rv
    scope["expires_at"] = folder.manifest.expires_at
    folder.put("scope.json", pl.dumps(scope))
    if scope["period"].get("note"):
        from . import runlog

        runlog.say(f"scope · {scope['period']['note']}", level="warn")
    runs.add_counts(connection, folder.manifest.run_id, {
        "regions": len(regions), "signals": len(signals), "dry_run": int(dry),
        "task_version": version, "concurrency": scope["concurrency"]["n"]})
    if link is None:
        connection.execute(text(
            "INSERT INTO vigil_task_runs (workflow_run_id, org_id, task_id, task_version, "
            "vigil_run_id, trigger, period_start, period_end, dry_run, actor) VALUES (:w, :o, :t, "
            ":v, :r, 'schedule', :ps, :pe, false, 'schedule') ON CONFLICT (workflow_run_id) "
            "DO UPDATE SET vigil_run_id = EXCLUDED.vigil_run_id"),
            {"w": workflow_run_id, "o": org_id, "t": task_id, "v": version,
             "r": folder.manifest.run_id, "ps": _dt(ps), "pe": _dt(pe)})
    else:
        connection.execute(text(
            "UPDATE vigil_task_runs SET vigil_run_id = :r, period_start = :ps, period_end = :pe "
            "WHERE workflow_run_id = :w"),
            {"r": folder.manifest.run_id, "ps": _dt(ps), "pe": _dt(pe), "w": workflow_run_id})
    # STEP OUTPUTS HOLD IDS AND COUNTS ONLY (#542 review): the for_each goes through region
    # INDEXES; each body reads its region from scope.json in the run's folder.
    items = [{"index": i} for i in range(len(regions))]
    return {"vigil_run_id": folder.manifest.run_id, "regions": items, "region_count": len(items),
            "concurrency": scope["concurrency"]["n"], "concurrency_plan": scope["concurrency"],
            "period": {"start": ps, "end": pe}, "report_version": rv, "dry_run": dry,
            "expires_at": folder.manifest.expires_at}


def _truthy(v: Any) -> bool:
    return v is True or str(v).strip().lower() in ("1", "true", "yes")


def _judged_by(threshold: Any) -> dict[str, Any]:
    """The fields of a signal's watched threshold that decide a breach."""
    th = threshold if isinstance(threshold, Mapping) else {}
    return {k: th.get(k) for k in ("sev2", "sev3", "direction", "persistence_s", "conflict")
            if th.get(k) is not None}


def union_signals(sets: Sequence[Mapping[str, Any]]) -> tuple[list[dict], list[dict]]:
    """The signals of several signal sets as one list, each signal once: two dashboards that
    chart the same query (the same PromQL, the same datasource) are read once, and the signal
    says every set it belongs to (``set_ids``). Each signal keeps its own set's region variable
    and label. A signal id two sets use for DIFFERENT queries is made unique (``id__2``: label-safe, as
    ids become label values and file names).
    Returns (signals, signal_sets) — the second is the report's sections: id, name, version,
    dashboard_uid and the signal ids of each set, in the task's order."""
    import re as _re

    from .series import DUP_SUFFIX

    out: list[dict] = []
    by_key: dict[tuple, dict] = {}
    ids: set[str] = set()
    sections = []
    for s in sets:
        members = []
        for raw in s.get("signals") or []:
            sig = dict(raw)
            # The SAME signal only when everything that changes how it is judged is the same:
            # query, datasource, its Sev2/Sev3 lines (and direction, persistence), kind, unit,
            # and its set's region variable and label. A query two dashboards judge against
            # different lines stays two signals, each in its own dashboard's section.
            key = (_re.sub(r"\s+", " ", str(sig.get("query") or "")).strip(),
                   json.dumps(sig.get("datasource") or {}, sort_keys=True),
                   json.dumps(sig.get("target") or {}, sort_keys=True) if not sig.get("query") else "",
                   json.dumps(_judged_by(sig.get("threshold")), sort_keys=True, default=str),
                   json.dumps(sig.get("thresholds") or [], sort_keys=True, default=str)
                   if not sig.get("threshold") else "",
                   str(sig.get("kind") or ""), str(sig.get("unit") or ""),
                   str(s.get("region_variable") or "region"), str(s.get("region_label") or "region"))
            seen = by_key.get(key)
            if seen is not None and key[0]:
                seen["set_ids"].append(s["id"])
                members.append(seen["id"])
                continue
            base, n = str(sig.get("id") or "signal"), 1
            sig_id = base
            while sig_id in ids:
                n += 1
                sig_id = f"{base}{DUP_SUFFIX}{n}"
            sig.update(id=sig_id, set_ids=[s["id"]],
                       region_variable=s.get("region_variable") or "region",
                       region_label=s.get("region_label") or "region")
            ids.add(sig_id)
            by_key[key] = sig
            out.append(sig)
            members.append(sig_id)
        sections.append({"id": s["id"], "name": s.get("name") or s["id"],
                         "version": s.get("version"), "dashboard_uid": s.get("dashboard_uid"),
                         "signals": members, "annotations": s.get("annotations")})
    return out, sections


def source_for_scope(connection: Any, app_settings: Any, scope: Mapping[str, Any]) -> Any:
    from . import sources_config as sc

    return sc.build(connection, app_settings, str(scope["org_id"]), str(scope["source_id"]),
                    operations_project=str(scope.get("project_id") or ""),
                    workflow_run=scope.get("workflow_run_id"))


#: At most this many regions a person can pick for a dry run's preview.
MAX_PREVIEW_REGIONS = 10

REQUERY_STEP_S = 60
REQUERY_MAX_S = 6 * 3600


def annotations_for_scope(connection: Any, app_settings: Any, scope: Mapping[str, Any],
                          findings: Sequence[Any] = ()) -> dict[str, Any]:
    """The run's Grafana annotations (vigil/annotations): maintenance windows and deploys in
    the period, read once through the task's source. ``{windows, deploys, note, read}``; the
    note says why nothing was read (annotations off, a source without them, a tool not granted),
    and the run carries on."""
    from . import annotations as an

    settings = _settings_from_scope(scope)
    if not settings.annotations.enabled:
        return {"windows": [], "deploys": [], "read": 0, "note": "annotations are off in settings"}
    start, end = int(scope["period"]["start"]), int(scope["period"]["end"])
    try:
        src = source_for_scope(connection, app_settings, scope)
    except Exception as error:  # noqa: BLE001 — annotations are context
        return {"windows": [], "deploys": [], "read": 0,
                "note": f"annotations not read: the source could not be opened ({error})"[:300]}
    rows, note = an.fetch(src, scope.get("signal_sets") or [], start, end,
                          settings.annotations.maintenance_words)
    private: list[str] = []
    if not scope.get("restricted") and scope.get("org_id"):
        # An unrestricted run never names a restricted region, even through an annotation.
        from .impact import restricted_regions

        try:
            private = restricted_regions(connection, str(scope["org_id"]))
        except Exception:  # noqa: BLE001 — without the list, read nothing rather than leak
            return {"windows": [], "deploys": [], "read": 0,
                    "note": "annotations not used: the restricted regions could not be checked"}
    wins, deploys = an.windows(rows, settings, an.known_values(findings, scope), private)
    return {"windows": wins, "deploys": deploys, "read": len(rows), "note": note}


def _settings_from_scope(scope: Mapping[str, Any]) -> Any:
    from .settings import VigilSettings

    try:
        return VigilSettings.from_dict(scope.get("settings") or {})
    except Exception:  # noqa: BLE001 — the defaults read annotations
        return VigilSettings()


def requery_for_scope(connection: Any, app_settings: Any, scope: Mapping[str, Any]
                      ) -> Callable[[Any, int, int], Any]:
    """(key, start, end) -> the series at 1-minute resolution for the validator's requery
    (windows up to 6 hours; longer ones, such as leaks, are not re-queried)."""
    from . import pipeline as pl

    sigs = {s["id"]: s for s in scope.get("signals") or []}
    cache: dict[str, Any] = {}

    def requery(key: Any, start: int, end: int) -> Any:
        if end - start > REQUERY_MAX_S or key.signal not in sigs or not key.region:
            return None
        if "source" not in cache:
            cache["source"] = source_for_scope(connection, app_settings, scope)
        src = cache["source"]
        step = max(REQUERY_STEP_S, int(getattr(src.capabilities(), "min_step_s", 60)))
        sq = pl.signal_query(sigs[key.signal], key.region, scope)
        dims = {scope.get("region_label") or "region": key.region}
        if key.service:
            dims[scope.get("service_label") or "service"] = key.service
        got = src.query_range(sq, int(start), int(end), step, dims)
        for s in got:
            if (s.key.service or None) == (key.service or None) and s.key.labels == key.labels:
                return s
        return got[0] if len(got) == 1 else None

    return requery


_RATE_ARG = re.compile(r"\b(?:rate|irate|increase)\s*\(\s*([A-Za-z_:][A-Za-z0-9_:]*)")


def _promql_source(connection: Any, app_settings: Any, scope: Mapping[str, Any], cache: dict):
    if "source" not in cache:
        try:
            cache["source"] = source_for_scope(connection, app_settings, scope)
        except Exception:  # noqa: BLE001 — no source: the checks that need one are skipped
            cache["source"] = None
    src = cache["source"]
    if src is None or not getattr(src.capabilities(), "promql", False):
        return None
    return src


def coverage_for_scope(connection: Any, app_settings: Any, scope: Mapping[str, Any]
                       ) -> dict[str, Any]:
    """The validator's coverage callbacks for a PromQL source (else None each):

    ``up(key, start, end)``      the share of the region's scrape targets up, per step;
    ``resets(key, start, end)``  counter resets of the signal's counters in the window;
    ``alternate(key, start, end)`` the signal from the alternate query a health skill names
                                 (``investigate.alternates: {signal: query}``)."""
    from . import pipeline as pl
    from .sources.base import SignalQuery
    from .series import Series

    sigs = {s["id"]: s for s in scope.get("signals") or []}
    alts: dict[str, str] = {}
    for sk in (scope.get("health_model") or {}).get("skills") or []:
        alts.update({str(k): str(v) for k, v in
                     ((sk.get("investigate") or {}).get("alternates") or {}).items()})
    cache: dict[str, Any] = {}
    rl = scope.get("region_label") or "region"

    def _dims(key: Any) -> dict[str, Any]:
        dims = {rl: key.region}
        return dims

    def up(key: Any, start: int, end: int) -> Any:
        src = _promql_source(connection, app_settings, scope, cache)
        if src is None or not key.region or end - start > REQUERY_MAX_S:
            return None
        got = src.query_range("up", int(start), int(end) + 1, 60, _dims(key))
        if not got:
            return None
        import numpy as np

        t = got[0].t
        mat = np.vstack([g.v for g in got if len(g.t) == len(t)])
        return Series(key, got[0].meta, got[0].step_s, t, np.nanmean(mat, axis=0))

    def resets(key: Any, start: int, end: int) -> Any:
        src = _promql_source(connection, app_settings, scope, cache)
        sig = sigs.get(key.signal)
        if src is None or sig is None or not key.region:
            return None
        names = sorted(set(_RATE_ARG.findall(str(sig.get("query") or ""))))
        if not names:
            return None
        n = 0
        for name in names[:3]:
            span = max(300, int(end) - int(start))
            got = src.query_range(f"sum(resets({name}[{span}s]))", int(end), int(end) + 1, 60,
                                  _dims(key))
            for g in got:
                vals = g.v[~np.isnan(g.v)] if len(g.v) else g.v
                if len(vals):
                    n += int(round(float(vals[-1])))
        return n

    other = _alternate_source_id(connection, scope)

    def alternate(key: Any, start: int, end: int) -> Any:
        if key.signal not in sigs:
            return None
        q = alts.get(key.signal)
        if q:
            # A health skill's own alternate query, on the task's source.
            if "source" not in cache:
                cache["source"] = source_for_scope(connection, app_settings, scope)
            src = cache["source"]
            sq = pl.signal_query({**sigs[key.signal], "query": q}, key.region, scope)
        elif other:
            # THE SOURCE'S ALTERNATE (v1.5.3): the same signal query, read directly from the
            # Prometheus-compatible API behind the dashboard's datasource.
            if "alternate" not in cache:
                from . import sources_config as sc

                cache["alternate"] = sc.build(connection, app_settings, str(scope["org_id"]),
                                              other,
                                              operations_project=str(scope.get("project_id") or ""))
            src = cache["alternate"]
            sq = pl.signal_query(sigs[key.signal], key.region, scope)
        else:
            return None
        got = src.query_range(sq, int(start), int(end), pl.STEP_S,
                              {rl: key.region, **({"service": key.service} if key.service else {})})
        for g in got:
            if (g.key.service or None) == (key.service or None) and (
                    not key.labels or g.key.labels == key.labels):
                return g
        return got[0] if len(got) == 1 else None

    import numpy as np  # noqa: F401 — used by the closures

    return {"up": up, "resets": resets,
            "alternate": alternate if (alts or other) else None}


def _alternate_source_id(connection: Any, scope: Mapping[str, Any]) -> Optional[str]:
    """The task's source's ``alternate_source_id`` (an MCP source's direct Prometheus), if any."""
    try:
        row = connection.execute(text(
            "SELECT config FROM vigil_sources WHERE org_id = :o AND id = :i"),
            {"o": str(scope.get("org_id") or ""), "i": str(scope.get("source_id") or "")}
        ).scalar()
    except Exception:  # noqa: BLE001 — no row to read: no alternate
        return None
    cfg = row if isinstance(row, dict) else {}
    sid = str(cfg.get("alternate_source_id") or "").strip()
    if not sid:
        return None
    # CHECKED AGAIN AT USE (#569 review): a source archived (or changed) since it was picked as
    # the alternate is refused, and the check is skipped with the reason in the run log.
    from . import sources_config as sc

    try:
        sc.check_alternate(connection, str(scope.get("org_id") or ""), sid)
    except sc.SourceConfigError as refused:
        from . import runlog

        runlog.say(f"alternate source {sid} not used · {refused}", level="warn")
        return None
    except Exception:  # noqa: BLE001 — cannot be read: not used
        return None
    return sid


def previous_problems(connection: Any, app_settings: Any, scope: Mapping[str, Any]) -> list:
    """The problems of the task's latest complete report of an EARLIER period (for lifecycle:
    ongoing, recurring, resolved). A dry run compares with the real series too. A rerun of the
    same period (or a run now a few minutes later, whose rolling period is nearly the same) is
    never the previous period: a report counts only if it ended by the middle of this one."""
    from . import pipeline as pl
    from . import runs
    from .store import RunFolder

    task_id = str((scope.get("task") or {}).get("id") or "")
    r = connection.execute(text(
        "SELECT run_id FROM vigil_runs WHERE org_id = :o AND task_id = :t AND status = 'complete' "
        "AND deleted_at IS NULL AND period_start < :ps AND period_end <= :mid "
        "ORDER BY period_start DESC, version DESC "
        "LIMIT 1"), {"o": scope["org_id"], "t": task_id,
                     "ps": _dt(int(scope["period"]["start"])),
                     "mid": _dt((int(scope["period"]["start"]) + int(scope["period"]["end"]))
                                // 2)}).first()
    if r is None:
        return []
    row = runs.row(connection, r[0])
    try:
        store, prefix = runs.folder_of(app_settings, row)
    except runs.RunError:
        return []
    folder = RunFolder(store, prefix, run_id=row["run_id"], org_id=row["org_id"],
                       task_id=row["task_id"], period=prefix.split("/")[2],
                       created_at=row["created_at"], expires_at=row["expires_at"])
    got = pl.read_json(folder, "problems.json") or {}
    return list(got.get("problems") or [])


def note_finished(connection: Any, vigil_run_id: str) -> None:
    connection.execute(text(
        "UPDATE vigil_tasks SET updated_at = now() WHERE id = (SELECT task_id FROM "
        "vigil_task_runs WHERE vigil_run_id = :r LIMIT 1)"), {"r": vigil_run_id})


# ── runs and reports ──────────────────────────────────────────────────────────────────────────

ENDED = ("failed", "cancelled", "canceled", "deadlettered", "stopped")  # = runs.ENDED_WORKFLOW


def reconcile(connection: Any, app_settings: Any, org_id: str) -> int:
    """A Vigil run whose workflow run ended without finishing it is closed as failed (its
    folder sealed with what it holds), so the index never shows it running forever."""
    from . import runs

    rows = connection.execute(text(
        "SELECT v.run_id FROM vigil_runs v JOIN vigil_task_runs t ON t.vigil_run_id = v.run_id "
        "JOIN workflow_runs w ON w.id = t.workflow_run_id WHERE v.org_id = :o "
        "AND v.status = 'running' AND w.status = ANY(:ended)"),
        {"o": org_id, "ended": list(ENDED)}).scalars().all()
    closed = 0
    for rid in rows:
        try:
            with connection.begin_nested():
                folder = runs.reopen(connection, app_settings, rid)
                runs.seal_listing(folder)
                runs.complete(connection, folder, status="failed")
                closed += 1
        except Exception:  # noqa: BLE001 — the next look tries again
            continue
    return closed


def reconcile_all(engine: Any, app_settings: Any) -> int:
    """Every org's runs whose workflow ended unfinished, closed (the retention lease's pass)."""
    with engine.begin() as c:
        orgs = c.execute(text(
            "SELECT DISTINCT org_id FROM vigil_runs WHERE status = 'running'")).scalars().all()
    closed = 0
    for org in orgs:
        with engine.begin() as c:
            closed += reconcile(c, app_settings, org)
    return closed


def task_runs(connection: Any, org_id: str, task_id: str, *, limit: int = 50,
              may_see_restricted: bool = True) -> list[dict]:
    """A task's runs, newest first. A run whose scope includes a restricted region group is left
    out for a caller without vigil:restricted_read (the rule of /v1/vigil/runs)."""
    rows = connection.execute(text(
        "SELECT t.workflow_run_id, t.task_version, t.vigil_run_id, t.trigger, t.period_start, "
        "t.period_end, t.dry_run, t.actor, t.created_at, w.status AS workflow_status, "
        + STATUS + " AS vigil_status, vigil_runs.version AS report_version, "
        "vigil_runs.counts "
        "FROM vigil_task_runs t LEFT JOIN workflow_runs w ON w.id = t.workflow_run_id "
        "LEFT JOIN vigil_runs ON vigil_runs.run_id = t.vigil_run_id "
        "WHERE t.org_id = :o AND t.task_id = :t AND (:see OR vigil_runs.run_id IS NULL OR NOT "
        + RESTRICTED + ") "
        "ORDER BY t.created_at DESC LIMIT :l"),
        {"o": org_id, "t": task_id, "l": max(1, min(int(limit), 500)),
         "see": bool(may_see_restricted)}).mappings().all()
    return [{"workflow_run_id": r["workflow_run_id"], "task_version": int(r["task_version"]),
             "vigil_run_id": r["vigil_run_id"], "trigger": r["trigger"],
             "period_start": _iso(r["period_start"]), "period_end": _iso(r["period_end"]),
             "dry_run": bool(r["dry_run"]), "actor": r["actor"], "created_at": _iso(r["created_at"]),
             "workflow_status": r["workflow_status"], "vigil_status": r["vigil_status"],
             "report_version": r["report_version"], "counts": dict(r["counts"] or {})}
            for r in rows]


def _step_tokens(connection: Any, output: Mapping[str, Any]) -> tuple[int, float]:
    """Tokens and cost of the model calls a step made: the agent runs it names (S5's agent
    steps record ``agent_run_id`` / ``agent_run_ids``). Vigil's statistical steps make none."""
    # The validator and root-cause steps report their own spend (the same numbers the run's
    # counts and the report's cost line carry); read those first.
    tokens, usd, said = 0, 0.0, False
    for prefix in ("validator", "root_cause"):
        if output.get(f"{prefix}_tokens") is not None or output.get(f"{prefix}_usd") is not None:
            said = True
            tokens += int(output.get(f"{prefix}_tokens") or 0)
            usd += float(output.get(f"{prefix}_usd") or 0)
    if said:
        return tokens, round(usd, 6)
    ids = [str(output[k]) for k in ("agent_run_id",) if output.get(k)]
    ids += [str(x) for x in output.get("agent_run_ids") or []]
    if not ids:
        return 0, 0.0
    got = connection.execute(text(
        "SELECT COALESCE(sum(total_tokens), 0), COALESCE(sum(cost_usd_micros), 0) FROM llm_calls "
        "WHERE run_id = ANY(:ids)"), {"ids": ids}).first()
    return int(got[0] or 0), round(float(got[1] or 0) / 1e6, 6)


_OPEN = ("pending", "ready", "leased", "running", "waiting")


def _step_status(statuses: list[str]) -> str:
    """A step's status over its items (a for_each step has one per region): running while any
    item is open, failed when one failed, else done. Never the first item's status alone."""
    if any(s in ("leased", "running") for s in statuses):
        return "running"
    if any(s == "waiting" for s in statuses):
        return "waiting"
    if any(s in ("pending", "ready") for s in statuses):
        return "running" if any(s == "succeeded" for s in statuses) else statuses[0]
    for bad in ("failed", "deadlettered", "cancelled"):
        if bad in statuses:
            return bad
    return "succeeded" if all(s in ("succeeded", "skipped") for s in statuses) else statuses[-1]


def pipeline_view(connection: Any, org_id: str, task_id: str, workflow_run_id: str, *,
                  may_see_restricted: bool = True,
                  app_settings: Any = None) -> Optional[dict[str, Any]]:
    """The run view's data while the run is still writing: each step's status, duration,
    tokens and cost, and one lane per region (queued, running, collected, not collected,
    failed) read from the workflow's own step rows and the run index's counts, never from the
    unsealed folder."""
    link = connection.execute(text(
        "SELECT t.*, w.status AS workflow_status, " + RESTRICTED + " AS restricted, "
        + STATUS + " AS vigil_status, vigil_runs.counts, vigil_runs.version "
        "FROM vigil_task_runs t JOIN workflow_runs w ON w.id = t.workflow_run_id "
        "LEFT JOIN vigil_runs ON vigil_runs.run_id = t.vigil_run_id "
        "WHERE t.org_id = :o AND t.task_id = :t AND t.workflow_run_id = :w"),
        {"o": org_id, "t": task_id, "w": workflow_run_id}).mappings().first()
    if link is None or (link["restricted"] and not may_see_restricted):
        return None
    rows = connection.execute(text(
        "SELECT step_id, step_kind, iteration, status, attempt, input, output, last_error, "
        "started_at, completed_at FROM workflow_step_runs WHERE workflow_run_id = :w "
        "ORDER BY created_at, step_id, iteration"), {"w": workflow_run_id}).mappings().all()
    steps: dict[str, dict[str, Any]] = {}
    lanes: list[dict[str, Any]] = []
    regions: list[dict] = []
    # Region names come from the run's scope.json (the region catalogue's own keys; the step
    # rows hold indexes only).
    names: dict[int, dict] = {}
    if link["vigil_run_id"] and app_settings is not None:
        try:
            from . import pipeline as pl
            from . import runs as _runs
            from .store import RunFolder

            row = _runs.row(connection, link["vigil_run_id"])
            store, prefix = _runs.folder_of(app_settings, row)
            folder = RunFolder(store, prefix, run_id=row["run_id"], org_id=row["org_id"],
                               task_id=row["task_id"], period=prefix.split("/")[2],
                               created_at=row["created_at"], expires_at=row["expires_at"])
            names = {i: {"key": reg.get("key"), "tier": reg.get("tier")} for i, reg in
                     enumerate((pl.read_json(folder, "scope.json") or {}).get("regions") or [])}
        except Exception:  # noqa: BLE001 — lanes show indexes when the folder is gone
            names = {}
    for r in rows:
        out = dict(r["output"] or {})
        dur = (r["completed_at"] - r["started_at"]).total_seconds() \
            if r["started_at"] and r["completed_at"] else None
        tokens, cost = _step_tokens(connection, out)
        if r["step_id"] == "scope" and isinstance(out.get("regions"), list):
            regions = [{} for _ in out["regions"]]
        if r["step_id"] == "collect_region":
            item = ((r["input"] or {}).get("item") or {}) if isinstance(r["input"], dict) else {}
            item = names.get(int(item.get("index", r["iteration"])), {}) or item
            state = {"pending": "queued", "ready": "queued", "leased": "running",
                     "running": "running", "waiting": "running"}.get(r["status"])
            if state is None:
                state = ("collected" if out.get("collected") else "not_collected") \
                    if r["status"] == "succeeded" else r["status"]
            lanes.append({"region": item.get("key"), "tier": item.get("tier"),
                          "index": int(r["iteration"]), "status": state,
                          "series": out.get("series"), "findings": out.get("findings"),
                          "reason": out.get("reason"), "seconds": dur})
        status = shown_status(str(r["status"]), out)
        waiting = out.get("waiting") if isinstance(out.get("waiting"), dict) else {}
        agg = steps.setdefault(r["step_id"], {
            "step_id": r["step_id"], "kind": r["step_kind"], "status": status,
            "started_at": None, "completed_at": None, "duration_s": 0.0, "tokens": 0,
            "cost_usd": 0.0, "attempts": 0, "items": 0, "last_error": None})
        agg["items"] += 1
        agg.setdefault("_statuses", []).append(status)
        if status == "running" and waiting.get("reason"):
            agg["activity"] = str(waiting["reason"])[:300]
        agg["attempts"] += int(r["attempt"] or 0)
        agg["tokens"] += tokens
        agg["cost_usd"] = round(agg["cost_usd"] + cost, 6)
        agg["busy_s"] = round(agg.get("busy_s", 0.0) + (dur or 0.0), 3)
        if r["started_at"]:
            agg["_start"] = min(filter(None, [agg.get("_start"), r["started_at"]]))
        if r["completed_at"]:
            agg["_end"] = max(filter(None, [agg.get("_end"), r["completed_at"]]))
        if r["status"] not in ("succeeded", "failed", "skipped", "cancelled", "deadlettered"):
            agg["_open"] = True
        agg["last_error"] = r["last_error"] or agg["last_error"]
    for agg in steps.values():
        agg["status"] = _step_status(agg.pop("_statuses", []) or [agg["status"]])
        # Wall time, first start to last finish: for_each items run side by side, so their
        # summed time (busy_s) overstates the step.
        start, end = agg.pop("_start", None), agg.pop("_end", None)
        agg["started_at"], agg["completed_at"] = _iso(start), _iso(end)
        if agg.pop("_open", False):
            end = None          # still running: no duration yet
        agg["duration_s"] = round((end - start).total_seconds(), 3) \
            if start is not None and end is not None else None
    seen = {lane["index"] for lane in lanes}
    for i, _reg in enumerate(regions):
        if i not in seen:
            reg = names.get(i, {})
            lanes.append({"region": reg.get("key"), "tier": reg.get("tier"), "index": i,
                          "status": "queued", "series": None, "findings": None, "reason": None,
                          "seconds": None})
    lanes.sort(key=lambda x: x["index"])
    if "collect_region" in steps:
        steps["collect_region"]["regions_total"] = len(lanes)
        steps["collect_region"]["regions_done"] = sum(
            1 for lane in lanes if lane["status"] not in ("queued", "running"))
        # A region still queued (no item row yet) means Collect has not finished, whatever its
        # first items say (run-log walk: "Step 2 of 10 · 20 %" through all of Collect).
        if steps["collect_region"]["regions_done"] < len(lanes) \
                and steps["collect_region"]["status"] == "succeeded":
            steps["collect_region"]["status"] = "running"
    # Each step's model spend from the run's per-step costs (every attempt, the weekly review's
    # included in render's): the one source of the header, the log and the report appendix.
    from .runs import step_costs_of

    for step_id, c in step_costs_of(dict(link["counts"] or {})).items():
        if step_id in steps:
            steps[step_id].update(
                tokens=int(c.get("tokens_in") or 0) + int(c.get("tokens_out") or 0),
                cost_usd=round(float(c.get("usd") or 0), 6), agent_calls=int(c.get("calls") or 0),
                tokens_in=int(c.get("tokens_in") or 0), tokens_out=int(c.get("tokens_out") or 0))
    return {"workflow_run_id": workflow_run_id, "vigil_run_id": link["vigil_run_id"],
            "workflow_status": link["workflow_status"], "vigil_status": link["vigil_status"],
            "report_version": link["version"], "trigger": link["trigger"],
            "dry_run": bool(link["dry_run"]), "counts": dict(link["counts"] or {}),
            "steps": list(steps.values()), "lanes": lanes,
            "totals": _totals(steps, dict(link["counts"] or {}))}


#: A step parked with one of these wait kinds is working (its agents run on the worker).
AGENT_WAITS = frozenset({"agent_run"})


def shown_status(status: str, output: Mapping[str, Any]) -> str:
    """A step row's status as the run view shows it: a step parked between ticks while its
    agents work on the worker (a wait of kind ``agent_run``) is RUNNING, never "waiting to
    start" (#549 final acceptance M4)."""
    waiting = output.get("waiting") if isinstance(output.get("waiting"), Mapping) else {}
    if status in ("ready", "pending", "waiting") and waiting.get("kind") in AGENT_WAITS:
        return "running"
    return status


def _totals(steps: Mapping[str, Mapping[str, Any]], counts: Mapping[str, Any]) -> dict[str, Any]:
    """The run's totals for its header: every step's agent spend PLUS what was spent on it
    after the run (on-demand Investigates, which belong to no step) — the same total as the
    run's ``agent_usd`` (#549 re-test D-07). Per kind too, for the breakdown."""
    def num(k: str) -> float:
        try:
            return float(counts.get(k) or 0)
        except (TypeError, ValueError):
            return 0.0

    tokens = sum(int(s.get("tokens") or 0) for s in steps.values()) + int(num(
        "investigate_tokens"))
    usd = sum(float(s.get("cost_usd") or 0) for s in steps.values()) + num("investigate_usd")
    return {"tokens": max(tokens, int(num("agent_tokens"))),
            "cost_usd": round(max(usd, num("agent_usd")), 6),
            "investigate_tokens": int(num("investigate_tokens")),
            "investigate_usd": round(num("investigate_usd"), 6),
            "agent_tokens": int(num("agent_tokens")), "agent_usd": round(num("agent_usd"), 6)}


def reports(connection: Any, org_id: str, task_id: str, *, period_start: Any = None,
            period_end: Any = None, include_dry: bool = False,
            may_see_restricted: bool = True) -> list[dict[str, Any]]:
    """Every report of a task (newest period first, then newest version), from the run index:
    each one's period, version, status, counts, expiry and the files to fetch."""
    from . import runs

    ids = [task_id] + ([task_id + DRY_SUFFIX] if include_dry else [])
    out = []
    for tid in ids:
        for r in runs.list_runs(connection, org_id, task_id=tid, limit=500,
                                include_restricted=may_see_restricted):
            if period_start is not None and r["period_start"] and \
                    _ts(r["period_start"]) != _ts(period_start):
                continue
            if period_end is not None and r["period_end"] and \
                    _ts(r["period_end"]) != _ts(period_end):
                continue
            v = int(r["version"])
            r["dry_run"] = tid.endswith(DRY_SUFFIX)
            r["files"] = {fmt: f"report/v{v}.{ext}" for fmt, ext in
                          (("json", "json"), ("html", "html"), ("markdown", "md"),
                           ("confluence", "confluence.xml"))} \
                if r["status"] == "complete" and r["available"] else {}
            out.append(r)
    out.sort(key=lambda r: (r["period_end"] or "", r["version"]), reverse=True)
    return out


def discover_regions(connection: Any, app_settings: Any, org_id: str, source_id: str, *,
                     label: str = "region", match: Optional[str] = None,
                     exclude: tuple[str, ...] = (), into: Optional[Mapping[str, Any]] = None,
                     preview: bool = False, see: bool = True) -> dict[str, Any]:
    """Region discovery through a configured source (label_values), into the catalogue."""
    from . import regions as rg
    from . import sources_config as sc
    from .sources.discovery import discover_regions as found

    src = sc.build(connection, app_settings, org_id, source_id)
    values = found(src, label, match, exclude=exclude)
    return {**rg.discover(connection, org_id, lambda: values, into=into, preview=preview,
                          see=see),
            "label": label,
            "values": len(values)}
