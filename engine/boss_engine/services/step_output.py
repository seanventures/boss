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
credentials, THEN clipped to MAX_CHUNK_CHARS (cutting first could leave a token's prefix). A
STEP keeps at most MAX_CHUNKS chunks and MAX_BYTES bytes across its streams, counted from the
rows under a per-step lock, then ONE `truncated` marker and nothing more; an ended stream takes
nothing more; only the STREAMS names exist; and only a working step (WRITABLE_STEP) is written to.
So a runaway step, a second writer or a renamed stream cannot fill the disk. Every chunk records
its writer. Retention: 14 days (telemetry_retention).

A write NEVER RAISES: observability must not be able to fail the work it observes. It returns
False when the chunk was not kept (capped, closed, or the database refused it).
"""
from __future__ import annotations

import json
import logging
import re
import uuid
from typing import Any, Optional

from sqlalchemy import text

from .redaction import redact

log = logging.getLogger(__name__)

MAX_CHUNK_CHARS = 8_000
#: What a chunk's text is cut to BEFORE it is redacted (a megabyte of JSON is not scanned whole);
#: anything past it is dropped anyway, so a credential straddling this cut never reaches a reader.
SCAN_CHARS = 4 * MAX_CHUNK_CHARS
#: Per STEP (run, step), across its streams, counted from the rows — never per writer or request.
MAX_CHUNKS = 2_000
MAX_BYTES = 2_000_000
READ_LIMIT = 500
RUN_KINDS = ("workflow_run", "code_task")
#: The only stream names: a writer cannot open a fresh stream to get past a cap.
STREAMS = ("default", "stdout", "stderr", "progress")
#: A step takes output only while it is working.
WRITABLE_STEP = ("leased", "running", "waiting")
WRITABLE_TASK = ("running",)


class StepOutputRefused(ValueError):
    """Why a chunk was not kept: a wrong stream name, the step not running (or not this attempt),
    the stream ended, or the step's output capped. Raised only by `append` (the HTTP door)."""


#: The last character that cannot be inside a credential (whitespace, a quote, a bracket, a
#: comma …): a pre-scan cut goes back to it, so it never ends inside a token.
_TOKEN_BREAK = re.compile(r"[^A-Za-z0-9_\-+/=.:~%@]")


def word_cut(raw: str, limit: int) -> str:
    """`raw` cut to at most `limit` characters, and back to the last token break before that, so
    the cut never lands inside a credential (whose prefix a pattern would no longer recognize).
    Text with no break at all in its first `limit` characters is dropped whole."""
    if len(raw) <= limit:
        return raw
    head = raw[:limit]
    breaks = list(_TOKEN_BREAK.finditer(head))
    return head[:breaks[-1].start()] if breaks else ""


def redact_chunk(raw: str) -> str:
    """Redact, then cut (module doc): the order the polling reads use. A text longer than
    SCAN_CHARS is first cut back to a token break (`word_cut`), never inside a token: redaction
    can shrink the text below MAX_CHUNK_CHARS, and a token cut by the pre-scan would then reach
    the reader as its unrecognized prefix."""
    text = redact(word_cut(raw, SCAN_CHARS))[0]
    return text[:MAX_CHUNK_CHARS] + ("…" if len(text) > MAX_CHUNK_CHARS or len(raw) > SCAN_CHARS
                                     else "")


def append(connection: Any, *, project_id: str, run_kind: str, run_id: str, step_id: str,
           stream: str, kind: str, chunk: str, writer: str,
           attempt: Optional[int] = None) -> Optional[int]:
    """Append one chunk inside `connection`'s transaction, every bound read from the rows under a
    per-step lock: the step must be working (and be `attempt`, when named), the stream a known
    one and not ended, the step's output under its cap. Returns the chunk's seq; None when this
    write reached the cap — it wrote the one `truncated` marker instead (committed with the
    caller's transaction), and every later write is refused."""
    if run_kind not in RUN_KINDS:
        raise StepOutputRefused(f"run_kind must be one of {', '.join(RUN_KINDS)}")
    if stream not in STREAMS:
        raise StepOutputRefused(f"stream must be one of {', '.join(STREAMS)}")
    connection.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"),
                       {"k": f"step_output:{run_id}:{step_id}"})
    if run_kind == "workflow_run":
        step = connection.execute(text(
            "SELECT id, status, attempt FROM workflow_step_runs WHERE workflow_run_id = :r "
            "AND step_id = :s ORDER BY iteration DESC LIMIT 1"),
            {"r": run_id, "s": step_id}).mappings().first()
        if not step or step["status"] not in WRITABLE_STEP:
            raise StepOutputRefused("the step is not running")
        if attempt is not None and int(step["attempt"]) != int(attempt):
            raise StepOutputRefused("that is not the step's current attempt")
    else:
        status = connection.execute(text("SELECT status FROM code_task_runs WHERE id = :r"),
                                    {"r": run_id}).scalar()
        if status not in WRITABLE_TASK:
            raise StepOutputRefused("the build is not running")
    used = connection.execute(text(
        "SELECT count(*) AS n, COALESCE(sum(bytes), 0) AS b, "
        "bool_or(kind = 'truncated') AS capped, "
        "bool_or(kind = 'end' AND stream = :st) AS ended "
        "FROM step_output_chunks WHERE run_id = :r AND step_id = :s"),
        {"r": run_id, "s": step_id, "st": stream}).mappings().first()
    if used["capped"]:
        raise StepOutputRefused("this step's output is capped")
    if used["ended"]:
        raise StepOutputRefused("this stream has ended")
    size = len(chunk.encode("utf-8", "replace"))
    if kind != "end" and (int(used["n"]) + 1 >= MAX_CHUNKS or int(used["b"]) + size > MAX_BYTES):
        _insert(connection, project_id, run_kind, run_id, step_id, stream, "truncated",
                f"output stopped here: a step keeps {MAX_CHUNKS} chunks / "
                f"{MAX_BYTES // 1_000_000} MB", writer)
        return None
    return _insert(connection, project_id, run_kind, run_id, step_id, stream, kind, chunk, writer)


