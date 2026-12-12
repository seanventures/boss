"""The run log: short timestamped lines each step writes as it works, read live by the console.

THE DATA RULE. A line can carry findings and values ("collect us-east-1 · 36 queries · 4
findings"), so the log lives in the RUN FOLDER on the Vigil store, never in Postgres: it is
sealed with the run (``runs.seal_listing`` lists every file the folder holds) and retention
deletes it with the folder.

CHEAP WRITES, NO LOCK. The store has no append (S3 cannot), so a writer buffers its lines and
flushes them as one small immutable chunk::

    log/<shard>/<written ms, 13 digits>-<pid>-<seq>.jsonl

A shard is a step, or a step and a region (``collect_region.us-east-1``): N workers each write
their own files, so no lock is held across the run. A writer flushes every ``FLUSH_LINES`` lines
or ``FLUSH_S`` seconds and when its step ends.

READING (``read``): the chunks are listed, those written after the cursor (less ``GRACE_MS``, for
a writer whose chunk lands late) are read, and their lines are merged by time. The cursor is the
newest chunk's write time; a line's ``id`` is unique, so a client drops the repeats the grace
window brings back.

A step logs through ``say(...)``: the wrapper (``capabilities``) opens a writer for the step and
binds it to the current context, so pipeline code logs without being handed the writer, and
``say`` does nothing outside a step.
"""
from __future__ import annotations

import contextvars
import json
import os
import re
import threading
import time
from contextlib import contextmanager
from typing import Any, Iterator, Mapping, Optional

from .store import join

PREFIX = "log"
FLUSH_LINES = 25
FLUSH_S = 2.0
GRACE_MS = 5_000
MAX_LINE = 300
MAX_LINES_PER_READ = 2_000
_CHUNK = re.compile(r"^(\d{13})-(\d+)-(\d+)\.jsonl$")
_SHARD_SAFE = re.compile(r"[^A-Za-z0-9._-]+")
LEVELS = ("info", "warn", "error")


def clip(text: Any, limit: int = MAX_LINE) -> str:
    """One line of at most ``limit`` characters: exception text stays readable in a log line
    without carrying a traceback or a payload (review of #545)."""
    one = " ".join(str(text or "").split())
    return one if len(one) <= limit else one[: limit - 1] + "…"


def error_words(error: BaseException, limit: int = 200) -> str:
    """An exception as a log line's reason: its class, then its first line, clipped."""
    first = str(error).strip().splitlines()[0] if str(error).strip() else ""
    return clip(f"{type(error).__name__}: {first}" if first else type(error).__name__, limit)


def shard_name(step: str, region: Optional[str] = None) -> str:
    base = step if not region else f"{step}.{region}"
    clean = _SHARD_SAFE.sub("_", base).strip("._") or "step"
    return clean[:120]


class RunLog:
    """One step's (or one region shard's) writer. Thread-safe; flushes on size, time and close."""

    def __init__(self, store: Any, prefix: str, step: str, *, region: Optional[str] = None,
                 clock=time.time) -> None:
        self.store = store
        self.prefix = prefix
        self.step = step
        self.region = region
        self.shard = shard_name(step, region)
        self._clock = clock
        self._buf: list[dict[str, Any]] = []
        self._seq = 0
        self._n = 0
        self._last_flush = clock()
        self._lock = threading.Lock()
        self.failed = False

    def line(self, msg: str, *, level: str = "info", region: Optional[str] = None,
             **data: Any) -> None:
        now = self._clock()
        with self._lock:
            self._n += 1
            rec: dict[str, Any] = {
                "t": int(now * 1000), "id": f"{self.shard}:{os.getpid()}:{self._n}",
                "step": self.step, "level": level if level in LEVELS else "info",
                "msg": clip(msg)}
            reg = region or self.region
            if reg:
                rec["region"] = str(reg)
            for k, v in data.items():
                if v is not None and k not in rec:
                    rec[k] = v if isinstance(v, (int, float, bool)) else clip(v, 200)
            self._buf.append(rec)
            due = len(self._buf) >= FLUSH_LINES or now - self._last_flush >= FLUSH_S
        if due:
            self.flush()

    def flush(self) -> None:
        with self._lock:
            if not self._buf:
                return
            lines, self._buf = self._buf, []
            self._seq += 1
            seq = self._seq
            self._last_flush = self._clock()
        name = f"{int(self._clock() * 1000):013d}-{os.getpid()}-{seq:05d}.jsonl"
        body = "".join(json.dumps(r, separators=(",", ":"), sort_keys=True) + "\n" for r in lines)
        try:
            self.store.put(join(self.prefix, f"{PREFIX}/{self.shard}/{name}"), body.encode())
        except Exception:  # noqa: BLE001 — the log never fails a step; the step's result stands
            self.failed = True


_CURRENT: contextvars.ContextVar[Optional[RunLog]] = contextvars.ContextVar("vigil_run_log",
                                                                            default=None)


def say(msg: str, *, level: str = "info", **data: Any) -> None:
    """A line in the current step's log (nothing outside a step)."""
    log = _CURRENT.get()
    if log is not None:
        log.line(msg, level=level, **data)


def current() -> Optional[RunLog]:
    return _CURRENT.get()


