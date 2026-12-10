"""Org-wide facts read once per console read, not once per project (API capacity, 2026-12-09).

The console fires ~60 reads at once when a person switches project, and they came to ~7,400 SQL
statements on a 28-project install. Most of them asked the SAME question again: the
Projects summary looked up the org of each project, the org's model home and its `models.*`
settings once per card (28 times, each in a savepoint: three statements a time), and Setup asked
for the org's settings at every model-routing decision. One API process paid for each statement
in CPU and every reader waited on the database: reads that took 10-170 ms alone took 2-10 s
in the burst (~/Downloads/boss-ui-perf/PERF-AFTER-2026-12-09.md).

`@per_read("name")` on a pure read keeps its answer for the rest of ONE GET request:

  * ONLY A GET OR HEAD (ReadMemoMiddleware sets the memo for nothing else). A write request reads
    live, always, so nothing it decides on can be a moment old.
  * A WRITE TO WHAT IT READ ENDS IT. Each kept read names the tables it reads; a write statement
    (INSERT / UPDATE / DELETE / MERGE / TRUNCATE / ALTER / CREATE / DROP / SELECT … FOR UPDATE / a
    data-modifying WITH) that names any of them closes the memo for the rest of the request.
    Other writes a GET makes (Setup's budget view expires stale reservations) leave it open.
  * NEVER OLDER THAN MAX_AGE_SECONDS, even inside one long streamed request.
  * NOT SHARED: the memo is a context variable; a thread the request starts (threading.Thread does
    not copy the context) and every other request read live. When the request ends the memo is
    CLOSED, so a task that still holds the dict reads live from then on.
  * Callers get a COPY of a mutable answer, never the kept object.

Outside an API request (the worker, a CLI, a test calling a service) there is no memo, and every
call reads the database exactly as before. The keys are the function's name and its arguments
without the connection: decorate only reads whose answer depends on nothing else.
"""
from __future__ import annotations

import copy
import functools
import re
import time
from contextvars import ContextVar, Token
from typing import Any, Callable, Optional

from sqlalchemy import event
from sqlalchemy.engine import Engine

MEMO: ContextVar[Optional[dict]] = ContextVar("boss_read_memo", default=None)

#: The memo's own off switch (no kept answer uses a str key: keys are tuples).
_OFF = "off"

#: A kept answer older than this is read again (a streamed GET can live for minutes).
MAX_AGE_SECONDS = 2.0

_WRITE = re.compile(r"^\s*(?:WITH\b.*?\b)?(INSERT|UPDATE|DELETE|MERGE|TRUNCATE|ALTER|CREATE|DROP|"
                    r"GRANT|REVOKE|COPY|LOCK|SELECT\b.*\bFOR\s+(?:NO\s+KEY\s+)?UPDATE)\b",
                    re.I | re.S)
#: `WITH x AS (...) INSERT` and data-modifying CTEs: any of these words anywhere in a WITH.
_CTE_WRITE = re.compile(r"\b(INSERT\s+INTO|UPDATE\s+\w+\s+SET|DELETE\s+FROM)\b", re.I)

_MISSING = object()

#: Every table a kept read reads (per_read's `tables`); a write naming one closes the memo.
WATCHED: set[str] = set()
_watched_re: Optional[re.Pattern] = None


def _watch(tables: tuple[str, ...]) -> None:
    global _watched_re
    WATCHED.update(t.lower() for t in tables)
    _watched_re = re.compile(r"\b(" + "|".join(sorted(map(re.escape, WATCHED))) + r")\b", re.I)


def start() -> Token:
    return MEMO.set({})


def reset(token: Token) -> None:
    MEMO.reset(token)


def close() -> None:
    """End the memo for the rest of this request: nothing kept is reused, nothing new is kept."""
    memo = MEMO.get()
    if memo is not None:
        _close(memo)


def _close(memo: dict) -> None:
    memo.clear()
    memo[_OFF] = True


def active() -> bool:
    memo = MEMO.get()
    return memo is not None and not memo.get(_OFF)


def is_write(statement: str) -> bool:
    s = statement or ""
    if _WRITE.match(s):
        return True
    return s.lstrip()[:4].upper() == "WITH" and bool(_CTE_WRITE.search(s))


