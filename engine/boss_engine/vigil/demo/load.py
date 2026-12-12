"""Load the demo fleet into BOSS's own metric floor, through its write path.

Each demo service is a ``monitored_services`` row (``monitoring.find_or_create_service``,
environment ``vigil-demo``); points are stamped (``monitoring.stamp``) and written with
``monitoring.write_points``, exactly as an OTLP or remote-write push lands. Every demo series
carries ``vigil_demo="1"``, which the floor's 7-day prune spares (the baseline needs 5 weeks).

Then :class:`vigil.sources.floor.BossFloorSource` serves it as a Prometheus-compatible source
(promql_lite), and the demo dashboard (``dashboard.json``) imports cleanly against it.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

import numpy as np

from . import fleet

DEMO_ENVIRONMENT = "vigil-demo"
DEMO_LABEL = "vigil_demo"
MAX_WEEKS = 8
DASHBOARD_PATH = Path(__file__).with_name("dashboard.json")


def demo_dashboard() -> dict[str, Any]:
    return json.loads(DASHBOARD_PATH.read_text())


def _connect_of(db: Any) -> Callable[[], Any]:
    return db.begin if hasattr(db, "begin") and hasattr(db, "connect") else db


#: Where a demo load keeps its progress: each demo service's ``monitored_services.onboarding``
#: (``{"sig", "end", "done": [regions]}``), committed after every (region, service), so a retry,
#: a new lease or a crashed worker carries on from there instead of starting over.
CHECKPOINT = "vigil_demo_load"


def _signature(p: Any) -> str:
    return f"{p.weeks}:{','.join(p.regions)}:{','.join(p.services)}"


def _checkpoints(c: Any, service_ids: list[str]) -> dict[str, dict]:
    from sqlalchemy import text as sql

    rows = c.execute(sql("SELECT id, onboarding->'" + CHECKPOINT + "' FROM monitored_services "
                         "WHERE id = ANY(:ids)"), {"ids": service_ids}).all()
    return {r[0]: dict(r[1]) for r in rows if isinstance(r[1], dict)}


def _save_checkpoint(c: Any, service_id: str, value: Optional[dict]) -> None:
    from sqlalchemy import text as sql

    c.execute(sql("UPDATE monitored_services SET onboarding = CASE WHEN CAST(:v AS jsonb) IS NULL "
                  "THEN onboarding - '" + CHECKPOINT + "' ELSE jsonb_set(onboarding, '{"
                  + CHECKPOINT + "}', CAST(:v AS jsonb)) END, updated_at = now() WHERE id = :s"),
              {"s": service_id, "v": None if value is None else json.dumps(value)})


def load_demo(db: Any, project_id: str, *, end: Optional[int] = None, weeks: int = 5,
              regions: Optional[tuple[str, ...]] = None, services: Optional[tuple[str, ...]] = None,
              actor: str = "vigil-demo", progress: Optional[Callable[[str], None]] = None,
              deadline: Optional[float] = None) -> dict[str, Any]:
    """Seed the project's floor with the demo fleet; returns the manifest (window, counts,
    regions catalogue, incident labels, ``complete``). ``db`` is an SQLAlchemy engine (or a
    callable giving a transaction context).

    RESUMABLE AND NEVER EMPTY. Points are upserted per (region, service), one transaction each,
    and a checkpoint per service records what is written, so a load cut short (a lease lost, a
    worker gone, ``deadline`` reached) continues where it stopped on the next call with the same
    fleet, at the same ``end``. Nothing is wiped first: the previous demo stays readable while
    the new one is written over it, and only once every (region, service) is in are the stale
    parts removed (points outside the new window, series of regions or services no longer in
    the fleet). ``deadline`` (time.monotonic()) stops after the (region, service) in hand and
    returns ``complete: False``."""
    import time as _time

    from sqlalchemy import text as sql

    from ...services import monitoring as mon

    if not 1 <= int(weeks) <= MAX_WEEKS:
        raise ValueError(f"weeks must be 1..{MAX_WEEKS}, not {weeks}")
    connect = _connect_of(db)
    p = fleet.plan(end, weeks=weeks, regions=regions, services=services)
    svc_rows: dict[str, dict[str, Any]] = {}
    with connect() as c:
        for s_ in p.services:
            svc_rows[s_] = mon.find_or_create_service(c, project_id, s_, DEMO_ENVIRONMENT,
                                                      actor=actor)
            _flag_demo_service(c, svc_rows[s_]["id"])
        marks = _checkpoints(c, [r["id"] for r in svc_rows.values()])
    sig = _signature(p)
    if end is None:
        # A load under way for the same fleet keeps its window (its points are already there).
        pending = [m for m in marks.values() if m.get("sig") == sig and m.get("end")]
        if pending:
            p = fleet.plan(int(pending[0]["end"]), weeks=weeks, regions=regions,
                           services=services)
    done: dict[str, set[str]] = {}
    for s_, row in svc_rows.items():
        m = marks.get(row["id"]) or {}
        done[s_] = set(m.get("done") or []) if (m.get("sig") == sig
                                               and int(m.get("end") or 0) == p.end) else set()
    totals = {"series": 0, "points": 0}
    now = datetime.fromtimestamp(p.end, tz=timezone.utc)
    stamps = {int(x): datetime.fromtimestamp(int(x), tz=timezone.utc) for x in p.grid()}
    combos = [(r, s_) for r in p.regions for s_ in p.services]
    left = [(r, s_) for r, s_ in combos if r not in done[s_]]
    resumed = len(combos) - len(left)
    for region, service in left:
        if deadline is not None and _time.monotonic() > deadline:
            return {"project_id": project_id, "complete": False, "start": p.start, "end": p.end,
                    "written": len(combos) - len(left), "of": len(combos), "resumed": resumed,
                    **totals}
        svc = svc_rows[service]
        points = []
        for raw in fleet.generate(p, region, service):
            # stamp() strips the demo label from every sender; only this loader adds it back.
            labels = {**mon.stamp({**raw.labels, "__name__": raw.name}, project_id=project_id,
                                  svc=svc), DEMO_LABEL: "1"}
            ok = ~np.isnan(raw.v)
            for ts, v in zip(raw.t[ok].tolist(), raw.v[ok].tolist()):
                points.append((labels, stamps[ts], float(v)))
        with connect() as c:
            got = mon.write_points(c, project_id, svc, points, now=now)
            done[service].add(region)
            _save_checkpoint(c, svc["id"], {"sig": sig, "end": p.end,
                                            "done": sorted(done[service])})
        totals["series"] += got["series"]
        totals["points"] += got["points"]
        left = [x for x in left if x != (region, service)]
        if progress:
            progress(f"{region}/{service}: {got['points']:,} points")
    # Every (region, service) is in: remove what the new demo no longer has, then close the load.
    lo = datetime.fromtimestamp(p.start, tz=timezone.utc)
    with connect() as c:
        c.execute(sql(
            "DELETE FROM metric_points mp USING metric_series s, monitored_services m "
            "WHERE mp.series_id = s.id AND m.id = s.service_id AND s.project_id = :p "
            "AND m.project_id = :p AND s.labels ? 'vigil_demo' "
            "AND m.onboarding->>'vigil_demo' = 'true' AND (mp.t < :lo OR mp.t > :hi)"),
            {"p": project_id, "lo": lo, "hi": now})
        removed = len(c.execute(sql(
            "DELETE FROM metric_series s USING monitored_services m WHERE m.id = s.service_id "
            "AND s.project_id = :p AND m.project_id = :p AND s.labels ? 'vigil_demo' "
            "AND m.onboarding->>'vigil_demo' = 'true' AND (NOT (s.labels->>'region' = ANY(:r)) "
            "OR NOT (m.name = ANY(:sv)) OR NOT EXISTS (SELECT 1 FROM metric_points x "
            "WHERE x.series_id = s.id)) RETURNING s.id"),
            {"p": project_id, "r": list(p.regions), "sv": list(p.services)}).all())
        for row in svc_rows.values():
            _save_checkpoint(c, row["id"], None)
        written = c.execute(sql(
            "SELECT count(*), COALESCE(sum((SELECT count(*) FROM metric_points x "
            "WHERE x.series_id = s.id)), 0) FROM metric_series s JOIN monitored_services m "
            "ON m.id = s.service_id WHERE s.project_id = :p AND s.labels ? 'vigil_demo' "
            "AND m.onboarding->>'vigil_demo' = 'true' AND m.name = ANY(:sv) "
            "AND s.labels->>'region' = ANY(:r)"),
            {"p": project_id, "r": list(p.regions), "sv": list(p.services)}).first()
    return {"project_id": project_id, "complete": True, "start": p.start, "end": p.end,
            "step_s": fleet.STEP_S, "weeks": p.weeks, "regions": list(p.regions),
            "services": list(p.services), "environment": DEMO_ENVIRONMENT,
            "removed_series": removed, "resumed": resumed, "written": len(combos),
            "of": len(combos), "series": int(written[0]), "points": int(written[1]),
            "regions_catalogue": [r for r in fleet.regions_catalogue() if r["key"] in p.regions],
            "labels": [lab.as_dict() for lab in p.labels]}


def _flag_demo_service(connection: Any, service_id: str) -> None:
    """Mark a service row as the demo loader's own: the floor's prune spares a demo series only
    on a flagged service (no ingest path writes this key)."""
    from sqlalchemy import text as sql

    connection.execute(sql(
        "UPDATE monitored_services SET onboarding = onboarding || "
        "jsonb_build_object('vigil_demo', true), updated_at = now() WHERE id = :s"),
        {"s": service_id})


def clear_demo(connection: Any, project_id: str) -> int:
    """Delete the project's previous demo series (their points cascade), so a reload with a new
    ``end`` or a smaller fleet leaves no orphans. Only flagged demo services' labelled series."""
    from sqlalchemy import text as sql

    gone = connection.execute(sql(
        "DELETE FROM metric_series s USING monitored_services m WHERE m.id = s.service_id "
        " AND s.project_id = :p AND m.project_id = :p AND s.labels ? 'vigil_demo' "
        " AND m.onboarding->>'vigil_demo' = 'true' RETURNING s.id"), {"p": project_id}).all()
    return len(gone)


