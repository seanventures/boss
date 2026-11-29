"""Realtime event push with per-event authorization (BOSSAPP-835).

The console polled for everything (apps/web/lib/console-refresh.ts); events were stored and never
pushed. This is the push.

    events INSERT ──trigger──► pg_notify('boss_events', {id, project_id, event_type, ...})
                                  │  (delivered at COMMIT: a rolled-back event is never announced)
                                  ▼
    PgListener (one thread per API process, LISTEN boss_events, reconnects; a reconnect tells
                every subscriber to resync, since notifications in the gap are lost)
                                  │
                                  ▼
    Hub.publish ──interest pre-filter──► Subscription (bounded queue; overflow -> one RESYNC)
                                  │
                                  ▼
    stream(): read the ROW, check THIS VIEWER may see it (Viewer.allowed: the PDP's effective
              permissions at the event's project, for the permission the event's kind needs),
              only then write `id: / data:` to that connection.

THE AUTHORIZATION IS PER EVENT, NOT PER CONNECTION. The route's own declaration checks the viewer
may read activity where they asked (a project, or the org); every event is then checked again
against the viewer's permissions at ITS project, for ITS kind (`permission_for`: decisions need
decision:read, identity/audit events audit:read, secret events secret:read_metadata, chat
integration:read, everything else activity:read). An event the viewer may not see never reaches
their stream — not its id, not its kind. Permissions are cached per connection for a few seconds
(and the PDP's own cache is keyed by the identity epoch, so a revoked binding takes effect within
that window).

LAST-EVENT-ID REPLAY. A client reconnecting with `Last-Event-ID` gets the durable events after
that one, in (created_at, id) order, through the same filters and authorization, before anything
live. The subscription is opened BEFORE the replay query, so nothing committed during the replay is
lost (duplicates are dropped by id). An unknown anchor, or more than REPLAY_MAX behind, is a RESYNC:
the client refetches what it shows. Ordering is by insert time; an event inserted earlier but
committed later than the anchor can be missed by a replay — the console treats events as
invalidations (idempotent), and polling stays on as the fallback.

LIVE SOURCES (BOSSAPP-1510). The same channel also announces rows that are not events, each with
a `source` the stream reads its row by: `turn` (an agent_turns row: the transcript and its tool
calls), `step` (a workflow step's state changed: read from the workflow advancer's own
`boss_workflow_wake` note, which this listener also hears, so a change is announced once),
`meeting` (a panel's phase or state changed) and `output` (a step's output chunk,
workflow_step_output_chunks, BOSSAPP-1541). A connection gets them only
when it asks (`?sources=`), so an events-only stream and every callback listener are untouched.
They come WITH THEIR PAYLOAD, built by the same projection the polling read uses (the tool log's
clipped, credential-redacted argument and output; a step's state; a meeting's phase), bounded in
size, and authorized per row exactly as that read is: a transcript needs code_task:read (or
workflow_run:read / meeting:read for a step's or a seat's agent), a step's state
workflow_run:read, a step's output workflow:read (as GET .../output), a meeting meeting:read, each
at the row's own project. The high-volume ones
(`turn`, `output`) are only streamed for named runs (`?run_id=`), never project-wide; step and
meeting state is small and comes for the whole project (or org) the stream is for.

A live stream's SSE id is a cursor over its replayable sources (`c1:<event>|<turn>|<output>`):
Last-Event-ID resumes each from where it was. State sources (`step`, `meeting`) are not
replayed — the client refetches what it shows on `event: ready`, which every stream sends once
it is subscribed and caught up.
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass
from datetime import datetime
from typing import Any, AsyncIterator, Callable, Optional

from ..ports import sql

log = logging.getLogger(__name__)

CHANNEL = "boss_events"
QUEUE_MAX = 500
REPLAY_MAX = 1000
HEARTBEAT_SECONDS = 15.0
AUTHZ_CACHE_SECONDS = 10.0
#: A sentinel queued instead of events the client must refetch (overflow, listener gap).
RESYNC = {"__resync__": True}

#: Where a notification's row lives. `event` is the default and the only source a stream gets
#: unless it asks for more (module doc, LIVE SOURCES).
SOURCES = ("event", "turn", "step", "meeting", "output")
#: Streamed only for named runs: a transcript or an output stream is never project-wide.
RUN_SCOPED = frozenset({"turn", "output"})
#: A log a client resumes (Last-Event-ID); the others are state, refetched on `ready`.
REPLAYABLE = ("event", "turn", "output")
MAX_RUNS = 8
#: A live payload's text, at most (a tool result, a completion, an output chunk).
LIVE_TEXT_CHARS = 2_000
#: An event's `data`, at most, serialized. Larger is sent as its small fields and `_clipped`.
EVENT_DATA_MAX_BYTES = 16_000


def _csv(raw: Optional[str], limit: int) -> tuple[str, ...]:
    return tuple(sorted({v.strip() for v in (raw or "").split(",") if v.strip()}))[:limit]


def permission_for(event_type: str, entity_type: str = "") -> str:
    """The catalogue permission a viewer needs to see one event of this kind."""
    et = event_type or ""
    if et.startswith(("identity.", "audit.", "auth.", "security.")):
        return "audit:read"
    if et.startswith("secret.") or entity_type == "secret_ref":
        return "secret:read_metadata"
    if et.startswith("decision.") or entity_type == "decision":
        return "decision:read"
    if et.startswith("chat."):
        return "integration:read"
    return "activity:read"


@dataclass(frozen=True)
class Interest:
    """What a connection asked for: event kinds (exact, or a prefix ending in '.' or '*') and
    projects. Empty means everything the viewer may see."""
    kinds: tuple[str, ...] = ()
    project_ids: frozenset[str] = frozenset()
    #: Which rows (module doc, LIVE SOURCES). Events only unless asked.
    sources: frozenset[str] = frozenset({"event"})
    #: The runs a RUN_SCOPED source (turn, output) is streamed for; required for those.
    run_ids: frozenset[str] = frozenset()

    @classmethod
    def parse(cls, kinds: Optional[str], project_id: Optional[str],
              sources: Optional[str] = None, run_ids: Optional[str] = None) -> "Interest":
        ks = _csv(kinds, 50)
        src = frozenset(s for s in _csv(sources, len(SOURCES)) if s in SOURCES) or {"event"}
        return cls(ks, frozenset({project_id}) if project_id else frozenset(),
                   frozenset(src), frozenset(_csv(run_ids, MAX_RUNS)))

    @property
    def live(self) -> bool:
        """Asked for anything but events: the SSE id is a cursor (module doc)."""
        return self.sources != {"event"}

    def _kind_ok(self, event_type: str) -> bool:
        if not self.kinds:
            return True
        for k in self.kinds:
            if k.endswith("*"):
                if event_type.startswith(k[:-1]):
                    return True
            elif k.endswith("."):
                if event_type.startswith(k):
                    return True
            elif event_type == k or event_type.startswith(k + "."):
                return True
        return False

    def matches(self, note: dict) -> bool:
        source = str(note.get("source") or "event")
        if source not in self.sources:
            return False
        if self.project_ids and str(note.get("project_id") or "") not in self.project_ids:
            return False
        # A transcript or an output stream only for the runs named; state (a step's, a
        # meeting's) is small and project-wide, so one connection serves a runs list and an open
        # build at once (the client keeps the rows it shows).
        if source in RUN_SCOPED and str(note.get("run_id") or "") not in self.run_ids:
            return False
        return self._kind_ok(str(note.get("event_type") or ""))

    def sql_filter(self) -> tuple[str, dict]:
        clauses, params = [], {}
        if self.project_ids:
            clauses.append("project_id = ANY(:pids)")
            params["pids"] = sorted(self.project_ids)
        if self.kinds:
            exact = [k for k in self.kinds if not k.endswith(("*", "."))]
            prefixes = [(k[:-1] if k.endswith("*") else k) + "%" for k in self.kinds
                        if k.endswith(("*", "."))]
            prefixes += [k + ".%" for k in exact]
            parts = []
            if exact:
                parts.append("event_type = ANY(:exact)")
                params["exact"] = exact
            if prefixes:
                parts.append("event_type LIKE ANY(:prefixes)")
                params["prefixes"] = prefixes
            clauses.append("(" + " OR ".join(parts) + ")")
        return (" AND " + " AND ".join(clauses)) if clauses else "", params


# --------------------------------------------------------------------------------------------- #
# Viewers: who is reading, and may they see this event
# --------------------------------------------------------------------------------------------- #
_VIEWER_CACHE_MAX = 2_048


class _Cached:
    """Bounded per-connection TTL/LRU cache (BOSSAPP-1506)."""

    def __init__(self, ttl: float, clock: Callable[[], float], max_entries: int = _VIEWER_CACHE_MAX):
        self.ttl, self.clock = ttl, clock
        self.max_entries = max(1, int(max_entries))
        self.data: "OrderedDict[Any, tuple[float, Any]]" = OrderedDict()

    def get(self, key: Any, compute: Callable[[], Any]) -> Any:
        now = self.clock()
        hit = self.data.get(key)
        if hit is not None and now - hit[0] < self.ttl:
            self.data.move_to_end(key)
            return hit[1]
        value = compute()
        if len(self.data) >= self.max_entries:
            expired = [k for k, (ts, _) in self.data.items() if now - ts >= self.ttl]
            for k in expired:
                self.data.pop(k, None)
            while len(self.data) >= self.max_entries:
                self.data.popitem(last=False)
        self.data[key] = (now, value)
        self.data.move_to_end(key)
        return value


class IdentityViewer:
    """A verified principal: the PDP's effective permissions at each event's project."""

    def __init__(self, ctx: Any, engine: Any, *, ttl: float = AUTHZ_CACHE_SECONDS,
                 clock: Callable[[], float] = time.monotonic):
        self.ctx, self.engine = ctx, engine
        self._cache = _Cached(ttl, clock)

    def _held(self, project_id: str) -> frozenset[str]:
        from ..identity import authz
        from ..identity.scope import ResolvedScope

        org = self.ctx.principal.org_id
        try:
            with self.engine.connect() as conn:
                return authz.effective_permissions(
                    self.ctx, ResolvedScope.in_project(org, project_id), db=conn).permissions
        except Exception:  # noqa: BLE001 — cannot tell: nothing is shown
            log.warning("event stream authz failed for %s", project_id, exc_info=True)
            return frozenset()

    def allowed(self, project_id: str, permission: str) -> bool:
        if not project_id:
            return False
        return permission in self._cache.get(project_id, lambda: self._held(project_id))


class LegacyViewer:
    """No identity context (shadow/off with legacy keys): the members rule require_project_reader
    applies per event's project. Transport auth off (local development) sees everything, exactly
    as every other read does there."""

    def __init__(self, principal: Optional[str], transport_authenticated: bool, engine: Any, *,
                 ttl: float = AUTHZ_CACHE_SECONDS, clock: Callable[[], float] = time.monotonic,
                 settings: Any = None, enforced: bool = False):
        self.principal, self.transport, self.engine = principal, transport_authenticated, engine
        self.settings, self.enforced = settings, enforced
        self._cache = _Cached(ttl, clock)

    def _member(self, project_id: str) -> bool:
        from ..config import get_settings
        from .members import MemberDirectoryService

        if self.enforced:
            # Under enforce only the PDP decides (IdentityViewer); a request with no identity
            # context there sees nothing, never the legacy members table's answer.
            return False
        try:
            with self.engine.connect() as conn:
                MemberDirectoryService(self.settings or get_settings()).require_member(
                    conn, project_id, self.principal)
            return True
        except Exception:  # noqa: BLE001 — not a member, or cannot tell: not shown
            return False

    def allowed(self, project_id: str, permission: str) -> bool:
        if not project_id or self.enforced:
            return False
        if not self.transport:
            return True
        if not self.principal:
            return False
        return self._cache.get(project_id, lambda: self._member(project_id))


# --------------------------------------------------------------------------------------------- #
# The hub and its subscriptions
# --------------------------------------------------------------------------------------------- #
class Subscription:
    """One connection's bounded queue. Fed from the listener thread through its loop; on overflow
    the queue is replaced by ONE resync marker (the client refetches), never grown."""

    def __init__(self, interest: Interest, loop: Optional[asyncio.AbstractEventLoop],
                 maxlen: int = QUEUE_MAX):
        self.interest, self.loop, self.maxlen = interest, loop, maxlen
        self.items: deque = deque()
        self.overflowed = 0
        self._wake = asyncio.Event() if loop is not None else None
        self._lock = threading.Lock()

    def offer(self, note: dict) -> None:
        if self.loop is not None:
            try:
                self.loop.call_soon_threadsafe(self._put, note)
            except RuntimeError:   # the loop closed: the connection is gone
                pass
        else:
            self._put(note)

    def _put(self, note: dict) -> None:
        with self._lock:
            if note is RESYNC:
                self.items.clear()
                self.items.append(RESYNC)
            elif len(self.items) >= self.maxlen:
                self.overflowed += 1
                self.items.clear()
                self.items.append(RESYNC)
            else:
                self.items.append(note)
        if self._wake is not None:
            self._wake.set()

    def pop(self) -> Optional[dict]:
        with self._lock:
            return self.items.popleft() if self.items else None

    def close(self) -> None:
        """Release any buffered items immediately when a subscriber disconnects (BOSSAPP-1506)."""
        with self._lock:
            self.items.clear()
        if self._wake is not None:
            self._wake.set()

    async def next(self, timeout: float) -> Optional[dict]:
        item = self.pop()
        if item is not None:
            return item
        assert self._wake is not None
        self._wake.clear()
        item = self.pop()
        if item is not None:
            return item
        try:
            await asyncio.wait_for(self._wake.wait(), timeout)
        except asyncio.TimeoutError:
            return None
        return self.pop()


class CallbackSubscription:
    """A subscriber that is a function, not a connection: called on the listener thread for
    each matching notification (or RESYNC). It must be quick and never raise (P8a: the run
    plane's host waiters, run_plane._HostWaiters)."""

    def __init__(self, interest: Interest, callback: Callable[[dict], None]):
        self.interest, self.callback = interest, callback

    def offer(self, note: dict) -> None:
        try:
            self.callback(note)
        except Exception:  # noqa: BLE001 — one subscriber never breaks the hub
            log.debug("event callback failed", exc_info=True)


class Hub:
    def __init__(self) -> None:
        self._subs: set[Subscription] = set()
        self._lock = threading.Lock()

    def subscribe(self, interest: Interest, loop: Optional[asyncio.AbstractEventLoop] = None,
                  maxlen: int = QUEUE_MAX) -> Subscription:
        sub = Subscription(interest, loop, maxlen)
        with self._lock:
            self._subs.add(sub)
        return sub

    def listen(self, interest: Interest, callback: Callable[[dict], None]) -> Any:
        sub = CallbackSubscription(interest, callback)
        with self._lock:
            self._subs.add(sub)  # type: ignore[arg-type]
        return sub

    def unsubscribe(self, sub: Subscription) -> None:
        with self._lock:
            self._subs.discard(sub)

    def count(self) -> int:
        with self._lock:
            return len(self._subs)

    def publish(self, note: dict) -> None:
        with self._lock:
            subs = list(self._subs)
        for sub in subs:
            if sub.interest.matches(note):
                sub.offer(note)

    def resync_all(self) -> None:
        with self._lock:
            subs = list(self._subs)
        for sub in subs:
            sub.offer(RESYNC)


class PgListener(threading.Thread):
    """LISTEN boss_events on its own autocommit connection; publish each notification. A dropped
    connection is reopened with backoff, and every subscriber is told to resync (notifications
    sent while it was down are gone)."""

    def __init__(self, dsn: str, hub: Hub, *, channel: str = CHANNEL, poll: float = 1.0):
        super().__init__(name="boss-event-listener", daemon=True)
        self.dsn, self.hub, self.channel, self.poll = dsn, hub, channel, poll
        self.ready = threading.Event()
        self._stop = threading.Event()

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:
        import psycopg

        backoff = 1.0
        first = True
        while not self._stop.is_set():
            try:
                with psycopg.connect(self.dsn, autocommit=True) as conn:
                    conn.execute(f"LISTEN {self.channel}")
                    if self.channel == CHANNEL:
                        conn.execute(f"LISTEN {WAKE_CHANNEL}")
                    if not first:
                        self.hub.resync_all()
                    first = False
                    backoff = 1.0
                    self.ready.set()
                    while not self._stop.is_set():
                        for n in conn.notifies(timeout=self.poll, stop_after=None):
                            try:
                                note = json.loads(n.payload)
                            except ValueError:
                                continue
                            # Only the event hub's listener reads a wake note as step state; a
                            # listener OF the wake channel (the workflow advancer's) gets it as is.
                            if (isinstance(note, dict) and self.channel == CHANNEL
                                    and n.channel == WAKE_CHANNEL):
                                note = step_note(note)
                            if isinstance(note, dict):
                                self.hub.publish(note)
                            if self._stop.is_set():
                                break
            except Exception:  # noqa: BLE001 — reconnect; never take the API down
                log.warning("event listener lost its connection; reconnecting", exc_info=True)
                self.ready.clear()
                self._stop.wait(backoff)
                backoff = min(backoff * 2, 30.0)


#: A step's state change is announced once, for the workflow advancer (BOSSAPP-1508,
#: db/schema.sql boss_workflow_wake_step); the listener reads it here too, as the `step` source.
WAKE_CHANNEL = "boss_workflow_wake"


def step_note(wake: dict) -> Optional[dict]:
    """A `boss_workflow_wake` note of a step, as the stream's `step` notification; None for a
    run's or an awaited thing's wake (those are not step state)."""
    step = wake.get("step")
    if not step or not wake.get("status"):
        return None
    return {"source": "step", "id": f"step:{step}:{wake['status']}:{wake.get('attempt') or 0}",
            "row_id": step, "project_id": wake.get("project_id"),
            "event_type": "workflow.step_state", "run_id": wake.get("run")}


_HUB: Optional[Hub] = None
_LISTENER: Optional[PgListener] = None
_HUB_LOCK = threading.Lock()


def libpq_dsn(engine: Any) -> str:
    url = engine.url.set(drivername="postgresql")
    return url.render_as_string(hide_password=False)


def get_hub(engine: Any) -> Hub:
    """The process's hub, its listener started on first use."""
    global _HUB, _LISTENER
    with _HUB_LOCK:
        if _HUB is None:
            _HUB = Hub()
        if _LISTENER is None or not _LISTENER.is_alive():
            _LISTENER = PgListener(libpq_dsn(engine), _HUB)
            _LISTENER.start()
        return _HUB


# --------------------------------------------------------------------------------------------- #
# Reads
# --------------------------------------------------------------------------------------------- #
_COLUMNS = "id, project_id, event_type, actor, entity_type, entity_id, data, created_at"


def _iso(value: Any) -> Any:
    return value.isoformat() if isinstance(value, datetime) else value


def bounded_data(data: dict, max_bytes: int = EVENT_DATA_MAX_BYTES) -> dict:
    """An event's data as the stream sends it: whole when small; otherwise its small scalar
    fields and `_clipped` (a step's whole output does not ride every connection — the client
    reads it from the run when it shows it)."""
    try:
        size = len(json.dumps(data, default=str))
    except (TypeError, ValueError):
        size = max_bytes + 1
    if size <= max_bytes:
        return data
    small = {k: v for k, v in data.items()
             if isinstance(v, (bool, int, float)) or v is None
             or (isinstance(v, str) and len(v) <= 200)}
    return {**small, "_clipped": True, "_bytes": size}


def _row_out(row: Any) -> dict:
    d = dict(row)
    data = d.get("data")
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except ValueError:
            data = {}
    return {"id": d["id"], "project_id": d["project_id"], "event_type": d["event_type"],
            "actor": d["actor"], "entity_type": d["entity_type"], "entity_id": d["entity_id"],
            "data": bounded_data(data) if isinstance(data, dict) else {},
            "created_at": _iso(d.get("created_at"))}


def fetch_event(engine: Any, event_id: str) -> Optional[dict]:
    with engine.connect() as conn:
        row = conn.execute(sql(f"SELECT {_COLUMNS} FROM events WHERE id = :i"),
                           {"i": event_id}).mappings().first()
    return _row_out(row) if row else None


# ── live sources: one row, as its polling read would show it ─────────────────────────────────

def _clip(value: Any, limit: int = LIVE_TEXT_CHARS) -> str:
    from .redaction import redact_secrets

    # REDACT THE WHOLE TEXT, THEN CUT (as the polling read does, build_detail.tool_log): cutting
    # first can leave a credential's prefix at the limit, which no pattern then recognizes.
    raw = redact_secrets(str(value or ""))
    return raw[:limit] + ("…" if len(raw) > limit else "")


_TURN_COLUMNS = ("t.id, t.project_id, t.code_task_run_id, t.act_id, t.stage, t.role_key, "
                 "t.direction, t.tool_name, t.content, t.ok, t.level, t.latency_ms, "
                 "t.turn_index, t.truncated, t.created_at, "
                 "a.code_task_run_id AS act_code_task, a.workflow_run_id AS act_workflow, "
                 "a.meeting_run_id AS act_meeting, a.step_id AS act_step")


def _turn_out(r: Any) -> dict:
    """One agent_turns row as the transcript reads show it: a tool call's one-line argument and
    a tool result's output as the build page's tool log builds them (build_detail: clipped,
    credentials redacted), a completion's text clipped and redacted, never a prompt's body."""
    from .build_detail import ERROR_CHARS, call_arg, exit_code_of, result_text

    d = dict(r)
    direction = str(d.get("direction") or "")
    tool = str(d.get("tool_name") or "") or None
    body: dict[str, Any] = {}
    if direction == "tool_call":
        body["arg"] = call_arg(tool, d.get("content"))
    elif direction == "tool_result":
        out = _clip(result_text(d.get("content")), ERROR_CHARS)
        body["exit_code"] = exit_code_of(out)
        body["output" if d.get("ok") and body["exit_code"] in (None, 0) else "error"] = out
    elif direction == "completion":
        body["text"] = _clip(d.get("content"))
    run = d.get("code_task_run_id") or d.get("act_code_task")
    kind = ("code_task" if run else "workflow_run" if d.get("act_workflow")
            else "meeting_run" if d.get("act_meeting") else "code_task")
    run = run or d.get("act_workflow") or d.get("act_meeting")
    return {"source": "turn", "id": d["id"], "project_id": d["project_id"],
            "event_type": f"agent_turn.{direction}", "entity_type": kind, "entity_id": run,
            "created_at": _iso(d.get("created_at")), "_cursor_at": d.get("created_at"),
            "data": {"run_id": run, "act_id": d.get("act_id"), "step_id": d.get("act_step"),
                     "stage": d.get("stage"), "role_key": d.get("role_key"),
                     "direction": direction, "tool": tool, "ok": d.get("ok"),
                     "level": d.get("level"), "ms": int(d.get("latency_ms") or 0) or None,
                     "turn_index": d.get("turn_index"), "clipped": bool(d.get("truncated")),
                     **body}}


def fetch_turn(engine: Any, turn_id: str) -> Optional[dict]:
    with engine.connect() as conn:
        row = conn.execute(sql(
            f"SELECT {_TURN_COLUMNS} FROM agent_turns t "
            "LEFT JOIN agent_acts a ON a.act_id = t.act_id WHERE t.id = :i"),
            {"i": turn_id}).mappings().first()
    return _turn_out(row) if row else None


def fetch_step(engine: Any, step_run_id: str) -> Optional[dict]:
    with engine.connect() as conn:
        r = conn.execute(sql(
            "SELECT id, project_id, workflow_run_id, step_id, step_kind, iteration, status, "
            "attempt, max_attempts, last_error, started_at, completed_at, updated_at "
            "FROM workflow_step_runs WHERE id = :i"), {"i": step_run_id}).mappings().first()
    if not r:
        return None
    return {"source": "step", "id": f"step:{r['id']}:{r['status']}:{r['attempt']}",
            "project_id": r["project_id"], "event_type": "workflow.step_state",
            "entity_type": "workflow_run", "entity_id": r["workflow_run_id"],
            "created_at": _iso(r["updated_at"]),
            "data": {"run_id": r["workflow_run_id"], "step_run_id": r["id"],
                     "step_id": r["step_id"], "step_kind": r["step_kind"],
                     "iteration": int(r["iteration"] or 0), "status": r["status"],
                     "attempt": int(r["attempt"] or 0), "max_attempts": int(r["max_attempts"] or 0),
                     "started_at": _iso(r["started_at"]), "completed_at": _iso(r["completed_at"]),
                     "last_error": _clip(r["last_error"], 500) if r["last_error"] else None}}


def fetch_meeting(engine: Any, meeting_run_id: str) -> Optional[dict]:
    with engine.connect() as conn:
        r = conn.execute(sql(
            "SELECT id, project_id, status, phase, meeting_id, updated_at FROM meeting_runs "
            "WHERE id = :i"), {"i": meeting_run_id}).mappings().first()
    if not r:
        return None
    at = r["updated_at"]
    stamp = int(at.timestamp() * 1000) if isinstance(at, datetime) else 0
    return {"source": "meeting", "id": f"mtg:{r['id']}:{r['phase']}:{r['status']}:{stamp}",
            "project_id": r["project_id"], "event_type": "meeting.state",
            "entity_type": "meeting_run", "entity_id": r["id"], "created_at": _iso(at),
            "data": {"run_id": r["id"], "status": r["status"], "phase": r["phase"],
                     "meeting_id": r["meeting_id"]}}


_OUTPUT_COLUMNS = ("id, project_id, workflow_run_id, step_id, attempt, seq, stream, content, "
                   "writer_provenance, created_at")


def _output_out(r: Any) -> dict:
    """One workflow_step_output_chunks row (BOSSAPP-1541) as GET .../output shows it, its text
    redacted then clipped."""
    return {"source": "output", "id": str(r["id"]), "project_id": r["project_id"],
            "event_type": "workflow.step_output", "entity_type": "workflow_run",
            "entity_id": r["workflow_run_id"], "created_at": _iso(r["created_at"]),
            "_cursor_at": r["created_at"],
            "data": {"run_id": r["workflow_run_id"], "step_id": r["step_id"],
                     "attempt": int(r["attempt"]), "seq": int(r["seq"]), "stream": r["stream"],
                     "chunk": _clip(r["content"], 8_000), "writer": r["writer_provenance"]}}


def fetch_output(engine: Any, chunk_id: str) -> Optional[dict]:
    with engine.connect() as conn:
        r = conn.execute(sql(f"SELECT {_OUTPUT_COLUMNS} FROM workflow_step_output_chunks "
                             "WHERE id = :i"), {"i": chunk_id}).mappings().first()
    return _output_out(r) if r else None


#: What reads one live row, by source. Every one returns the payload the stream sends.
FETCHERS: dict[str, Callable[[Any, str], Optional[dict]]] = {
    "turn": fetch_turn, "step": fetch_step, "meeting": fetch_meeting, "output": fetch_output}


def permission_for_row(row: dict) -> str:
    """The permission a viewer needs to see this row: the one its polling read declares."""
    source = row.get("source") or "event"
    if source == "event":
        return permission_for(row["event_type"], row.get("entity_type") or "")
    if source == "meeting":
        return "meeting:read"
    if source == "step":
        return "workflow_run:read"
    if source == "output":
        return "workflow:read"          # GET .../output (routers/step_output.py, BOSSAPP-1541)
    kind = row.get("entity_type")
    if kind == "workflow_run":
        return "workflow_run:read"
    if kind == "meeting_run":
        return "meeting:read"
    return "code_task:read"


class RowCache:
    """The rows several connections are about to read (two tabs on one build): one query, not
    one per connection. Bounded and short-lived; authorization is still per viewer per row."""

    def __init__(self, maxlen: int = 512, ttl: float = 10.0,
                 clock: Callable[[], float] = time.monotonic):
        self.maxlen, self.ttl, self.clock = maxlen, ttl, clock
        self._rows: "dict[tuple[str, str], tuple[float, Optional[dict]]]" = {}
        self._lock = threading.Lock()

    def get(self, key: tuple[str, str], load: Callable[[], Optional[dict]]) -> Optional[dict]:
        now = self.clock()
        with self._lock:
            hit = self._rows.get(key)
            if hit is not None and now - hit[0] < self.ttl and hit[1] is not None:
                return hit[1]
        row = load()
        with self._lock:
            self._rows[key] = (now, row)
            while len(self._rows) > self.maxlen:
                self._rows.pop(next(iter(self._rows)))
        return row


_ROWS = RowCache()


def fetch_row(engine: Any, note: dict) -> Optional[dict]:
    """The row a notification names, as the stream sends it."""
    source = str(note.get("source") or "event")
    key = str(note.get("row_id") or note.get("id") or "")
    if not key:
        return None
    if source == "event":
        return fetch_event(engine, key)
    fetch = FETCHERS.get(source)
    if fetch is None:
        return None
    # A state row is read fresh (its id names the change, the row is its latest state).
    if source in ("step", "meeting"):
        return fetch(engine, key)
    return _ROWS.get((source, key), lambda: fetch(engine, key))


# ── the cursor of a live stream ──────────────────────────────────────────────────────────────

@dataclass
class Cursor:
    """Where a live stream is in each replayable source: the last event id, the last turn's and
    the last output chunk's (created_at, id). Sent as every live message's SSE id."""
    event: Optional[str] = None
    turn: Optional[tuple[str, str]] = None
    output: Optional[tuple[str, str]] = None
    #: The id the client sent could not be read (the stream answers `resync`).
    bad: bool = False

    PREFIX = "c1:"

    def encode(self) -> str:
        turn = f"{self.turn[0]}~{self.turn[1]}" if self.turn else ""
        output = f"{self.output[0]}~{self.output[1]}" if self.output else ""
        return f"{self.PREFIX}{self.event or ''}|{turn}|{output}"

    @classmethod
    def decode(cls, raw: Optional[str]) -> "Cursor":
        raw = (raw or "").strip()
        if not raw:
            return cls()
        if not raw.startswith(cls.PREFIX):
            return cls(event=raw)              # an events-only stream's id
        parts = (raw[len(cls.PREFIX):].split("|") + ["", "", ""])[:3]
        def at_id(part: str) -> Optional[tuple[str, str]]:
            if not part:
                return None
            at, row_id = part.split("~", 1)
            datetime.fromisoformat(at)               # never reaches SQL unless it is a time
            return (at, row_id)

        try:
            turn, output = at_id(parts[1]), at_id(parts[2])
        except ValueError:
            return cls(bad=True)
        return cls(event=parts[0] or None, turn=turn, output=output)

    def advance(self, row: dict) -> None:
        source = row.get("source") or "event"
        if source == "event":
            self.event = str(row["id"])
        elif source in ("turn", "output"):
            at = row.get("_cursor_at")
            mark = (at.isoformat() if isinstance(at, datetime) else str(row.get("created_at")),
                    str(row["id"]))
            if source == "turn":
                self.turn = mark
            else:
                self.output = mark


def replay_turns(engine: Any, after: tuple[str, str], interest: Interest,
                 limit: int = REPLAY_MAX) -> list[dict]:
    """The named runs' turns after (created_at, id), oldest first, at most limit + 1."""
    runs = sorted(interest.run_ids)
    if not runs:
        return []
    # Two index-led branches (idx_agent_turns_run; the acts' run indexes + idx_agent_turns_act),
    # never an OR across the join, which reads the whole transcript table.
    with engine.connect() as conn:
        rows = conn.execute(sql(
            f"SELECT * FROM ("
            f" SELECT {_TURN_COLUMNS} FROM agent_turns t "
            "  LEFT JOIN agent_acts a ON a.act_id = t.act_id "
            "  WHERE t.code_task_run_id = ANY(:runs) "
            "  AND (t.created_at, t.id) > (CAST(:c AS timestamptz), :i)"
            " UNION"
            f" SELECT {_TURN_COLUMNS} FROM agent_turns t "
            "  JOIN agent_acts a ON a.act_id = t.act_id "
            "  WHERE t.act_id IN (SELECT act_id FROM agent_acts WHERE code_task_run_id = ANY(:runs) "
            "     UNION SELECT act_id FROM agent_acts WHERE workflow_run_id = ANY(:runs) "
            "     UNION SELECT act_id FROM agent_acts WHERE meeting_run_id = ANY(:runs)) "
            "  AND (t.created_at, t.id) > (CAST(:c AS timestamptz), :i)"
            ") x ORDER BY created_at, id LIMIT :n"),
            {"c": after[0], "i": after[1], "runs": runs, "n": limit + 1}).mappings().all()
    return [_turn_out(r) for r in rows]


def replay_output(engine: Any, after: tuple[str, str], interest: Interest,
                  limit: int = REPLAY_MAX) -> list[dict]:
    """The named runs' output chunks after (created_at, id), oldest first, at most limit + 1."""
    runs = sorted(interest.run_ids)
    if not runs:
        return []
    with engine.connect() as conn:
        rows = conn.execute(sql(
            f"SELECT {_OUTPUT_COLUMNS} FROM workflow_step_output_chunks "
            "WHERE workflow_run_id = ANY(:runs) "
            "AND (created_at, id) > (CAST(:c AS timestamptz), :i) ORDER BY created_at, id LIMIT :n"),
            {"runs": runs, "c": after[0], "i": after[1], "n": limit + 1}).mappings().all()
    return [_output_out(r) for r in rows]


def replay(engine: Any, last_event_id: str, interest: Interest,
           limit: int = REPLAY_MAX) -> Optional[list[dict]]:
    """The events after `last_event_id` that match `interest`, oldest first, at most limit + 1
    (one more than the cap says "too far behind"). None when the anchor is unknown."""
    where, params = interest.sql_filter()
    with engine.connect() as conn:
        anchor = conn.execute(sql("SELECT created_at, id FROM events WHERE id = :i"),
                              {"i": last_event_id}).mappings().first()
        if anchor is None:
            return None
        rows = conn.execute(sql(
            f"SELECT {_COLUMNS} FROM events WHERE (created_at, id) > (:c, :i)" + where
            + " ORDER BY created_at, id LIMIT :n"),
            {"c": anchor["created_at"], "i": anchor["id"], "n": limit + 1, **params}
        ).mappings().all()
    return [_row_out(r) for r in rows]


def sse(event: dict, sse_id: Optional[str] = None) -> str:
    body = json.dumps({k: v for k, v in event.items() if not k.startswith("_")}, default=str,
                      separators=(",", ":"))
    return f"id: {sse_id or event['id']}\ndata: {body}\n\n"


def sse_resync(reason: str) -> str:
    return f"event: resync\ndata: {json.dumps({'reason': reason})}\n\n"


#: Sent once the subscription is open and any replay written: what a client shows can be read
#: now and nothing after it will be missed (the console refetches its snapshot on it).
SSE_READY = "event: ready\ndata: {}\n\n"
SSE_BYE = "event: bye\ndata: {}\n\n"


async def stream(engine: Any, hub: Hub, viewer: Any, interest: Interest, *,
                 last_event_id: Optional[str] = None, max_seconds: float = 600.0,
                 heartbeat: float = HEARTBEAT_SECONDS, queue_max: int = QUEUE_MAX,
                 to_thread: Optional[Callable[..., Any]] = None) -> AsyncIterator[str]:
    """The SSE body for one connection. Every row written has passed `interest` and
    `viewer.allowed` for its own project and kind (its source's read permission)."""
    run = to_thread or asyncio.to_thread
    loop = asyncio.get_running_loop()
    sub = hub.subscribe(interest, loop, queue_max)
    seen: "OrderedDict[str, None]" = OrderedDict()
    cursor = Cursor.decode(last_event_id)

    async def visible(row: dict) -> bool:
        if not interest.matches({**row, "run_id": (row.get("data") or {}).get("run_id")
                                 if row.get("source") else None}):
            return False
        return bool(await run(viewer.allowed, row["project_id"], permission_for_row(row)))

    def out(row: dict) -> str:
        if not interest.live:
            return sse(row)
        cursor.advance(row)
        return sse(row, cursor.encode())

    def key(row: dict) -> str:
        return f"{row.get('source') or 'event'}:{row['id']}"

    try:
        # Reconnect after 1 s: the stream closes itself every max_seconds, and a live view waits
        # out the gap (step and meeting state are re-read on `ready`). A proxy that cannot reach
        # the API answers with its own, longer retry (app/api/events/stream).
        yield "retry: 1000\n: connected\n\n"
        if cursor.bad:
            yield sse_resync("unreadable_last_event_id")
        replays: list[tuple[str, Callable[[], Any]]] = []
        if cursor.event and "event" in interest.sources:
            replays.append(("event", lambda: replay(engine, cursor.event, interest)))
        if cursor.turn and "turn" in interest.sources:
            after = cursor.turn
            replays.append(("turn", lambda: replay_turns(engine, after, interest)))
        if cursor.output and "output" in interest.sources:
            after_out = cursor.output
            replays.append(("output", lambda: replay_output(engine, after_out, interest)))
        for source, read in replays:
            try:
                rows = await run(read)
            except Exception:  # noqa: BLE001 — a replay that cannot be read is a refetch
                log.warning("event stream replay of %s failed", source, exc_info=True)
                rows = None
            if rows is None:
                yield sse_resync("unknown_last_event_id")
                continue
            for row in rows[:REPLAY_MAX]:
                seen[key(row)] = None
                if len(seen) > 4 * queue_max:
                    seen.popitem(last=False)
                if await visible(row):
                    yield out(row)
            if len(rows) > REPLAY_MAX:
                yield sse_resync("too_far_behind")
        yield SSE_READY
        deadline = loop.time() + max_seconds
        while loop.time() < deadline:
            item = await sub.next(min(heartbeat, max(0.05, deadline - loop.time())))
            if item is None:
                yield ": ping\n\n"
                continue
            if item is RESYNC:
                seen.clear()
                yield sse_resync("overflow" if sub.overflowed else "gap")
                continue
            note_key = f"{item.get('source') or 'event'}:{item.get('id') or ''}"
            if not item.get("id") or note_key in seen:
                continue
            seen[note_key] = None
            while len(seen) > 4 * queue_max:
                seen.popitem(last=False)
            row = await run(fetch_row, engine, item)
            if row is not None and await visible(row):
                yield out(row)
        # Said before the stream ends itself: the console opens the next one first, so the
        # handover has no gap (lib/live-stream.ts). EventSource ignores an event it has no
        # listener for; a client without one just reconnects as before.
        yield SSE_BYE
    finally:
        hub.unsubscribe(sub)
        sub.close()
        seen.clear()


__all__ = ["CHANNEL", "Cursor", "FETCHERS", "Hub", "IdentityViewer", "Interest", "LegacyViewer",
           "PgListener", "QUEUE_MAX", "REPLAY_MAX", "RESYNC", "RUN_SCOPED", "SOURCES",
           "Subscription", "bounded_data", "fetch_event", "fetch_row", "get_hub", "libpq_dsn",
           "permission_for", "permission_for_row", "replay", "replay_output", "replay_turns",
           "sse", "stream"]
