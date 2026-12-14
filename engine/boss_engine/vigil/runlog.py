"""The run log: short timestamped lines each step writes as it works, read live by the console.

THE DATA RULE. A line can carry findings and values ("collect us-east-1 · 36 queries · 4
findings"), so the log lives in the RUN FOLDER on the Vigil store, never in Postgres: it is
sealed with the run (``runs.seal_listing`` lists every file the folder holds) and retention
deletes it with the folder. Its text is redacted as it is written (``redact.line``: credentials,
personal data, IPs, session ids), and exception text is one clipped line.

CHEAP WRITES, NO LOCK. The store has no append (S3 cannot), so a writer buffers its lines and
flushes them as one small immutable chunk::

    log/<shard>/<written ms, 13 digits>-<writer nonce>-<seq>.jsonl

A shard is a step, or a step and a region shard. Every writer has its own random NONCE, in its
chunk names and its line ids (``<shard>:<nonce>:<n>``): two writers of one shard, in one process,
in the same millisecond, never write the same chunk or the same id (#548 review: a probe lost 4
of 6 lines when they did). A writer flushes every ``FLUSH_LINES`` lines or ``FLUSH_S`` seconds and
when its step ends; a step that only WAITS (a collect slot, an agent job) discards its unflushed
lines, because the wait tick runs the step again from the start.

READING (``read``) is lossless and needs no clock: the cursor says, for each writer nonce, the last
chunk sequence already returned (``nonce.seq,nonce.seq``; a run has a few dozen writers). A read
lists only ``log/``, returns every chunk past its writer's mark, merges the lines by time and
gives back the new cursor. A chunk that lands late, or from a host whose clock lags, is still
past its writer's mark.

A step logs through ``say(...)``: the wrapper (``capabilities``) opens a writer for the step and
binds it to the current context, so pipeline code logs without being handed the writer, and
``say`` does nothing outside a step.
"""
from __future__ import annotations

import contextvars
import json
import re
import threading
import time
import uuid
from contextlib import contextmanager
from typing import Any, Iterator, Mapping, Optional

from .store import join

PREFIX = "log"
FLUSH_LINES = 25
FLUSH_S = 2.0
MAX_LINE = 300
MAX_LINES_PER_READ = 2_000
MAX_CURSOR_WRITERS = 2_000
_CHUNK = re.compile(r"^(\d{13})-([0-9a-f]{12})-(\d{5})\.jsonl$")
_CURSOR = re.compile(r"^([0-9a-f]{12})\.(\d{1,5})$")
_SHARD_SAFE = re.compile(r"[^A-Za-z0-9._-]+")
LEVELS = ("info", "warn", "error")
#: Line fields that are ids (an agent run, a finding, a problem): kept as they are, never masked.
ID_FIELDS = ("agent_run", "finding", "problem", "region")


def _redact(text: str) -> str:
    try:
        from .redact import line
    except Exception:  # noqa: BLE001 — a missing redactor never stops a log line
        return text
    try:
        return line(text)
    except Exception:  # noqa: BLE001
        return text


def clip(text: Any, limit: int = MAX_LINE, *, redact: bool = True, keep: tuple[str, ...] = ()) -> str:
    """One line of at most ``limit`` characters, redacted: exception text stays readable in a log
    line without a traceback, a payload or a credential (review of #545, #548). ``keep``: ids the
    line is ABOUT (its finding, its problem): 16-hex ids the redactor would mask as [ID] (final
    acceptance), kept exactly, and only those."""
    one = " ".join(str(text or "").split())
    if redact:
        held = {}
        for i, k in enumerate(sorted({str(x) for x in keep if x}, key=len, reverse=True)):
            if k and k in one:
                mark = f"QVGKEEP{chr(65 + i % 26)}{i}Q"
                held[mark] = k
                one = one.replace(k, mark)
        one = _redact(one)
        for mark, k in held.items():
            one = one.replace(mark, k)
    return one if len(one) <= limit else one[: limit - 1] + "…"


