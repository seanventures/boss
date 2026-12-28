"""Small shared state in the database, never in one API process's memory (BOSSAPP-1641).

The operator: "save intermediate states in database rather keeping in memory, I'd expect the
APIs are stateless." Throttles ("ask GitHub at most once a minute"), cooldowns ("no model call for
60 s after a timeout"), one-press dedupes, a backoff, a sticky level, a status a later request
polls: each was a module-level dict, so with N worker processes each had its own copy (N x the
calls; a press deduped on one worker taken again on another; a status set on one, unknown on the
next).

Every one of them lives in `system_state` now (the install's small key → JSONB table, the
pattern admission and the install id already use), under a `shared:` key, each primitive ONE
statement so two processes deciding at once get one answer:

  turn(key, seconds)           True once per `seconds` per key, whoever asks: throttles, dedupes
                               ("one press, one effect"), cadences;
  cool(key, seconds) / cooling(key)   a cooldown every process sees;
  put(key, value, ttl) / get(key)     a small value (a status, a level, a remembered probe),
                               optionally expiring.

Rows carry `until`; any call sweeps, now and then, rows a day past it. Every function takes the
caller's connection when it has one, else opens its own (`db=None`).
"""
from __future__ import annotations

import json
import random
from contextlib import contextmanager
from typing import Any, Callable, Iterator, Optional

from sqlalchemy import text

PREFIX = "shared:"
#: The share of calls that also delete rows a day past their `until`.
SWEEP_PROBABILITY = 0.01


#: A call with no connection of its own (`db=None`) runs on this small pool, never the
#: requests': a page read that claims a throttle while it holds its own connection must not wait
#: for another from the pool every other request draws on (a console burst starved sign-in).
OWN_POOL_SIZE = 1
OWN_POOL_OVERFLOW = 4
OWN_POOL_TIMEOUT_S = 5.0
#: A QUICK call (a page read claiming a throttle while it holds the request's own connection)
#: waits this long at most for the pool, and its caller fails open: never seconds of a request.
QUICK_POOL_TIMEOUT_S = 0.25
#: No statement here waits behind another transaction's row lock longer than this: a turn or a
#: counter that cannot be decided now is an error its caller already treats as "no answer".
LOCK_TIMEOUT = "2s"
_OWN: dict[tuple[str, bool], Any] = {}


def _own_engine(quick: bool = False) -> Any:
    from .db import get_engine

    shared = get_engine()
    key = (str(shared.url), bool(quick))
    own = _OWN.get(key)
    if own is None:
        from sqlalchemy import create_engine

        from .db import pool_shape

        own = create_engine(shared.url, future=True, pool_pre_ping=True,
                            **pool_shape(OWN_POOL_SIZE, OWN_POOL_OVERFLOW),
                            pool_timeout=QUICK_POOL_TIMEOUT_S if quick else OWN_POOL_TIMEOUT_S)
        _OWN[key] = own
    return own