def _insert(connection: Any, project_id: str, run_kind: str, run_id: str, step_id: str,
            stream: str, kind: str, chunk: str, writer: str) -> int:
    return int(connection.execute(text(
        "INSERT INTO step_output_chunks (id, project_id, run_kind, run_id, step_id, stream, "
        "kind, chunk, bytes, writer) VALUES (:i, :p, :rk, :r, :s, :st, :k, :c, :b, :w) "
        "RETURNING seq"),
        {"i": f"so_{uuid.uuid4().hex[:20]}", "p": project_id, "rk": run_kind, "r": run_id,
         "s": step_id, "st": stream, "k": kind, "c": chunk,
         "b": len(chunk.encode("utf-8", "replace")), "w": writer[:200]}).scalar())


class StepWriter:
    """One step's writable stream (module doc). Every bound is the database's (`append`), so two
    writers, a restarted step or a writer on another process all count against the same cap."""

    def __init__(self, engine: Any, *, project_id: str, run_id: str, step_id: str,
                 stream: str = "default", run_kind: str = "workflow_run",
                 writer: str = "", attempt: Optional[int] = None):
        if run_kind not in RUN_KINDS:
            raise ValueError(f"run_kind must be one of {', '.join(RUN_KINDS)}")
        if stream not in STREAMS:
            raise ValueError(f"stream must be one of {', '.join(STREAMS)}")
        self.engine = engine
        self.project_id, self.run_id, self.step_id = str(project_id), str(run_id), str(step_id)
        self.stream, self.run_kind, self.attempt = stream, run_kind, attempt
        self.writer = writer or f"step:{step_id}"
        self.closed = False
        self.refused: Optional[str] = None

    def write(self, value: Any) -> bool:
        """Append one chunk: text, or anything JSON can say (written as `json`)."""
        if value is None:
            return False
        kind = "text" if isinstance(value, str) else "json"
        try:
            raw = value if kind == "text" else json.dumps(value, default=str)
        except (TypeError, ValueError):
            raw, kind = str(value), "text"
        return self._append(kind, redact_chunk(raw))

    def close(self) -> bool:
        """Say the stream is finished (a reader stops waiting). Idempotent."""
        if self.closed:
            return False
        ok = self._append("end", "")
        self.closed = True
        return ok

    def _append(self, kind: str, chunk: str) -> bool:
        if self.closed or self.refused:
            return False
        try:
            with self.engine.begin() as conn:
                seq = append(conn, project_id=self.project_id, run_kind=self.run_kind,
                             run_id=self.run_id, step_id=self.step_id, stream=self.stream,
                             kind=kind, chunk=chunk, writer=self.writer, attempt=self.attempt)
        except StepOutputRefused as refused:
            self.refused = str(refused)
            return False
        except Exception:  # noqa: BLE001 — never fails the step it observes
            log.warning("step output not written (non-fatal)", exc_info=True)
            return False
        if seq is None:
            self.refused = "this step's output is capped"
            return False
        return True

    def __enter__(self) -> "StepWriter":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


def writable(engine: Any, *, project_id: str, run_id: str, step_id: str,
             stream: str = "default", run_kind: str = "workflow_run", writer: str = "",
             attempt: Optional[int] = None) -> StepWriter:
    """The writable stream of one step (module doc)."""
    return StepWriter(engine, project_id=project_id, run_id=run_id, step_id=step_id,
                      stream=stream, run_kind=run_kind, writer=writer, attempt=attempt)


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


__all__ = ["MAX_BYTES", "MAX_CHUNKS", "MAX_CHUNK_CHARS", "STREAMS", "StepOutputRefused",
           "StepWriter", "append", "read", "redact_chunk", "writable"]