def error_words(error: BaseException, limit: int = 200) -> str:
    """An exception as a log line's reason: its class, then its first line, redacted and clipped."""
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
        self.nonce = uuid.uuid4().hex[:12]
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
                "t": int(now * 1000), "id": f"{self.shard}:{self.nonce}:{self._n}",
                "step": self.step, "level": level if level in LEVELS else "info",
                "msg": clip(msg, keep=tuple(str(data[k]) for k in ("finding", "problem") if data.get(k)))}
            reg = region or self.region
            if reg:
                rec["region"] = str(reg)
            for k, v in data.items():
                if v is None or k in rec:
                    continue
                if isinstance(v, (int, float, bool)):
                    rec[k] = v
                else:
                    rec[k] = clip(v, 200, redact=k not in ID_FIELDS)
            self._buf.append(rec)
            due = len(self._buf) >= FLUSH_LINES or now - self._last_flush >= FLUSH_S
        if due:
            self.flush()

    def discard(self) -> int:
        """Drop the lines not yet written (a wait tick runs the step again: they would repeat)."""
        with self._lock:
            n, self._buf = len(self._buf), []
        return n

    def flush(self) -> None:
        with self._lock:
            if not self._buf:
                return
            lines, self._buf = self._buf, []
            self._seq += 1
            seq = self._seq
            self._last_flush = self._clock()
        name = f"{int(self._clock() * 1000):013d}-{self.nonce}-{seq:05d}.jsonl"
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
    """Bind ``log`` for ``say`` while the block runs, and flush it after. A WAIT (the runner's
    CapabilityWaitError: the step runs again later from the start) discards the unflushed lines
    instead, so a resumed step never repeats them."""
    token = _CURRENT.set(log)
    waited = False
    try:
        yield log
    except BaseException as error:
        waited = type(error).__name__ == "CapabilityWaitError"
        raise
    finally:
        _CURRENT.reset(token)
        if log is not None:
            if waited:
                log.discard()
            else:
                log.flush()


def wait_line(log: RunLog, why: str, *, kind: str = "wait") -> None:
    """A step that WAITS (an agent job running on the worker, a collect slot) says so ONCE: the
    line goes to a chunk whose name and id are fixed for this shard and kind, so every wait tick
    overwrites the same object instead of adding a line (#548: while Validate waited on its agent
    the header read "waiting to start" and the log went quiet)."""
    import hashlib

    nonce = hashlib.sha256(f"{log.shard}:{kind}".encode()).hexdigest()[:12]
    rec = {"t": int(log._clock() * 1000), "id": f"{log.shard}:{nonce}:1", "step": log.step,  # noqa: SLF001
           "level": "info", "msg": clip(f"{STEP_WORDS.get('vigil.' + log.step, log.step)} waiting · {why}")}
    if log.region:
        rec["region"] = log.region
    name = f"{0:013d}-{nonce}-00001.jsonl"
    try:
        log.store.put(join(log.prefix, f"{PREFIX}/{log.shard}/{name}"),
                      (json.dumps(rec, separators=(",", ":"), sort_keys=True) + "\n").encode())
    except Exception:  # noqa: BLE001 — the log never fails a step
        log.failed = True


def for_folder(folder: Any, step: str, *, region: Optional[str] = None) -> RunLog:
    return RunLog(folder.store, folder.prefix, step, region=region)


# ── reading ───────────────────────────────────────────────────────────────────────────────────

def parse_cursor(text: Optional[str]) -> dict[str, int]:
    """``nonce.seq,nonce.seq`` -> {nonce: seq}; anything malformed is ignored (a fresh read)."""
    out: dict[str, int] = {}
    for part in str(text or "").split(","):
        m = _CURSOR.match(part.strip())
        if m:
            out[m.group(1)] = max(out.get(m.group(1), 0), int(m.group(2)))
    return out


def cursor_text(marks: Mapping[str, int]) -> str:
    return ",".join(f"{k}.{v}" for k, v in sorted(marks.items()))