@contextmanager
def _connection(db: Any, *, quick: bool = False) -> Iterator[Any]:
    """The caller's connection as it is; else a transaction of our own, with LOCK_TIMEOUT."""
    if db is not None and hasattr(db, "execute"):
        yield db
        return
    with (db if db is not None else _own_engine(quick)).begin() as c:
        c.execute(text(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'"))
        yield c


def _key(key: str) -> str:
    return key if key.startswith(PREFIX) else PREFIX + key


def _sweep(c: Any) -> None:
    if random.random() < SWEEP_PROBABILITY:
        c.execute(text(
            "DELETE FROM system_state WHERE key LIKE 'shared:%' AND value ? 'until' "
            "AND (value->>'until')::timestamptz < now() - interval '1 day' "
            "AND updated_at < now() - interval '1 day'"))


def turn(key: str, seconds: float, *, db: Any = None, quick: bool = False) -> bool:
    """True when nobody took `key` in the last `seconds` (and takes it now); False otherwise.
    One statement: two processes asking at once get one True. `quick`: on the quick pool (a
    request holding its own connection; the caller fails open)."""
    with _connection(db, quick=quick) as c:
        _sweep(c)
        row = c.execute(text(
            "INSERT INTO system_state (key, value, updated_at) VALUES (:k, "
            "  jsonb_build_object('until', now() + make_interval(secs => :s)), now()) "
            "ON CONFLICT (key) DO UPDATE SET updated_at = now(), "
            "  value = jsonb_build_object('until', now() + make_interval(secs => :s)) "
            "WHERE system_state.updated_at <= now() - make_interval(secs => :s) "
            "RETURNING key"), {"k": _key(key), "s": float(seconds)}).first()
    return row is not None


def turn_at(key: str, every: float, at: float, *, db: Any = None) -> bool:
    """`turn` on the CALLER's clock (wall seconds, `time.time()`; a test passes its own): True
    when the key's last turn was at least `every` before `at`, and takes it at `at`. Atomic."""
    with _connection(db) as c:
        _sweep(c)
        row = c.execute(text(
            "INSERT INTO system_state (key, value, updated_at) VALUES (:k, "
            "  jsonb_build_object('at', CAST(:at AS DOUBLE PRECISION), 'until', "
            "  now() + make_interval(secs => :e)), now()) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now() "
            "WHERE COALESCE((system_state.value->>'at')::double precision, '-infinity') "
            "  <= CAST(:at AS DOUBLE PRECISION) - :e "
            "RETURNING key"), {"k": _key(key), "at": float(at), "e": float(every)}).first()
    return row is not None


def taken_within(key: str, every: float, at: float, *, db: Any = None) -> bool:
    """Read-only: was `key` taken (turn_at) less than `every` before `at`?"""
    with _connection(db) as c:
        last = c.execute(text("SELECT (value->>'at')::double precision FROM system_state "
                              "WHERE key = :k"), {"k": _key(key)}).scalar()
    return last is not None and float(at) - float(last) < float(every)


def next_turn_in(key: str, seconds: float, *, every: float, db: Any = None) -> None:
    """Make `key`'s next turn (a `turn(key, every)`) come `seconds` from now, not `every`."""
    with _connection(db) as c:
        c.execute(text(
            "INSERT INTO system_state (key, value, updated_at) VALUES (:k, '{}'::jsonb, "
            "  now() - make_interval(secs => :back)) "
            "ON CONFLICT (key) DO UPDATE SET updated_at = EXCLUDED.updated_at"),
            {"k": _key(key), "back": max(0.0, float(every) - float(seconds))})


def first(key: str, value: Any, *, ttl: Optional[float] = None, db: Any = None) -> Any:
    """Keep `value` under `key` unless something is kept there already (and not past its ttl);
    the kept value either way (the first registration wins, whoever registers)."""
    with _connection(db) as c:
        c.execute(text(
            "INSERT INTO system_state (key, value, updated_at) VALUES (:k, "
            "  jsonb_build_object('v', CAST(:v AS JSONB)) || " + _UNTIL_SQL + ", now()) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now() "
            "WHERE system_state.value ? 'until' "
            "  AND (system_state.value->>'until')::timestamptz <= now()"),
            {"k": _key(key), "v": json.dumps(value, default=str),
             "t": None if ttl is None else float(ttl)})
        return get(key, value, db=c)


#: `|| this` adds an `until` ttl seconds away (:t), or nothing when :t is NULL.
_UNTIL_SQL = ("CASE WHEN CAST(:t AS DOUBLE PRECISION) IS NULL THEN '{}'::jsonb ELSE "
              "jsonb_build_object('until', now() + make_interval(secs => "
              "CAST(:t AS DOUBLE PRECISION))) END")


def mutate(key: str, change: Callable[[Any], Any], *, ttl: Optional[float] = None,
           db: Any = None) -> Any:
    """Read-change-write `key` under its row lock: two processes changing it at once are
    serialised and neither change is lost, a missing key included (the row is created, then
    locked, in the same transaction). `change(current)` returns the new value, which is returned;
    a missing or expired key reaches `change` as None. `ttl` (re)starts the key's life."""
    with _connection(db) as c:
        c.execute(text(
            "INSERT INTO system_state (key, value, updated_at) VALUES (:k, "
            "  jsonb_build_object('v', NULL), now()) ON CONFLICT (key) DO NOTHING"),
            {"k": _key(key)})
        row = c.execute(text(
            "SELECT value, (NOT value ? 'until' OR (value->>'until')::timestamptz > now()) "
            "FROM system_state WHERE key = :k FOR UPDATE"), {"k": _key(key)}).first()
        raw = row[0] if row else None
        if isinstance(raw, str):
            raw = json.loads(raw)
        current = raw.get("v") if isinstance(raw, dict) and row[1] else None
        new = change(current)
        c.execute(text(
            "UPDATE system_state SET value = jsonb_build_object('v', CAST(:v AS JSONB)) || "
            + _UNTIL_SQL + ", updated_at = now() WHERE key = :k"),
            {"k": _key(key), "v": json.dumps(new, default=str),
             "t": None if ttl is None else float(ttl)})
    return new


def swap(key: str, expected: Any, new: Any, *, ttl: Optional[float] = None,
         db: Any = None) -> bool:
    """Compare-and-set in ONE statement: put `new` under `key` only when what is kept there is
    still `expected` (None: nothing kept, or kept past its ttl). True when it was put. A caller
    decides on a value it read (liveness and all, on no connection of ours), then swaps: two
    processes deciding at once get one winner, and a read never writes (never re-stamps a ttl)."""
    params = {"k": _key(key), "n": json.dumps(new, default=str), "e": json.dumps(expected, default=str),
              "t": None if ttl is None else float(ttl)}
    with _connection(db) as c:
        if expected is None:
            row = c.execute(text(
                "INSERT INTO system_state (key, value, updated_at) VALUES (:k, "
                "  jsonb_build_object('v', CAST(:n AS JSONB)) || " + _UNTIL_SQL + ", now()) "
                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now() "
                "WHERE (system_state.value ? 'until' "
                "       AND (system_state.value->>'until')::timestamptz <= now()) "
                "   OR system_state.value->'v' = 'null'::jsonb RETURNING 1"), params).first()
        else:
            row = c.execute(text(
                "UPDATE system_state SET value = jsonb_build_object('v', CAST(:n AS JSONB)) || "
                + _UNTIL_SQL + ", updated_at = now() WHERE key = :k "
                "AND value->'v' = CAST(:e AS JSONB) "
                "AND (NOT value ? 'until' OR (value->>'until')::timestamptz > now()) RETURNING 1"),
                params).first()
    return row is not None


def take(key: str, default: Any = None, *, db: Any = None) -> Any:
    """The value under `key`, removed in the same statement (once, whoever asks first)."""
    with _connection(db) as c:
        raw = c.execute(text(
            "DELETE FROM system_state WHERE key = :k RETURNING value, (NOT value ? 'until' "
            "OR (value->>'until')::timestamptz > now()) AS fresh"), {"k": _key(key)}).first()
    if raw is None or not raw[1]:
        return default
    value = raw[0]
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return default
    return value.get("v", default) if isinstance(value, dict) else default


def forget(key: str, *, db: Any = None) -> None:
    """The key's turn, cooldown or value ends now."""
    with _connection(db) as c:
        c.execute(text("DELETE FROM system_state WHERE key = :k"), {"k": _key(key)})


def take_slot(key: str, limit: int, *, ttl: float, db: Any = None) -> bool:
    """Count one under `key` if fewer than `limit` are counted; False (and nothing counted) at
    the limit. One statement under the row's lock: N processes counting at once never pass it.
    A counter for a fixed window: put the window in the key, and a ttl past its end."""
    with _connection(db) as c:
        _sweep(c)
        row = c.execute(text(
            "INSERT INTO system_state (key, value, updated_at) VALUES (:k, jsonb_build_object("
            "  'n', 1, 'until', now() + make_interval(secs => :t)), now()) "
            "ON CONFLICT (key) DO UPDATE SET updated_at = now(), value = jsonb_set("
            "  system_state.value, '{n}', to_jsonb(COALESCE((system_state.value->>'n')::int, 0) + 1)) "
            "WHERE COALESCE((system_state.value->>'n')::int, 0) < :l "
            "RETURNING key"), {"k": _key(key), "t": float(ttl), "l": int(limit)}).first()
    return row is not None and int(limit) >= 1


def forget_prefix(prefix: str, *, db: Any = None) -> int:
    """Every key under `prefix` ends now (tests; a reset)."""
    with _connection(db) as c:
        return int(c.execute(text("DELETE FROM system_state WHERE starts_with(key, :p)"),
                             {"p": _key(prefix)}).rowcount or 0)


def cool(key: str, seconds: float, *, db: Any = None) -> None:
    """Start (or extend) a cooldown every process sees."""
    put(key, {}, ttl=seconds, db=db)


def cooling(key: str, *, db: Any = None) -> bool:
    """Is `key` cooling down now?"""
    with _connection(db) as c:
        row = c.execute(text(
            "SELECT 1 FROM system_state WHERE key = :k AND value ? 'until' "
            "AND (value->>'until')::timestamptz > now()"), {"k": _key(key)}).first()
    return row is not None


def put(key: str, value: Any, *, ttl: Optional[float] = None, db: Any = None) -> None:
    """Keep `value` (JSON) under `key`, for `ttl` seconds when given."""
    with _connection(db) as c:
        _sweep(c)
        c.execute(text(
            "INSERT INTO system_state (key, value, updated_at) VALUES (:k, "
            "  jsonb_build_object('v', CAST(:v AS JSONB)) || CASE WHEN CAST(:t AS DOUBLE PRECISION) "
            "  IS NULL THEN '{}'::jsonb ELSE jsonb_build_object('until', now() + "
            "  make_interval(secs => CAST(:t AS DOUBLE PRECISION))) END, now()) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()"),
            {"k": _key(key), "v": json.dumps(value, default=str),
             "t": None if ttl is None else float(ttl)})


def get(key: str, default: Any = None, *, db: Any = None) -> Any:
    """The value kept under `key`, or `default` (none, or past its ttl)."""
    with _connection(db) as c:
        raw = c.execute(text(
            "SELECT value FROM system_state WHERE key = :k AND (NOT value ? 'until' "
            "OR (value->>'until')::timestamptz > now())"), {"k": _key(key)}).scalar()
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return default
    if not isinstance(raw, dict) or "v" not in raw:
        return default
    return raw["v"]


class Cooldown:
    """A named cooldown every API process sees ("no call to X for N s after it timed out").

    Never raises: a database that cannot say is "not cooling" (the call is tried, as with no
    cooldown at all), and a start that cannot be written is dropped."""

    def __init__(self, name: str, seconds: float) -> None:
        self.key = "cooldown:" + name
        self.seconds = float(seconds)

    def cooling(self, *, db: Any = None) -> bool:
        try:
            return cooling(self.key, db=db)
        except Exception:  # noqa: BLE001
            return False

    def start(self, *, db: Any = None) -> None:
        try:
            cool(self.key, self.seconds, db=db)
        except Exception:  # noqa: BLE001
            pass

    def reset(self, *, db: Any = None) -> None:
        try:
            forget(self.key, db=db)
        except Exception:  # noqa: BLE001
            pass