def touches_kept(statement: str) -> bool:
    """A write that names a table some kept read reads."""
    return (_watched_re is not None and is_write(statement)
            and bool(_watched_re.search(statement or "")))


@event.listens_for(Engine, "before_cursor_execute")
def _a_write_closes_the_memo(conn: Any, cursor: Any, statement: str, parameters: Any,
                             context: Any, executemany: bool) -> None:
    memo = MEMO.get()
    if memo is None or memo.get(_OFF):
        return
    if touches_kept(statement):
        _close(memo)


def _get(key: tuple) -> Any:
    memo = MEMO.get()
    if memo is None or memo.get(_OFF):
        return _MISSING
    entry = memo.get(key)
    if entry is None or time.monotonic() - entry[1] > MAX_AGE_SECONDS:
        return _MISSING
    return entry[0]


def _put(key: tuple, value: Any) -> None:
    memo = MEMO.get()
    if memo is not None and not memo.get(_OFF):
        memo[key] = (value, time.monotonic())


def _hashable(value: Any) -> Any:
    try:
        hash(value)
        return value
    except TypeError:
        return repr(value)


def _key(name: str, args: tuple, kwargs: dict) -> tuple:
    return (name, tuple(_hashable(a) for a in args),
            tuple(sorted((k, _hashable(v)) for k, v in kwargs.items())))


def prime(name: str, answers: dict[tuple, Any]) -> None:
    """Keep answers read for many keys in ONE statement ({args after the connection: answer}),
    so a per-item `per_read(name)` call that follows is a memo hit. Nothing without a memo."""
    if not active():
        return
    for args, value in answers.items():
        _put(_key(name, tuple(args), {}), copy.deepcopy(value))


class NotAnswered(Exception):
    """Raised by a kept read whose database read FAILED, carrying the fallback its callers get
    (None, {}). The fallback is returned, never kept: one transient error must not stand in for
    the answer for the rest of the request. A kept read that called one which was not answered
    is not kept either."""

    def __init__(self, fallback: Any) -> None:
        super().__init__("not answered")
        self.fallback = fallback


#: The memo's count of reads that were not answered this request (a str key, like _OFF).
_UNANSWERED = "unanswered"


def _unanswered() -> int:
    memo = MEMO.get()
    return int(memo.get(_UNANSWERED, 0)) if memo is not None else 0


def per_read(name: str, *, tables: tuple[str, ...]) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Keep `fn(connection, *args, **kwargs)`'s answer for the rest of this GET request, keyed by
    `name` and the arguments after the connection. A pure read of `tables` only: name every table
    it reads, since a write to one of them is what ends the memo. `fn` raises NotAnswered(fallback)
    when its read fails: the fallback is returned and not kept."""
    if not tables:
        raise ValueError("per_read needs the tables the read reads")
    _watch(tables)

    def wrap(fn: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(fn)
        def kept(connection: Any, *args: Any, **kwargs: Any) -> Any:
            if not active():
                try:
                    return fn(connection, *args, **kwargs)
                except NotAnswered as missed:
                    return missed.fallback
            key = _key(name, args, kwargs)
            hit = _get(key)
            if hit is not _MISSING:
                return copy.deepcopy(hit)
            before = _unanswered()
            try:
                value = fn(connection, *args, **kwargs)
            except NotAnswered as missed:
                memo = MEMO.get()
                if memo is not None:
                    memo[_UNANSWERED] = before + 1
                return missed.fallback
            if _unanswered() == before:   # nothing it relied on failed: a real answer
                _put(key, copy.deepcopy(value))
            return value
        kept.__wrapped_read__ = fn  # type: ignore[attr-defined]
        return kept
    return wrap


class ReadMemoMiddleware:
    """Pure ASGI: one memo per GET / HEAD request; every other request and every websocket reads
    live."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope.get("type") != "http" or scope.get("method") not in ("GET", "HEAD"):
            await self.app(scope, receive, send)
            return
        token = start()
        memo = MEMO.get()
        try:
            await self.app(scope, receive, send)
        finally:
            _close(memo)
            reset(token)
