"""A step's getWritable(): what a workflow step writes while it works, readable live (BOSSAPP-1510).

A step's result lands when the step ends; for a step that runs for minutes (a long command, an
agent's report, a deploy's progress) nobody could see anything until then. The chunks are
workflow_step_output_chunks (BOSSAPP-1541): written through `step_output_auth`, which admits only
the step's own run token or its in-process writer and refuses a finished step or a stale attempt.
This is the in-process writer's side of it:

    with step_output.writable(engine, project_id=p, run_id=r, step_id="deploy", attempt=1,
                              principal="workflow_runner") as out:
        out.write("pulling image…")
        out.write({"progress": 0.4})

Each write is its own short transaction on `engine`, never the caller's: a step's tick is one
long transaction, and its output must be visible while the step is still running. Every insert is
announced on the event stream (db/schema.sql `workflow_step_output_chunks_notify`), so a viewer
sees it within the stream's latency; GET .../output reads it back, and Last-Event-ID resumes a
reader where it was (event_stream.Cursor).

BOUNDED AND REDACTED ON THE WAY IN: a chunk is redacted of credentials, THEN clipped to
MAX_CHUNK_CHARS (cutting first could leave a token's prefix; a text longer than the scan window is
first cut back to a token break, `word_cut`). A STEP keeps at most MAX_CHUNKS chunks and MAX_BYTES
bytes across its streams and attempts, counted from the rows under a per-step lock, then ONE
`event` chunk saying so and nothing more. A write NEVER RAISES: observability must not be able to
fail the work it observes; it returns False when the chunk was not kept.
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any, Optional

from sqlalchemy import text

from .redaction import redact

log = logging.getLogger(__name__)

MAX_CHUNK_CHARS = 8_000
#: What a chunk's text is cut to BEFORE it is redacted (a megabyte of JSON is not scanned whole).
SCAN_CHARS = 4 * MAX_CHUNK_CHARS
#: Per STEP (run, step), across its streams and attempts, counted from the rows.
MAX_CHUNKS = 2_000
MAX_BYTES = 2_000_000
#: The marker a capped step's output ends with (stream `event`); nothing is kept after it.
CAPPED = "[output stopped here: a step keeps {chunks} chunks / {mb} MB]"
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
    text_ = redact(word_cut(raw, SCAN_CHARS))[0]
    return text_[:MAX_CHUNK_CHARS] + ("…" if len(text_) > MAX_CHUNK_CHARS or len(raw) > SCAN_CHARS
                                      else "")


class StepWriter:
    """One step attempt's writable stream (module doc)."""

    def __init__(self, engine: Any, *, project_id: str, run_id: str, step_id: str, attempt: int,
                 principal: str, stream: str = "stdout"):
        self.engine = engine
        self.project_id, self.run_id, self.step_id = str(project_id), str(run_id), str(step_id)
        self.attempt, self.principal, self.stream = int(attempt), str(principal), stream
        self.closed = False
        self.refused: Optional[str] = None

    def write(self, value: Any) -> bool:
        """Append one chunk: text, or anything JSON can say."""
        if value is None:
            return False
        try:
            raw = value if isinstance(value, str) else json.dumps(value, default=str)
        except (TypeError, ValueError):
            raw = str(value)
        return self._append(self.stream, redact_chunk(raw))

    def close(self) -> None:
        """No more writes from this writer. Idempotent."""
        self.closed = True

    def _append(self, stream: str, content: str) -> bool:
        if self.closed or self.refused:
            return False
        from . import step_output_auth as auth

        try:
            with auth.in_process_step_writer(self.run_id, self.step_id, self.attempt,
                                             self.principal):
                with self.engine.begin() as conn:
                    conn.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"),
                                 {"k": f"step_output:{self.run_id}:{self.step_id}"})
                    used = conn.execute(text(
                        "SELECT count(*) AS n, COALESCE(sum(octet_length(content)), 0) AS b, "
                        "bool_or(stream = 'event' AND content LIKE '[output stopped here:%') AS capped "
                        "FROM workflow_step_output_chunks WHERE workflow_run_id = :r "
                        "AND step_id = :s"), {"r": self.run_id, "s": self.step_id}).mappings().first()
                    if used["capped"]:
                        self.refused = "this step's output is capped"
                        return False
                    size = len(content.encode("utf-8", "replace"))
                    if int(used["n"]) + 1 >= MAX_CHUNKS or int(used["b"]) + size > MAX_BYTES:
                        stream, content = "event", CAPPED.format(chunks=MAX_CHUNKS,
                                                                 mb=MAX_BYTES // 1_000_000)
                        self.refused = "this step's output is capped"
                    auth.append_step_output_chunk(
                        conn, project_id=self.project_id, run_id=self.run_id,
                        step_id=self.step_id, content=content, stream=stream,
                        attempt=self.attempt)
            return self.refused is None
        except (auth.StepOutputAuthError, auth.StepOutputConflictError,
                auth.StepOutputNotFoundError, auth.StepOutputValidationError) as refused:
            self.refused = str(refused)
            return False
        except Exception:  # noqa: BLE001 — never fails the step it observes
            log.warning("step output not written (non-fatal)", exc_info=True)
            return False

    def __enter__(self) -> "StepWriter":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


def writable(engine: Any, *, project_id: str, run_id: str, step_id: str, attempt: int,
             principal: str, stream: str = "stdout") -> StepWriter:
    """The writable stream of one step attempt (module doc)."""
    return StepWriter(engine, project_id=project_id, run_id=run_id, step_id=step_id,
                      attempt=attempt, principal=principal, stream=stream)


__all__ = ["MAX_BYTES", "MAX_CHUNKS", "MAX_CHUNK_CHARS", "SCAN_CHARS", "StepWriter",
           "redact_chunk", "word_cut", "writable"]
