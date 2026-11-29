"""A step's own output stream (BOSSAPP-1510): what a workflow step or an agent writes while it
works, readable live by everyone who may read the run.

A step's result lands when the step ends; for a step that runs for minutes (a long command, an
agent's report, a deploy's progress) nobody could see anything until then. This is the
getWritable() of a step:

    with step_output.writable(engine, project_id=p, run_id=r, step_id="deploy") as out:
        out.write("pulling image…")
        out.write({"progress": 0.4})

Each write is its own short transaction on `engine`, never the caller's: a step's tick is one
long transaction, and its output must be visible while the step is still running (and survive
the step's rollback, as a log does). The insert is announced on the event stream
(db/schema.sql `step_output_chunks_notify_boss_events`), so a viewer sees it within the stream's
latency; GET .../output reads it back, and Last-Event-ID resumes a reader where it was
(event_stream.Cursor).

BOUNDED AND REDACTED ON THE WAY IN, like the transcript (agent_turns): a chunk is redacted of
credentials and clipped to MAX_CHUNK_CHARS; a stream keeps at most MAX_CHUNKS chunks and
MAX_BYTES bytes, then writes ONE `truncated` marker and drops the rest, so a runaway step cannot
fill the disk with its own progress lines. Retention: 14 days (telemetry_retention).

A write NEVER RAISES: observability must not be able to fail the work it observes. It returns
False when the chunk was not kept (capped, closed, or the database refused it).
"""
from __future__ import annotations

import json
import logging
import threading
import uuid
from typing import Any, Optional

from sqlalchemy import text

from .redaction import redact

log = logging.getLogger(__name__)

MAX_CHUNK_CHARS = 8_000
MAX_CHUNKS = 2_000
MAX_BYTES = 2_000_000
READ_LIMIT = 500
RUN_KINDS = ("workflow_run", "code_task")
STREAM_NAME_CHARS = 64


class StepWriter:
    """One step's writable stream. Thread-safe; cheap to keep open for the step's lifetime."""

    def __init__(self, engine: Any, *, project_id: str, run_id: str, step_id: str,
                 stream: str = "default", run_kind: str = "workflow_run"):
        if run_kind not in RUN_KINDS:
            raise ValueError(f"run_kind must be one of {', '.join(RUN_KINDS)}")
        self.engine = engine
        self.project_id, self.run_id, self.step_id = str(project_id), str(run_id), str(step_id)
        self.stream = (str(stream or "default").strip() or "default")[:STREAM_NAME_CHARS]
        self.run_kind = run_kind
        self._lock = threading.Lock()
        self._counted: Optional[tuple[int, int]] = None
        self._capped = False
        self.closed = False

    # -- the bound ----------------------------------------------------------------------------

    def _usage(self, conn: Any) -> tuple[int, int]:
        """Chunks and bytes this stream already holds (a resumed step continues its count)."""
        if self._counted is None:
            row = conn.execute(text(
                "SELECT count(*) AS n, COALESCE(sum(bytes), 0) AS b FROM step_output_chunks "
                "WHERE run_id = :r AND step_id = :s AND stream = :st"),
                {"r": self.run_id, "s": self.step_id, "st": self.stream}).mappings().first()
            self._counted = (int(row["n"]), int(row["b"])) if row else (0, 0)
        return self._counted

    def _insert(self, conn: Any, kind: str, chunk: str) -> None:
        size = len(chunk.encode("utf-8", "replace"))
        conn.execute(text(
            "INSERT INTO step_output_chunks (id, project_id, run_kind, run_id, step_id, stream, "
            "kind, chunk, bytes) VALUES (:i, :p, :rk, :r, :s, :st, :k, :c, :b)"),
            {"i": f"so_{uuid.uuid4().hex[:20]}", "p": self.project_id, "rk": self.run_kind, "r": self.run_id, "s": self.step_id,
             "st": self.stream, "k": kind, "c": chunk, "b": size})
        n, b = self._counted or (0, 0)
        self._counted = (n + 1, b + size)

    # -- writing ------------------------------------------------------------------------------

    def write(self, value: Any) -> bool:
        """Append one chunk: text, or anything JSON can say (written as `json`)."""
        if value is None:
            return False
        kind = "text" if isinstance(value, str) else "json"
        try:
            raw = value if kind == "text" else json.dumps(value, default=str)
        except (TypeError, ValueError):
            raw, kind = str(value), "text"
        chunk = redact(raw[:MAX_CHUNK_CHARS])[0]
        if len(raw) > MAX_CHUNK_CHARS:
            chunk += "…"
        return self._append(kind, chunk)

    def close(self) -> bool:
        """Say the stream is finished (a reader stops waiting). Idempotent."""
        if self.closed:
            return False
        ok = self._append("end", "")
        self.closed = True
        return ok

    def _append(self, kind: str, chunk: str) -> bool:
        with self._lock:
            if self.closed or self._capped:
                return False
            try:
                with self.engine.begin() as conn:
                    n, b = self._usage(conn)
                    size = len(chunk.encode("utf-8", "replace"))
                    if kind != "end" and (n + 1 >= MAX_CHUNKS or b + size > MAX_BYTES):
                        self._insert(conn, "truncated",
                                     f"output stopped here: the stream keeps {MAX_CHUNKS} "
                                     f"chunks / {MAX_BYTES // 1_000_000} MB")
                        self._capped = True
                        return False
                    self._insert(conn, kind, chunk)
                return True
            except Exception:  # noqa: BLE001 — never fails the step it observes
                self._counted = None
                log.warning("step output not written (non-fatal)", exc_info=True)
                return False

    def __enter__(self) -> "StepWriter":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


def writable(engine: Any, *, project_id: str, run_id: str, step_id: str,
             stream: str = "default", run_kind: str = "workflow_run") -> StepWriter:
    """The writable stream of one step (module doc)."""
    return StepWriter(engine, project_id=project_id, run_id=run_id, step_id=step_id,
                      stream=stream, run_kind=run_kind)


def read(connection: Any, *, run_id: str, step_id: Optional[str] = None, after: int = 0,
         limit: int = READ_LIMIT) -> dict[str, Any]:
    """A run's (or one step's) chunks after seq `after`, oldest first — the snapshot a reader
    shows before the stream's live chunks (the same projection: event_stream._output_out)."""
    from .event_stream import _output_out

    limit = max(1, min(int(limit or READ_LIMIT), READ_LIMIT))
    clause = " AND step_id = :s" if step_id else ""
    rows = connection.execute(text(
        "SELECT seq, project_id, run_kind, run_id, step_id, stream, kind, chunk, created_at "
        "FROM step_output_chunks WHERE run_id = :r AND seq > :a" + clause
        + " ORDER BY seq LIMIT :n"),
        {"r": run_id, "a": int(after or 0), "s": step_id, "n": limit + 1}).mappings().all()
    items = [_output_out(r) for r in rows[:limit]]
    return {"run_id": run_id, "step_id": step_id,
            "items": [{**i["data"], "at": i["created_at"]} for i in items],
            "cursor": items[-1]["data"]["seq"] if items else int(after or 0),
            "more": len(rows) > limit}


__all__ = ["MAX_BYTES", "MAX_CHUNKS", "MAX_CHUNK_CHARS", "StepWriter", "read", "writable"]
