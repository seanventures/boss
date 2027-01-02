"""THE COMMAND CENTER IN ONE ROUND TRIP (console perf audit 2027-01-01, finding 8).

The Command Center made 133-142 browser reads in its first 20 s on the laptop install: the view
(GET /v1/command-center/view) beside one poll per panel — the Factory's apps, the agents-at-work
strip (ambient work items), the environment blockers and admission control's machine reading —
each on its own cadence, each queuing behind the others in the API's worker. This composes them
into the view's answer, on request (`include=`), so the page polls ONE endpoint:

  * each part is read on its own connection, all at once (a thread each): the answer takes as
    long as its slowest part, not the sum of them;
  * a part that fails is `null` (the panel says so), never the whole page;
  * the composed answer is kept in Postgres (`read_cache`) for READ_CACHE_SECONDS and is
    invalidated the moment the project writes an event (its newest event is part of the key),
    so N tabs, the server's first paint and the poll share one computation. Nothing is kept in
    process memory: any API instance reads what another computed (stateless API rule).

Sections and the permission each needs are declared in apps/api/app/routers/identity_access.py
(COMPOSITE_SECTIONS["/v1/command-center/view"]); a section the caller cannot read on its own is
withheld there, exactly as the view's own sections are.
"""
from __future__ import annotations

import hashlib
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable, Mapping, Optional

from sqlalchemy import text

log = logging.getLogger("boss.command_center_page")

#: The parts a caller may ask for beside the view, and the key each answers under.
SECTIONS: dict[str, str] = {
    "apps": "apps",                          # GET /v1/factory/apps
    "ambient": "ambient",                    # GET /v1/ambient/work-items?filter=all&limit=50
    "blockers": "environment_blockers",      # GET /v1/projects/{id}/environment-blockers
    "resources": "resources",                # GET /v1/system/resources
}

#: How long a composed answer is reused when nothing in the project changed. The page polls
#: every 10 s; a shared answer this young is what several tabs and the first paint see.
READ_CACHE_SECONDS = 5.0

#: A kept answer unasked for this long is dropped by the project's next write.
PRUNE_AFTER_SECONDS = 3600.0

#: The agents-at-work strip's read (app/command-center/agents-at-work.tsx).
AMBIENT_LIMIT = 50


def wanted(include: Optional[str]) -> list[str]:
    """`include=apps,ambient` → the known sections, in a stable order; unknown names ignored."""
    asked = {p.strip() for p in str(include or "").split(",") if p.strip()}
    return [name for name in SECTIONS if name in asked]


# ── the parts ────────────────────────────────────────────────────────────────────────────────


def _apps(connection: Any, project_id: str, viewer: Optional[str]) -> Any:
    from . import factory_view

    return factory_view.apps(connection, project_id, viewer=viewer)


def _ambient(connection: Any, project_id: str, viewer: Optional[str]) -> Any:
    from .ambient import read_model

    return read_model.list_view(connection, project_id, filter_="all", limit=AMBIENT_LIMIT)


def _blockers(connection: Any, project_id: str, viewer: Optional[str]) -> Any:
    from .environment_blockers import banners

    return banners(connection)


def _resources(connection: Any, project_id: str, viewer: Optional[str]) -> Any:
    from . import memory_pressure

    return memory_pressure.report(connection)


READERS: dict[str, Callable[[Any, str, Optional[str]], Any]] = {
    "apps": _apps, "ambient": _ambient, "blockers": _blockers, "resources": _resources,
}


def _jsonable(value: Any) -> Any:
    """Plain JSON (datetimes as ISO strings), as the endpoint would have sent it."""
    return json.loads(json.dumps(value, default=_default))