def loaded_end(db: Any, project_id: str) -> Optional[int]:
    """The ``end`` the demo was loaded with (its newest sample), or None."""
    from sqlalchemy import text as sql

    if db is None or not project_id:
        return None
    with _connect_of(db)() as c:
        t = c.execute(sql("SELECT max(s.last_at) FROM metric_series s JOIN monitored_services m "
                          " ON m.id = s.service_id WHERE s.project_id = :p "
                          " AND s.labels->>'vigil_demo' = '1' "
                          " AND m.onboarding->>'vigil_demo' = 'true'"), {"p": project_id}).scalar()
    return int(t.timestamp()) if t else None


def export_labels(end: int, path: Optional[str] = None, **plan_kw: Any) -> dict[str, Any]:
    """The labels document S2's replay harness scores against (``vigil_demo_labels.v1``)."""
    p = fleet.plan(end, **plan_kw)
    doc = {"schema": "vigil_demo_labels.v1", "start": p.start, "end": p.end,
           "step_s": fleet.STEP_S, "regions": list(p.regions), "services": list(p.services),
           "dashboard_uid": demo_dashboard().get("uid"),
           "labels": [lab.as_dict() for lab in p.labels],
           "secondary": [lab.as_dict() for lab in fleet.secondary_labels(p.labels)]}
    if path:
        Path(path).write_text(json.dumps(doc, indent=2) + "\n")
    return doc


def demo_source(db: Any, project_id: str):
    """The floor source the demo is read through (5-minute samples: $__rate_interval = 20m)."""
    from ..sources.floor import BossFloorSource

    return BossFloorSource(_connect_of(db), project_id, name="boss-demo",
                           scrape_interval_s=fleet.STEP_S)