@contextmanager
def logging_to(log: Optional[RunLog]) -> Iterator[Optional[RunLog]]:
    token = _CURRENT.set(log)
    try:
        yield log
    finally:
        _CURRENT.reset(token)
        if log is not None:
            log.flush()


def for_folder(folder: Any, step: str, *, region: Optional[str] = None) -> RunLog:
    return RunLog(folder.store, folder.prefix, step, region=region)


# ── reading ───────────────────────────────────────────────────────────────────────────────────

def _order(rec: Mapping[str, Any]) -> tuple:
    """Time, then the writer, then its own line number (numeric: line 10 after line 9)."""
    lid = str(rec.get("id") or "")
    head, _, n = lid.rpartition(":")
    return (int(rec.get("t") or 0), head, int(n) if n.isdigit() else 0)


def read(store: Any, prefix: str, *, after: int = 0, limit: int = MAX_LINES_PER_READ
         ) -> dict[str, Any]:
    """The lines of chunks written after ``after`` (ms; less GRACE_MS), merged by time.

    Returns {lines, cursor, truncated}: ``cursor`` is the newest chunk's write time, to pass as
    ``after`` next; on a first read (``after`` 0) of a long log only the newest ``limit`` lines
    come back, with ``truncated`` true."""
    folder = prefix.rstrip("/") + "/"
    since = max(0, int(after) - GRACE_MS) if after else 0
    chunks: list[tuple[int, str]] = []
    newest = int(after or 0)
    # The store lists whole run folders only: keep the log's chunks.
    for item in store.list(prefix):
        key = item.key
        rel = key[len(folder):] if key.startswith(folder) else key
        if not rel.startswith(PREFIX + "/"):
            continue
        if not key.startswith(folder):
            key = join(prefix, rel)
        name = rel.rsplit("/", 1)[-1]
        m = _CHUNK.match(name)
        if m is None:
            continue
        written = int(m.group(1))
        newest = max(newest, written)
        if written > since or (not after and written >= since):
            chunks.append((written, key))
    lines: list[dict[str, Any]] = []
    for _written, key in sorted(chunks):
        try:
            raw = store.read(key, limit=4_000_000)
        except Exception:  # noqa: BLE001 — a chunk deleted under us (retention) is skipped
            continue
        for row in raw.decode("utf-8", "replace").splitlines():
            if not row.strip():
                continue
            try:
                rec = json.loads(row)
            except ValueError:
                continue
            if isinstance(rec, dict) and "t" in rec and "msg" in rec:
                lines.append(rec)
    lines.sort(key=_order)
    truncated = len(lines) > limit
    if truncated:
        lines = lines[-limit:]
    return {"lines": lines, "cursor": newest, "truncated": truncated}


# ── the step summaries the wrapper writes ─────────────────────────────────────────────────────

STEP_WORDS = {
    "vigil.scope": "scope", "vigil.collect_region": "collect", "vigil.fan_in": "group",
    "vigil.validate": "validate", "vigil.impact": "impact", "vigil.render": "render",
    "vigil.publish": "publish", "vigil.root_cause": "root cause", "vigil.learn": "learn",
    "vigil.demo_load": "demo load",
}


def summary(key: str, out: Mapping[str, Any], *, region: Optional[str] = None,
            seconds: Optional[float] = None) -> str:
    """The one line a step writes when it ends, from its own result (counts, never content)."""
    w = STEP_WORDS.get(key, key)
    took = f" · {seconds:.1f} s" if seconds is not None else ""
    g = out.get
    if key == "vigil.scope":
        return (f"scope · {g('region_count', 0)} regions · {g('concurrency', 1)} at once"
                f"{' · dry run' if g('dry_run') else ''}{took}")
    if key == "vigil.collect_region":
        if g("collected"):
            return f"collect {region or ''} · {g('series', 0)} series · {g('findings', 0)} findings{took}".replace("  ", " ")
        return f"collect {region or ''} · not collected ({g('reason') or 'no data'}){took}".replace("  ", " ")
    if key == "vigil.fan_in":
        return (f"group · {g('findings', 0)} findings · {g('peer_findings', 0)} peer · "
                f"{g('problems', 0)} problems · {g('resolved', 0)} resolved{took}")
    if key == "vigil.validate":
        parts = [f"{k.replace('_', ' ')} {v}" for k, v in out.items()
                 if isinstance(v, (int, float)) and not isinstance(v, bool)][:5]
        return f"validate · {' · '.join(parts) or 'done'}{took}"
    if key == "vigil.render":
        return f"render v{g('report_version', 1)} · {g('problems_new', 0)} new problems{took}"
    if key == "vigil.publish":
        conf = g("confluence") or {}
        where = ", ".join(g("published") or []) or "nothing"
        return (f"publish · {where}" + (f" · confluence {conf.get('status')}" if conf else "")
                + took)
    if key == "vigil.root_cause":
        n = len(g("investigated") or []) if isinstance(g("investigated"), list) else g("investigated", 0)
        return (f"root cause · {n or 0} investigated on {g('engine') or '—'}"
                f"{' (' + str(g('model')) + ')' if g('model') else ''}{took}")
    if key == "vigil.learn":
        return f"learn · run sealed · {g('files', 0)} files{took}"
    return f"{w} · done{took}"
