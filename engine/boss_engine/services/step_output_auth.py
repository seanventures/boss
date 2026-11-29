"""Step-bound output write authorization and chunk provenance (BOSSAPP-1541).

Follow-up from PR #399 (BOSSAPP-1510): naming the step's current attempt is not
authorization because anyone who can read a workflow run can see the attempt
number. A principal holding ``workflow_run:control`` (owner, admin, operator, or
operator_agent passport) MUST NOT be able to inject output chunks into a running
step unless it presents the step's own cryptographic run token (bound to
``run_id``, ``step_id``, and ``attempt``) or runs inside the capability's
in-process writer context.

Invariants enforced here:
1. Only the step's own run token (HMAC-SHA256 verified in constant time) or an
   active ``in_process_step_writer`` matching ``(run_id, step_id, attempt)`` may
   append output chunks.
2. Writes to finished/terminal steps (``succeeded``, ``completed``, ``failed``,
   ``cancelled``, ``skipped``, ``deadlettered``) and stale attempts are refused.
3. Every persisted chunk records ``writer_provenance = f"{principal}:step:{step_id}#{attempt}"``
   and ``writer_principal = principal``.
"""
from __future__ import annotations

import base64
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import hmac
import json
import time
from typing import Any, Iterator, Mapping, Optional
from uuid import uuid4

from sqlalchemy import text

from .redaction import redact_secrets

STEP_RUN_TOKEN_HEADER = "X-Step-Run-Token"
TOKEN_VERSION = 1
DEFAULT_TOKEN_TTL_SECONDS = 3600
MAX_CHUNK_BYTES = 256 * 1024

ALLOWED_STREAMS: frozenset[str] = frozenset({"stdout", "stderr", "event"})
TERMINAL_STEP_STATUSES: frozenset[str] = frozenset(
    {"succeeded", "completed", "failed", "deadlettered", "cancelled", "skipped"}
)

_KEY_DOMAIN_LABEL = b"boss:step-output-token:v1"


class StepOutputAuthError(PermissionError):
    """Caller lacks a valid step run token or matching in-process writer (HTTP 403)."""


class StepOutputConflictError(ValueError):
    """Step is finished/terminal or attempt is stale (HTTP 409)."""


class StepOutputNotFoundError(LookupError):
    """Workflow run or step does not exist in the requested project (HTTP 404)."""


class StepOutputValidationError(ValueError):
    """Invalid stream, content, or token parameter (HTTP 422)."""


@dataclass(frozen=True)
class StepOutputTokenClaims:
    """Verified claims extracted from a step-bound output run token."""

    run_id: str
    step_id: str
    attempt: int
    principal: str
    exp: int


@dataclass(frozen=True)
class InProcessStepWriter:
    """Trusted in-process capability writer bound to one active step attempt."""

    run_id: str
    step_id: str
    attempt: int
    principal: str


_IN_PROCESS_WRITER: ContextVar[Optional[InProcessStepWriter]] = ContextVar(
    "boss_in_process_step_writer",
    default=None,
)


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64url_decode(encoded: str) -> bytes:
    pad = "=" * (-len(encoded) % 4)
    return base64.urlsafe_b64decode(encoded + pad)


def _derive_signing_key(secret: bytes | str) -> bytes:
    if isinstance(secret, str):
        raw = secret.encode("utf-8")
    elif isinstance(secret, (bytes, bytearray)):
        raw = bytes(secret)
    else:
        raise StepOutputAuthError("Invalid step output signing secret.")
    if not raw:
        raise StepOutputAuthError("Step output signing secret must not be empty.")
    return hmac.new(raw, _KEY_DOMAIN_LABEL, hashlib.sha256).digest()


def default_step_output_secret() -> bytes:
    """Derive the default signing key from the install's persistent identity server key."""
    from ..identity.authn_support import server_key

    return _derive_signing_key(server_key())


def format_writer_provenance(principal: str, step_id: str, attempt: int) -> str:
    """Return canonical chunk writer provenance: ``principal:step:id#attempt``."""
    clean_principal = str(principal or "").strip()
    clean_step = str(step_id or "").strip()
    if not clean_principal:
        raise StepOutputValidationError("writer principal must not be empty.")
    if not clean_step:
        raise StepOutputValidationError("step_id must not be empty.")
    if int(attempt) < 1:
        raise StepOutputValidationError(f"attempt must be >= 1, got {attempt!r}.")
    return f"{clean_principal}:step:{clean_step}#{int(attempt)}"