def read(store: Any, prefix: str, *, after: Optional[str] = None,
         limit: int = MAX_LINES_PER_READ, before: Optional[int] = None) -> dict[str, Any]:
    """The lines of every chunk past its writer's mark in ``after``, merged by time.

    Returns {lines, cursor, truncated}: ``cursor`` marks every chunk read so far (pass it back as
    ``after``); on a first read of a long log only the newest ``limit`` lines come back, with
    ``truncated`` true (the cursor still covers every chunk, so nothing is sent twice)."""
    if before is not None:
        return _earlier(store, prefix, int(before), limit)
    marks = parse_cursor(after)
    folder = prefix.rstrip("/") + "/"
    fresh: list[tuple[int, str, int, str]] = []
    try:
        listed = store.list(prefix, PREFIX)
    except TypeError:                        # a store without sub-prefix listing (tests)
        listed = [x for x in store.list(prefix) if (x.key[len(folder):] if x.key.startswith(folder)
                                                    else x.key).startswith(PREFIX + "/")]
    for item in listed:
        key = item.key
        rel = key[len(folder):] if key.startswith(folder) else key
        if not rel.startswith(PREFIX + "/"):
            continue
        m = _CHUNK.match(rel.rsplit("/", 1)[-1])
        if m is None:
            continue
        nonce, seq = m.group(2), int(m.group(3))
        if seq <= marks.get(nonce, 0):
            continue
        fresh.append((int(m.group(1)), nonce, seq, key if key.startswith(folder) else join(prefix, rel)))
    lines: list[dict[str, Any]] = []
    for _ms, nonce, seq, key in sorted(fresh):
        try:
            raw = store.read(key, limit=4_000_000)
        except Exception:  # noqa: BLE001 — a chunk deleted under us (retention) is skipped
            continue
        marks[nonce] = max(marks.get(nonce, 0), seq)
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
    if len(marks) > MAX_CURSOR_WRITERS:          # a pathological run: keep the newest writers
        marks = dict(sorted(marks.items(), key=lambda kv: kv[1])[-MAX_CURSOR_WRITERS:])
    return {"lines": lines, "cursor": cursor_text(marks), "truncated": truncated}


def _earlier(store: Any, prefix: str, before: int, limit: int) -> dict[str, Any]:
    """An earlier page: the newest ``limit`` lines written before ``before`` (ms). The console keeps
    only the newest lines of a long log in memory and reads older ones on demand."""
    got = read(store, prefix, limit=10 ** 9)
    older = [r for r in got["lines"] if int(r.get("t") or 0) < before]
    more = len(older) > limit
    return {"lines": older[-limit:], "cursor": "", "truncated": more}


def _order(rec: Mapping[str, Any]) -> tuple:
    """Time, then the writer, then its own line number (numeric: line 10 after line 9)."""
    lid = str(rec.get("id") or "")
    head, _, n = lid.rpartition(":")
    return (int(rec.get("t") or 0), head, int(n) if n.isdigit() else 0)


# ── the step summaries the wrapper writes ─────────────────────────────────────────────────────

STEP_WORDS = {
    "vigil.scope": "scope", "vigil.collect_region": "collect", "vigil.fan_in": "group",
    "vigil.validate": "validate", "vigil.impact": "impact", "vigil.render": "render",
    "vigil.publish": "publish", "vigil.root_cause": "root cause", "vigil.learn": "learn",
    "vigil.demo_load": "demo load",
}


def cost_words(step: str, cost: Optional[Mapping[str, Any]]) -> str:
    """A step's model spend in words: "validate 1 agent call · 3.2k tokens · $0.21", or
    "validate 0 agent calls · statistics only"."""
    c = cost or {}
    calls = int(c.get("calls") or 0)
    name = step.replace("_", " ")
    if not calls:
        return f"{name} 0 agent calls · statistics only"
    tokens = int(c.get("tokens_in") or 0) + int(c.get("tokens_out") or 0)
    tok = f"{tokens / 1000:.1f}k" if tokens >= 1000 else str(tokens)
    return (f"{name} {calls} agent call{'s' if calls != 1 else ''} · {tok} tokens "
            f"({int(c.get('tokens_in') or 0):,} in, {int(c.get('tokens_out') or 0):,} out) · "
            f"${float(c.get('usd') or 0):.2f}")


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
