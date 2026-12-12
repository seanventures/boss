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


def load_demo(db: Any, project_id: str, *, end: Optional[int] = None, weeks: int = 5,
              regions: Optional[tuple[str, ...]] = None, services: Optional[tuple[str, ...]] = None,
              actor: str = "vigil-demo", progress: Optional[Callable[[str], None]] = None
              ) -> dict[str, Any]:
    """Seed the project's floor with the demo fleet; returns the manifest (window, counts,
    regions catalogue, incident labels). ``db`` is an SQLAlchemy engine (or a callable giving
    a transaction context). One transaction per (region, service), so a long load commits as
    it goes and a re-run overwrites the same points (idempotent for the same ``end``)."""
    from ...services import monitoring as mon

    if not 1 <= int(weeks) <= MAX_WEEKS:
        raise ValueError(f"weeks must be 1..{MAX_WEEKS}, not {weeks}")
    connect = _connect_of(db)
    p = fleet.plan(end, weeks=weeks, regions=regions, services=services)
    svc_rows: dict[str, dict[str, Any]] = {}
    with connect() as c:
        removed = clear_demo(c, project_id)
        for s in p.services:
            svc_rows[s] = mon.find_or_create_service(c, project_id, s, DEMO_ENVIRONMENT, actor=actor)
            _flag_demo_service(c, svc_rows[s]["id"])
    totals = {"series": 0, "points": 0}
    now = datetime.fromtimestamp(p.end, tz=timezone.utc)
    stamps = {int(x): datetime.fromtimestamp(int(x), tz=timezone.utc) for x in p.grid()}
    for region, service, raws in fleet.iter_fleet(p):
        svc = svc_rows[service]
        points = []
        for raw in raws:
            # stamp() strips the demo label from every sender; only this loader adds it back.
            labels = {**mon.stamp({**raw.labels, "__name__": raw.name}, project_id=project_id,
                                  svc=svc), DEMO_LABEL: "1"}
            ok = ~np.isnan(raw.v)
            for ts, v in zip(raw.t[ok].tolist(), raw.v[ok].tolist()):
                points.append((labels, stamps[ts], float(v)))
        with connect() as c:
            got = mon.write_points(c, project_id, svc, points, now=now)
        totals["series"] += got["series"]
        totals["points"] += got["points"]
        if progress:
            progress(f"{region}/{service}: {got['points']:,} points")
    return {"project_id": project_id, "start": p.start, "end": p.end, "step_s": fleet.STEP_S,
            "weeks": p.weeks, "regions": list(p.regions), "services": list(p.services),
            "environment": DEMO_ENVIRONMENT, "removed_series": removed, **totals,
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