def mint_step_output_token(
    secret: bytes | str,
    *,
    run_id: str,
    step_id: str,
    attempt: int,
    principal: str,
    ttl_seconds: int = DEFAULT_TOKEN_TTL_SECONDS,
    now: Optional[float] = None,
) -> str:
    """Mint an HMAC-SHA256 step-and-attempt-bound output write token."""
    clean_run = str(run_id or "").strip()
    clean_step = str(step_id or "").strip()
    clean_principal = str(principal or "").strip()
    if not clean_run or not clean_step or not clean_principal:
        raise StepOutputValidationError("run_id, step_id, and principal are required.")
    if int(attempt) < 1:
        raise StepOutputValidationError(f"attempt must be >= 1, got {attempt!r}.")
    if int(ttl_seconds) < 1:
        raise StepOutputValidationError(f"ttl_seconds must be >= 1, got {ttl_seconds!r}.")

    now_ts = int(time.time() if now is None else now)
    payload = {
        "v": TOKEN_VERSION,
        "run_id": clean_run,
        "step_id": clean_step,
        "attempt": int(attempt),
        "principal": clean_principal,
        "exp": now_ts + int(ttl_seconds),
    }
    payload_bytes = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    payload_b64 = _b64url_encode(payload_bytes)
    key = _derive_signing_key(secret)
    sig = hmac.new(key, payload_b64.encode("ascii"), hashlib.sha256).digest()
    return f"sot1.{payload_b64}.{_b64url_encode(sig)}"


def verify_step_output_token(
    secret: bytes | str,
    token: str,
    *,
    expected_run_id: str,
    expected_step_id: str,
    expected_attempt: int,
    now: Optional[float] = None,
) -> StepOutputTokenClaims:
    """Verify a step output run token in constant time and enforce exact step+attempt binding."""
    raw = str(token or "").strip()
    if not raw:
        raise StepOutputAuthError("Missing step run token.")
    parts = raw.split(".")
    if len(parts) != 3 or parts[0] != "sot1":
        raise StepOutputAuthError("Malformed step run token.")

    _, payload_b64, sig_b64 = parts
    try:
        key = _derive_signing_key(secret)
        expected_sig = hmac.new(key, payload_b64.encode("ascii"), hashlib.sha256).digest()
        provided_sig = _b64url_decode(sig_b64)
    except Exception as exc:
        raise StepOutputAuthError("Invalid step run token encoding.") from exc

    if not hmac.compare_digest(expected_sig, provided_sig):
        raise StepOutputAuthError("Invalid step run token signature.")

    try:
        payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
    except Exception as exc:
        raise StepOutputAuthError("Invalid step run token payload.") from exc

    if not isinstance(payload, dict) or payload.get("v") != TOKEN_VERSION:
        raise StepOutputAuthError("Unsupported step run token version.")

    run_id = str(payload.get("run_id") or "").strip()
    step_id = str(payload.get("step_id") or "").strip()
    principal = str(payload.get("principal") or "").strip()
    try:
        attempt = int(payload.get("attempt"))
        exp = int(payload.get("exp"))
    except (TypeError, ValueError) as exc:
        raise StepOutputAuthError("Malformed step run token numeric claims.") from exc

    if not run_id or not step_id or not principal or attempt < 1:
        raise StepOutputAuthError("Incomplete step run token claims.")

    now_ts = int(time.time() if now is None else now)
    if exp <= now_ts:
        raise StepOutputAuthError("Step run token has expired.")

    if not hmac.compare_digest(run_id, str(expected_run_id)):
        raise StepOutputAuthError("Step run token does not match workflow run.")
    if not hmac.compare_digest(step_id, str(expected_step_id)):
        raise StepOutputAuthError("Step run token does not match step.")
    if attempt != int(expected_attempt):
        raise StepOutputAuthError(
            f"Step run token attempt #{attempt} does not match active attempt #{expected_attempt}."
        )

    return StepOutputTokenClaims(
        run_id=run_id,
        step_id=step_id,
        attempt=attempt,
        principal=principal,
        exp=exp,
    )


