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
_OWN: dict[str, Any] = {}


def _own_engine() -> Any:
    from .db import get_engine

    shared = get_engine()
    key = str(shared.url)
    own = _OWN.get(key)
    if own is None:
        from sqlalchemy import create_engine

        own = create_engine(shared.url, future=True, pool_pre_ping=True, pool_size=OWN_POOL_SIZE,
                            max_overflow=OWN_POOL_OVERFLOW, pool_timeout=OWN_POOL_TIMEOUT_S)
        _OWN[key] = own
    return own


@contextmanager
def _connection(db: Any) -> Iterator[Any]:
    if db is not None and hasattr(db, "execute"):
        yield db
        return
    with (db if db is not None else _own_engine()).begin() as c:
        yield c


def _key(key: str) -> str:
    return key if key.startswith(PREFIX) else PREFIX + key


def _sweep(c: Any) -> None:
    if random.random() < SWEEP_PROBABILITY:
        c.execute(text(
            "DELETE FROM system_state WHERE key LIKE 'shared:%' AND value ? 'until' "
            "AND (value->>'until')::timestamptz < now() - interval '1 day' "
            "AND updated_at < now() - interval '1 day'"))


def turn(key: str, seconds: float, *, db: Any = None) -> bool:
    """True when nobody took `key` in the last `seconds` (and takes it now); False otherwise.
    One statement: two processes asking at once get one True."""
    with _connection(db) as c:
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


def first(key: str, value: Any, *, db: Any = None) -> Any:
    """Keep `value` under `key` unless something is kept there already; the kept value either
    way (the first registration wins, whoever registers)."""
    with _connection(db) as c:
        c.execute(text(
            "INSERT INTO system_state (key, value, updated_at) VALUES (:k, "
            "  jsonb_build_object('v', CAST(:v AS JSONB)), now()) ON CONFLICT (key) DO NOTHING"),
            {"k": _key(key), "v": json.dumps(value, default=str)})
        return get(key, value, db=c)


def mutate(key: str, change: Callable[[Any], Any], *, db: Any = None) -> Any:
    """Read-change-write `key` under its row lock (two processes changing it at once are
    serialised, neither change lost). `change(current)` returns the new value; the new value is
    returned. A missing key reaches `change` as None."""
    with _connection(db) as c:
        raw = c.execute(text("SELECT value FROM system_state WHERE key = :k FOR UPDATE"),
                        {"k": _key(key)}).scalar()
        if isinstance(raw, str):
            raw = json.loads(raw)
        current = raw.get("v") if isinstance(raw, dict) else None
        new = change(current)
        c.execute(text(
            "INSERT INTO system_state (key, value, updated_at) VALUES (:k, "
            "  jsonb_build_object('v', CAST(:v AS JSONB)), now()) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()"),
            {"k": _key(key), "v": json.dumps(new, default=str)})
    return new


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