def _default(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if hasattr(value, "isoformat"):
        return value.isoformat()
    if isinstance(value, (set, frozenset, tuple)):
        return list(value)
    return str(value)


def _read(engine: Any, name: str, fn: Callable[[Any], Any]) -> Any:
    """One part on its own connection and transaction; a failure is None, never the page."""
    try:
        with engine.begin() as connection:
            return fn(connection)
    except Exception:  # noqa: BLE001 — one panel's failure is that panel's, not the page's
        log.warning("could not read the command center's %s", name, exc_info=True)
        return None


def compose(engine: Any, view_fn: Callable[[Any], dict[str, Any]], project_id: str,
            sections: Iterable[str], *, viewer: Optional[str] = None) -> dict[str, Any]:
    """The view (`view_fn(connection)`) and each asked section, read at the same time, each on
    its own connection. The view's failure raises (the endpoint's error, as before)."""
    names = [n for n in sections if n in READERS]
    if not names:
        with engine.begin() as connection:
            return view_fn(connection)
    with ThreadPoolExecutor(max_workers=len(names) + 1,
                            thread_name_prefix="cc-page") as pool:
        parts = {n: pool.submit(_read, engine, n,
                                lambda c, fn=READERS[n]: fn(c, project_id, viewer))
                 for n in names}

        def _view() -> dict[str, Any]:
            with engine.begin() as connection:
                return view_fn(connection)

        view_future = pool.submit(_view)
        body = dict(view_future.result())
        for n, future in parts.items():
            body[SECTIONS[n]] = _jsonable(future.result()) if future.result() is not None else None
    body["etag"] = etag_with(body, names)
    return body


# ── the ETag over the view and its parts ────────────────────────────────────────────────────


def _resources_material(r: Any) -> Any:
    """What the header chip draws changing (level, the reasons, memory to the nearest 5%), never
    the live byte counts: those move on every read and would make every poll a 200."""
    if not isinstance(r, Mapping):
        return None
    machine = r.get("machine") if isinstance(r.get("machine"), Mapping) else {}
    total, avail = machine.get("MemTotal"), machine.get("MemAvailable")
    pct = round(100 * (1 - float(avail) / float(total)) / 5) * 5 \
        if isinstance(total, (int, float)) and total and isinstance(avail, (int, float)) else None
    adm = r.get("admission") if isinstance(r.get("admission"), Mapping) else {}
    return [r.get("level"), r.get("reasons"), adm.get("level"), pct, r.get("work")]


def etag_with(body: Mapping[str, Any], names: Iterable[str]) -> str:
    """The view's own ETag (its material excludes the clock) folded with each part's."""
    material: list[Any] = [body.get("etag")]
    for n in names:
        part = body.get(SECTIONS[n])
        if n == "resources":
            material.append(_resources_material(part))
        elif isinstance(part, Mapping) and part.get("etag"):
            material.append(part.get("etag"))
        else:
            material.append(part)
    if len(material) == 1:
        return str(body.get("etag") or "")
    digest = hashlib.sha256(json.dumps(material, sort_keys=True, default=str).encode())
    return f'"ccp-{digest.hexdigest()[:24]}"'


# ── the shared, short-lived answer (Postgres, never process memory) ─────────────────────────


def watermark(connection: Any, project_id: str) -> str:
    """The project's newest event: any write that emits one invalidates the kept answer."""
    row = connection.execute(text(
        "SELECT max(created_at) FROM events WHERE project_id = :p"), {"p": project_id}).first()
    return row[0].isoformat() if row and row[0] is not None else ""


def cache_key(project_id: str, tz: str, viewer: Optional[str], sections: Iterable[str]) -> str:
    return "cc-view|" + "|".join([project_id, tz, viewer or "", ",".join(sections)])


def cached(engine: Any, key: str, project_id: str, compute: Callable[[], dict[str, Any]], *,
           ttl: float = READ_CACHE_SECONDS, now: Optional[datetime] = None
           ) -> tuple[dict[str, Any], bool]:
    """(`compute()`'s answer, False), or (the one any instance kept under `key` less than `ttl`
    seconds ago while the project's newest event is unchanged, True). A cache that cannot be
    read or written (an older schema) is skipped: the answer is computed, never refused."""
    now = now or datetime.now(timezone.utc)
    mark = ""
    try:
        with engine.begin() as connection:
            mark = watermark(connection, project_id)
            row = connection.execute(text(
                "SELECT body FROM read_cache WHERE cache_key = :k AND watermark = :w "
                "AND computed_at > :since"),
                {"k": key, "w": mark, "since": now - timedelta(seconds=ttl)}).first()
            if row is not None:
                body = row[0] if isinstance(row[0], dict) else json.loads(row[0])
                return body, True
    except Exception:  # noqa: BLE001
        log.warning("read_cache unreadable; computing", exc_info=True)
    body = compute()
    try:
        with engine.begin() as connection:
            connection.execute(text(
                "INSERT INTO read_cache (cache_key, project_id, watermark, body, computed_at) "
                "VALUES (:k, :p, :w, CAST(:b AS jsonb), :at) "
                "ON CONFLICT (cache_key) DO UPDATE SET watermark = EXCLUDED.watermark, "
                "body = EXCLUDED.body, computed_at = EXCLUDED.computed_at "
                "WHERE read_cache.computed_at <= EXCLUDED.computed_at"),
                {"k": key, "p": project_id, "w": mark,
                 "b": json.dumps(body, default=_default), "at": now})
            # Kept answers nobody asked for in an hour go with the next write for the project
            # (zones and viewers are few; no housekeeping loop needed).
            connection.execute(text(
                "DELETE FROM read_cache WHERE project_id = :p AND computed_at < :old"),
                {"p": project_id, "old": now - timedelta(seconds=PRUNE_AFTER_SECONDS)})
    except Exception:  # noqa: BLE001
        log.warning("read_cache unwritable; answer not kept", exc_info=True)
    return body, False


__all__ = ["READ_CACHE_SECONDS", "SECTIONS", "cache_key", "cached", "compose", "etag_with",
           "wanted", "watermark"]