@contextmanager
def in_process_step_writer(
    run_id: str,
    step_id: str,
    attempt: int,
    principal: str,
) -> Iterator[InProcessStepWriter]:
    """Bind the current execution context as the trusted in-process writer for one step attempt."""
    clean_run = str(run_id or "").strip()
    clean_step = str(step_id or "").strip()
    clean_principal = str(principal or "").strip()
    if not clean_run or not clean_step or not clean_principal:
        raise StepOutputValidationError("run_id, step_id, and principal are required.")
    if int(attempt) < 1:
        raise StepOutputValidationError(f"attempt must be >= 1, got {attempt!r}.")

    writer = InProcessStepWriter(
        run_id=clean_run,
        step_id=clean_step,
        attempt=int(attempt),
        principal=clean_principal,
    )
    reset_token = _IN_PROCESS_WRITER.set(writer)
    try:
        yield writer
    finally:
        _IN_PROCESS_WRITER.reset(reset_token)


def current_in_process_step_writer() -> Optional[InProcessStepWriter]:
    return _IN_PROCESS_WRITER.get()


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso_or_none(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _chunk_row_to_dict(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "project_id": str(row["project_id"]),
        "workflow_run_id": str(row["workflow_run_id"]),
        "step_id": str(row["step_id"]),
        "attempt": int(row["attempt"]),
        "seq": int(row["seq"]),
        "stream": str(row["stream"]),
        "content": str(row["content"]),
        "writer_provenance": str(row["writer_provenance"]),
        "writer_principal": str(row["writer_principal"]),
        "created_at": _iso_or_none(row.get("created_at")),
    }


def _authorize_writer(
    *,
    run_id: str,
    step_id: str,
    current_attempt: int,
    token: Optional[str],
    secret: Optional[bytes | str],
    now: Optional[float],
) -> str:
    """Authorize a chunk writer via the step's run token or matching in-process writer.

    Never authorizes based on caller role or ``workflow_run:control`` alone.
    """
    if token is not None and str(token).strip():
        signing_secret = secret if secret is not None else default_step_output_secret()
        claims = verify_step_output_token(
            signing_secret,
            token,
            expected_run_id=run_id,
            expected_step_id=step_id,
            expected_attempt=current_attempt,
            now=now,
        )
        return claims.principal

    in_proc = _IN_PROCESS_WRITER.get()
    if in_proc is not None:
        if (
            hmac.compare_digest(in_proc.run_id, str(run_id))
            and hmac.compare_digest(in_proc.step_id, str(step_id))
            and in_proc.attempt == int(current_attempt)
        ):
            return in_proc.principal
        raise StepOutputAuthError(
            "In-process step writer does not match target run, step, or active attempt."
        )

    raise StepOutputAuthError(
        "Step output writes require the step's own X-Step-Run-Token or in-process writer."
    )


def append_step_output_chunk(
    connection: Any,
    *,
    project_id: str,
    run_id: str,
    step_id: str,
    content: str,
    stream: str = "stdout",
    attempt: Optional[int] = None,
    token: Optional[str] = None,
    secret: Optional[bytes | str] = None,
    now: Optional[float] = None,
) -> dict[str, Any]:
    """Validate authorization, step liveness, and attempt, then persist one output chunk."""
    clean_stream = str(stream or "stdout").strip().lower()
    if clean_stream not in ALLOWED_STREAMS:
        raise StepOutputValidationError(
            f"Unsupported stream {stream!r}; expected one of {sorted(ALLOWED_STREAMS)}."
        )
    if not isinstance(content, str):
        raise StepOutputValidationError("content must be a string.")
    if len(content.encode("utf-8")) > MAX_CHUNK_BYTES:
        raise StepOutputValidationError(
            f"Chunk exceeds maximum size of {MAX_CHUNK_BYTES} bytes."
        )
    # REDACTED BEFORE IT IS STORED (BOSSAPP-1510 review of #419). Every writer comes through here
    # (the run-token POST, the in-process writer), and what is stored is what GET .../output and
    # every live subscriber read: a step that prints `echo $GITHUB_TOKEN` must not publish it.
    # Credentials only (as the tool log reads output), the whole chunk (bounded by MAX_CHUNK_BYTES
    # above), never cut first.
    content = redact_secrets(content)

    step_row = connection.execute(
        text(
            "SELECT id, project_id, workflow_run_id, step_id, status, attempt "
            "FROM workflow_step_runs "
            "WHERE project_id = :project_id "
            "  AND workflow_run_id = :run_id "
            "  AND step_id = :step_id "
            "ORDER BY iteration DESC, created_at DESC LIMIT 1"
        ),
        {"project_id": project_id, "run_id": run_id, "step_id": step_id},
    ).mappings().first()
    if step_row is None:
        raise StepOutputNotFoundError(
            f"Step {step_id!r} in workflow run {run_id!r} was not found for project {project_id!r}."
        )

    status = str(step_row["status"] or "").strip().lower()
    if status in TERMINAL_STEP_STATUSES:
        raise StepOutputConflictError(
            f"Step {step_id!r} is finished (status={status}); output writes are refused."
        )

    current_attempt = int(step_row["attempt"] or 0)
    if current_attempt < 1:
        raise StepOutputConflictError(
            f"Step {step_id!r} has no active attempt yet (attempt={current_attempt})."
        )

    # Require the step's own run token (or matching in-process writer) BEFORE accepting any write.
    writer_principal = _authorize_writer(
        run_id=run_id,
        step_id=step_id,
        current_attempt=current_attempt,
        token=token,
        secret=secret,
        now=now,
    )

    if attempt is not None and int(attempt) != current_attempt:
        raise StepOutputConflictError(
            f"Stale attempt #{attempt}; active attempt for step {step_id!r} is #{current_attempt}."
        )

    provenance = format_writer_provenance(writer_principal, step_id, current_attempt)
    next_seq = connection.execute(
        text(
            "SELECT COALESCE(MAX(seq), 0) + 1 FROM workflow_step_output_chunks "
            "WHERE workflow_run_id = :run_id AND step_id = :step_id AND attempt = :attempt"
        ),
        {"run_id": run_id, "step_id": step_id, "attempt": current_attempt},
    ).scalar()

    chunk_id = f"sout_{uuid4().hex[:16]}"
    created_at = _utcnow()
    connection.execute(
        text(
            "INSERT INTO workflow_step_output_chunks ("
            "  id, project_id, workflow_run_id, step_id, attempt, seq, stream, "
            "  content, writer_provenance, writer_principal, created_at"
            ") VALUES ("
            "  :id, :project_id, :run_id, :step_id, :attempt, :seq, :stream, "
            "  :content, :writer_provenance, :writer_principal, :created_at"
            ")"
        ),
        {
            "id": chunk_id,
            "project_id": project_id,
            "run_id": run_id,
            "step_id": step_id,
            "attempt": current_attempt,
            "seq": int(next_seq or 1),
            "stream": clean_stream,
            "content": content,
            "writer_provenance": provenance,
            "writer_principal": writer_principal,
            "created_at": created_at,
        },
    )
    row = connection.execute(
        text("SELECT * FROM workflow_step_output_chunks WHERE id = :id"),
        {"id": chunk_id},
    ).mappings().one()
    return _chunk_row_to_dict(row)


def list_step_output_chunks(
    connection: Any,
    *,
    project_id: str,
    run_id: str,
    step_id: str,
    attempt: Optional[int] = None,
    after_seq: int = 0,
    limit: int = 500,
) -> list[dict[str, Any]]:
    """List persisted output chunks for a workflow step with writer provenance."""
    bounded_limit = max(1, min(int(limit), 2000))
    params: dict[str, Any] = {
        "project_id": project_id,
        "run_id": run_id,
        "step_id": step_id,
        "after_seq": int(after_seq or 0),
        "limit": bounded_limit,
    }
    if attempt is not None:
        params["attempt"] = int(attempt)
        rows = connection.execute(
            text(
                "SELECT * FROM workflow_step_output_chunks "
                "WHERE project_id = :project_id "
                "  AND workflow_run_id = :run_id "
                "  AND step_id = :step_id "
                "  AND attempt = :attempt "
                "  AND seq > :after_seq "
                "ORDER BY seq ASC LIMIT :limit"
            ),
            params,
        ).mappings().all()
    else:
        rows = connection.execute(
            text(
                "SELECT * FROM workflow_step_output_chunks "
                "WHERE project_id = :project_id "
                "  AND workflow_run_id = :run_id "
                "  AND step_id = :step_id "
                "  AND seq > :after_seq "
                "ORDER BY attempt ASC, seq ASC LIMIT :limit"
            ),
            params,
        ).mappings().all()
    return [_chunk_row_to_dict(r) for r in rows]
