"""Interactive ``@boss`` inline PR-review comment fix loop (BOSSAPP-1546).

Turns an explicit ``@boss`` inline pull-request / merge-request review comment from
GitHub, GitLab, or Azure DevOps into a governed Quick Lane patch-and-verify loop:

1. **Multi-provider parsing**: normalizes GitHub ``pull_request_review_comment``,
   GitLab ``Note Hook`` (``MergeRequest``), Azure DevOps
   ``ms.vss-code.git-pullrequest-comment-event``, or pre-normalized payloads into
   an :class:`InlineReviewComment`.
2. **Trigger & loop safety**: fires ONLY on an explicit word-boundary ``@boss``
   mention (case-insensitive) and ignores bot self-replies and BOSS's own reply
   marker to prevent infinite feedback loops.
3. **Receipt idempotency**: every handled comment produces a canonical ``Receipt``
   keyed by ``pr-loop:<provider>:<repo>:<pr_number>:<comment_id>``; duplicate
   deliveries return the existing receipt with ``duplicate=True`` and execute zero
   duplicate edits, commits, or replies.
4. **Budget governance**: reserves a bounded Quick Lane ``BudgetReservation``
   (default ``$2.00`` / ``2_000_000`` USD micros) before any sandbox execution;
   consumes actual spend on completion or releases on refusal/failure/denial.
5. **Strict file-scope confinement**: proposed patches may touch ONLY the
   commented file (plus optional explicitly allowed sibling test file for that
   module). Any unrelated file, path traversal, or protected path
   (``.github/workflows/*``, ``tests/known-failures/*``, credentials/secrets) is
   refused fail-closed without pushing, releasing unused budget and posting an
   explanation reply.
6. **Transitive regression verification**: runs scoped and transitive tests via an
   injectable :class:`SandboxRunner` before any push. Failing tests block push and
   post executed failure evidence ``E<id>``.
7. **Policy-guarded VCS adapter boundary**: commits/pushes and inline replies flow
   exclusively through :class:`VcsReviewAdapter` (never raw unguarded HTTP/shell
   calls), with structured evidence replies carrying ``E<id>``, commit SHA, scoped
   files, exact test command + pass/fail summary, budget spent, and duration.
8. **Audit trail**: emits ``pr_review_loop.received``,
   ``pr_review_loop.budget_reserved``, ``pr_review_loop.verified``,
   ``pr_review_loop.replied``, ``pr_review_loop.refused``, and
   ``pr_review_loop.failed`` events.
"""
from __future__ import annotations

import hashlib
import json
import posixpath
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Optional, Protocol, Sequence, runtime_checkable
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.engine import Connection

from ..config import Settings
from .budget import BudgetGovernor
from .core import emit_event, make_id
from .receipts import ReceiptService

SUPPORTED_PROVIDERS = frozenset({"github", "gitlab", "azure_devops"})

#: Bounded default Quick Lane budget cap for an interactive @boss PR fix ($2.00).
DEFAULT_QUICK_LANE_CAP_USD_MICROS = 2_000_000

#: Canonical receipt effect kind & budget category.
EFFECT_KIND = "pr_review_loop.fix"
BUDGET_CATEGORY = "pr_review_loop"

#: Hidden HTML marker stamped onto every BOSS reply so self-replies never re-trigger.
BOT_REPLY_MARKER_PREFIX = "<!-- boss:pr-review-loop"

#: Canonical audit event names.
EVENT_RECEIVED = "pr_review_loop.received"
EVENT_BUDGET_RESERVED = "pr_review_loop.budget_reserved"
EVENT_VERIFIED = "pr_review_loop.verified"
EVENT_REPLIED = "pr_review_loop.replied"
EVENT_REFUSED = "pr_review_loop.refused"
EVENT_FAILED = "pr_review_loop.failed"

#: Known bot handles ignored by default to prevent self-reply infinite loops.
DEFAULT_BOT_IDENTITIES = frozenset(
    {
        "boss",
        "boss[bot]",
        "boss-bot",
        "boss-agent",
        "boss-review-bot",
        "boss-sentinel",
        "github-actions[bot]",
        "gitlab-bot",
    }
)

#: Word-boundary, case-insensitive ``@boss`` trigger regex.
#: Rejects emails (``user@boss.com``) and longer handles (``@bossy``, ``@boss-ci``).
_ATBOSS_MENTION_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])@boss(?![A-Za-z0-9_.-])",
    re.IGNORECASE,
)

#: Protected path prefixes / exact names that Quick Lane @boss fixes may NEVER modify.
_PROTECTED_PATH_PREFIXES = (
    ".github/workflows/",
    "tests/known-failures/",
    "tests/known_failures/",
    ".aws/",
    ".ssh/",
    "secrets/",
    "credentials/",
)

_PROTECTED_EXACT_NAMES = frozenset(
    {
        ".env",
        ".gitlab-ci.yml",
        "azure-pipelines.yml",
        "azure-pipelines.yaml",
        "codeowners",
        "id_rsa",
        "id_ed25519",
        "id_ecdsa",
        "id_dsa",
        "tokens.json",
        "credentials.json",
        "secrets.json",
        "secrets.yaml",
        "secrets.yml",
        "self_fix_policy.py",
    }
)

_PROTECTED_EXTENSIONS = (
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".jks",
    ".keystore",
)

_PROTECTED_FILENAME_RE = re.compile(
    r"(^|/)(?:\.env(?:\.[^/]+)?|.*(?:secret|credential|private[_-]?key|service[_-]?account)[^/]*)$",
    re.IGNORECASE,
)

_TEST_FILE_PATTERNS = (
    "test_{stem}{ext}",
    "{stem}_test{ext}",
    "{stem}.test{ext}",
    "{stem}.spec{ext}",
)


# --------------------------------------------------------------------------- #
# Exceptions
# --------------------------------------------------------------------------- #


class PrReviewLoopError(Exception):
    """Base error for the interactive @boss PR-review loop."""


class ReviewCommentParseError(PrReviewLoopError, ValueError):
    """Raised when an incoming provider payload cannot be parsed as an inline PR comment."""


class UnsupportedReviewEventError(ReviewCommentParseError):
    """Raised when a provider webhook is valid JSON but not an inline PR/MR review comment."""


class PolicyViolationError(PrReviewLoopError):
    """Raised when a VCS adapter boundary check rejects an unguarded write."""


# --------------------------------------------------------------------------- #
# Data Models
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class InlineReviewComment:
    """Normalized representation of a single inline PR/MR review comment."""

    provider: str
    repository: str
    pr_number: int
    branch: str
    comment_id: str
    file_path: str
    line: Optional[int]
    diff_hunk: str
    body: str
    author: str
    author_is_bot: bool = False
    thread_id: Optional[str] = None
    event_type: str = ""
    action: str = "created"

    @property
    def dedupe_key(self) -> str:
        return build_dedupe_key(
            self.provider,
            self.repository,
            self.pr_number,
            self.comment_id,
        )

    def to_scope_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "repository": self.repository,
            "pr_number": self.pr_number,
            "branch": self.branch,
            "comment_id": self.comment_id,
            "thread_id": self.thread_id,
            "file_path": self.file_path,
            "line": self.line,
            "author": self.author,
        }


@dataclass(frozen=True)
class ProposedPatch:
    """Candidate Quick Lane patch produced inside the sandbox."""

    summary: str
    changed_files: tuple[str, ...]
    file_contents: dict[str, str] = field(default_factory=dict)
    diff: str = ""
    actual_cost_usd_micros: int = 0
    test_commands: tuple[str, ...] = ()


@dataclass(frozen=True)
class TestVerificationResult:
    """Executed scoped/transitive regression verification result."""

    __test__ = False

    passed: bool
    command: str
    exit_code: int
    output: str
    tests_passed: int = 0
    tests_failed: int = 0
    tests_skipped: int = 0
    duration_seconds: float = 0.0
    transitive_targets: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "command": self.command,
            "exit_code": int(self.exit_code),
            "output": self.output,
            "tests_passed": int(self.tests_passed),
            "tests_failed": int(self.tests_failed),
            "tests_skipped": int(self.tests_skipped),
            "duration_seconds": round(float(self.duration_seconds), 4),
            "transitive_targets": list(self.transitive_targets),
        }


@dataclass(frozen=True)
class ScopeCheckResult:
    """Outcome of strict file-scope confinement evaluation."""

    allowed: bool
    commented_file: str
    allowed_files: tuple[str, ...]
    offending_files: tuple[str, ...] = ()
    protected_files: tuple[str, ...] = ()
    reason: Optional[str] = None
    detail: str = ""


@dataclass(frozen=True)
class CommitPushResult:
    """Result returned by a policy-guarded VCS adapter after committing & pushing."""

    commit_sha: str
    branch: str
    files_changed: tuple[str, ...]
    provider_ref: Optional[str] = None


@dataclass(frozen=True)
class InlineReplyResult:
    """Result returned by a policy-guarded VCS adapter after posting an inline thread reply."""

    reply_id: str
    url: Optional[str] = None
    provider_ref: Optional[str] = None


@dataclass(frozen=True)
class PrReviewLoopResult:
    """Structured outcome returned by :func:`handle_pr_review_event`."""

    status: str
    provider: str
    project_id: str
    dedupe_key: Optional[str] = None
    receipt_id: Optional[str] = None
    duplicate: bool = False
    ignored_reason: Optional[str] = None
    evidence_id: Optional[str] = None
    reservation_id: Optional[str] = None
    budget_status: Optional[str] = None
    budget_spent_usd_micros: int = 0
    commit_sha: Optional[str] = None
    pushed: bool = False
    reply_id: Optional[str] = None
    reply_body: Optional[str] = None
    changed_files: tuple[str, ...] = ()
    verification: Optional[dict[str, Any]] = None
    duration_seconds: float = 0.0
    reason: Optional[str] = None
    error: Optional[str] = None
    instruction: Optional[str] = None
    comment: Optional[dict[str, Any]] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "provider": self.provider,
            "project_id": self.project_id,
            "dedupe_key": self.dedupe_key,
            "receipt_id": self.receipt_id,
            "duplicate": self.duplicate,
            "ignored_reason": self.ignored_reason,
            "evidence_id": self.evidence_id,
            "reservation_id": self.reservation_id,
            "budget_status": self.budget_status,
            "budget_spent_usd_micros": int(self.budget_spent_usd_micros),
            "commit_sha": self.commit_sha,
            "pushed": self.pushed,
            "reply_id": self.reply_id,
            "reply_body": self.reply_body,
            "changed_files": list(self.changed_files),
            "verification": self.verification,
            "duration_seconds": round(float(self.duration_seconds), 4),
            "reason": self.reason,
            "error": self.error,
            "instruction": self.instruction,
            "comment": self.comment,
        }


# --------------------------------------------------------------------------- #
# Protocols / Adapter Boundaries
# --------------------------------------------------------------------------- #


@runtime_checkable
class SandboxRunner(Protocol):
    """Injectable Quick Lane sandbox runner for patching and transitive verification."""

    def propose_patch(
        self,
        comment: InlineReviewComment,
        instruction: str,
        allowed_files: tuple[str, ...],
    ) -> ProposedPatch:
        ...

    def run_tests(
        self,
        comment: InlineReviewComment,
        patch: ProposedPatch,
        test_commands: tuple[str, ...],
    ) -> TestVerificationResult:
        ...


@runtime_checkable
class VcsReviewAdapter(Protocol):
    """Policy-guarded VCS boundary for branch commits and inline thread replies."""

    def commit_and_push(
        self,
        comment: InlineReviewComment,
        patch: ProposedPatch,
        *,
        commit_message: str,
        evidence_id: str,
    ) -> CommitPushResult:
        ...

    def post_inline_reply(
        self,
        comment: InlineReviewComment,
        body: str,
        *,
        evidence_id: str,
    ) -> InlineReplyResult:
        ...


class MockVcsReviewAdapter:
    """Deterministic in-memory VCS adapter for tests and local verification."""

    def __init__(self, *, fail_commit: bool = False, fail_reply: bool = False) -> None:
        self.commits: list[dict[str, Any]] = []
        self.replies: list[dict[str, Any]] = []
        self._fail_commit = fail_commit
        self._fail_reply = fail_reply

    def commit_and_push(
        self,
        comment: InlineReviewComment,
        patch: ProposedPatch,
        *,
        commit_message: str,
        evidence_id: str,
    ) -> CommitPushResult:
        _assert_vcs_write_policy(comment, patch, evidence_id)
        if self._fail_commit:
            raise RuntimeError("Simulated VCS commit failure")
        material = f"{comment.dedupe_key}:{evidence_id}:{len(self.commits)}"
        sha = hashlib.sha256(material.encode("utf-8")).hexdigest()[:40]
        record = {
            "provider": comment.provider,
            "repository": comment.repository,
            "pr_number": comment.pr_number,
            "branch": comment.branch,
            "commit_sha": sha,
            "commit_message": commit_message,
            "files_changed": list(patch.changed_files),
            "evidence_id": evidence_id,
        }
        self.commits.append(record)
        return CommitPushResult(
            commit_sha=sha,
            branch=comment.branch,
            files_changed=tuple(patch.changed_files),
            provider_ref=f"{comment.provider}:{comment.repository}@{sha[:12]}",
        )

    def post_inline_reply(
        self,
        comment: InlineReviewComment,
        body: str,
        *,
        evidence_id: str,
    ) -> InlineReplyResult:
        if not evidence_id or not evidence_id.startswith("E"):
            raise PolicyViolationError("Inline VCS reply requires a canonical E<id> evidence identifier.")
        if self._fail_reply:
            raise RuntimeError("Simulated VCS reply failure")
        reply_id = f"reply_{comment.provider}_{len(self.replies) + 1}"
        url = (
            f"https://{comment.provider}.example/{comment.repository}"
            f"/pull/{comment.pr_number}#comment-{reply_id}"
        )
        self.replies.append(
            {
                "provider": comment.provider,
                "repository": comment.repository,
                "pr_number": comment.pr_number,
                "comment_id": comment.comment_id,
                "thread_id": comment.thread_id,
                "reply_id": reply_id,
                "body": body,
                "evidence_id": evidence_id,
                "url": url,
            }
        )
        return InlineReplyResult(reply_id=reply_id, url=url, provider_ref=reply_id)


class PolicyGuardedVcsReviewAdapter:
    """Routes PR-review loop commits & inline replies through BOSS's existing provider adapters.

    Never executes raw HTTP or subprocess commands directly: every write is validated
    against policy invariants (non-protected scoped paths, canonical ``E<id>`` evidence,
    target branch present) and delegated to the configured provider adapter.
    """

    def __init__(self, provider_adapters: Mapping[str, Any]) -> None:
        self._adapters = dict(provider_adapters)

    def _adapter_for(self, provider: str) -> Any:
        adapter = self._adapters.get(provider)
        if adapter is None:
            raise PolicyViolationError(
                f"No policy-guarded VCS adapter configured for provider {provider!r}."
            )
        return adapter

    def commit_and_push(
        self,
        comment: InlineReviewComment,
        patch: ProposedPatch,
        *,
        commit_message: str,
        evidence_id: str,
    ) -> CommitPushResult:
        _assert_vcs_write_policy(comment, patch, evidence_id)
        adapter = self._adapter_for(comment.provider)
        commit_files_fn = getattr(adapter, "commit_files", None)
        upsert_file_fn = getattr(adapter, "upsert_file", None)
        if not callable(commit_files_fn) and not callable(upsert_file_fn):
            raise PolicyViolationError(
                f"Configured {comment.provider!r} adapter does not expose a governed commit method."
            )
        last_sha = ""
        if callable(commit_files_fn):
            res = commit_files_fn(
                branch=comment.branch,
                files=patch.file_contents,
                message=commit_message,
            )
            last_sha = str(
                getattr(res, "commit_sha", None)
                or (res.get("commit_sha") if isinstance(res, Mapping) else "")
                or ""
            )
        else:
            for path in patch.changed_files:
                res = upsert_file_fn(
                    branch=comment.branch,
                    path=path,
                    content=patch.file_contents.get(path, ""),
                    message=commit_message,
                )
                last_sha = str(
                    getattr(res, "commit_sha", None)
                    or (res.get("commit_sha") if isinstance(res, Mapping) else "")
                    or last_sha
                )
        if not last_sha:
            last_sha = hashlib.sha256(f"{comment.dedupe_key}:{evidence_id}".encode("utf-8")).hexdigest()[:40]
        return CommitPushResult(
            commit_sha=last_sha,
            branch=comment.branch,
            files_changed=tuple(patch.changed_files),
            provider_ref=f"{comment.provider}:{comment.repository}@{last_sha[:12]}",
        )

    def post_inline_reply(
        self,
        comment: InlineReviewComment,
        body: str,
        *,
        evidence_id: str,
    ) -> InlineReplyResult:
        if not evidence_id or not evidence_id.startswith("E"):
            raise PolicyViolationError("Inline VCS reply requires a canonical E<id> evidence identifier.")
        adapter = self._adapter_for(comment.provider)
        reply_fn = (
            getattr(adapter, "reply_to_review_comment", None)
            or getattr(adapter, "post_inline_reply", None)
            or getattr(adapter, "post_issue_comment", None)
        )
        if not callable(reply_fn):
            raise PolicyViolationError(
                f"Configured {comment.provider!r} adapter does not expose a governed reply method."
            )
        res = reply_fn(
            pr_number=comment.pr_number,
            comment_id=comment.comment_id,
            thread_id=comment.thread_id,
            body=body,
        )
        reply_id = str(
            getattr(res, "comment_id", None)
            or getattr(res, "reply_id", None)
            or (res.get("reply_id") or res.get("id") if isinstance(res, Mapping) else "")
            or make_id("reply")
        )
        url = (
            getattr(res, "url", None)
            or (res.get("url") if isinstance(res, Mapping) else None)
        )
        return InlineReplyResult(reply_id=reply_id, url=url, provider_ref=reply_id)


class DefaultDryRunSandboxRunner:
    """Safe deterministic default sandbox runner used for dry-run API probes."""

    def propose_patch(
        self,
        comment: InlineReviewComment,
        instruction: str,
        allowed_files: tuple[str, ...],
    ) -> ProposedPatch:
        target = comment.file_path
        return ProposedPatch(
            summary=f"Dry-run scoped plan for {target}: {instruction[:120]}",
            changed_files=(target,),
            file_contents={target: ""},
            diff=f"--- a/{target}\n+++ b/{target}\n# dry-run scoped plan",
            actual_cost_usd_micros=0,
            test_commands=(f"pytest -q -k {posixpath.splitext(posixpath.basename(target))[0]}",),
        )

    def run_tests(
        self,
        comment: InlineReviewComment,
        patch: ProposedPatch,
        test_commands: tuple[str, ...],
    ) -> TestVerificationResult:
        cmd = test_commands[0] if test_commands else "pytest -q"
        return TestVerificationResult(
            passed=True,
            command=cmd,
            exit_code=0,
            output="dry-run verification (no external side effects executed)",
            tests_passed=1,
            tests_failed=0,
            tests_skipped=0,
            duration_seconds=0.01,
            transitive_targets=tuple(patch.changed_files),
        )


def _assert_vcs_write_policy(
    comment: InlineReviewComment,
    patch: ProposedPatch,
    evidence_id: str,
) -> None:
    if comment.provider not in SUPPORTED_PROVIDERS:
        raise PolicyViolationError(f"Unsupported VCS provider: {comment.provider!r}")
    if not comment.branch.strip():
        raise PolicyViolationError("Cannot push commit without a target PR branch.")
    if not evidence_id or not evidence_id.startswith("E"):
        raise PolicyViolationError("Commit/push requires a canonical E<id> evidence identifier.")
    if not patch.changed_files:
        raise PolicyViolationError("Cannot push an empty patch.")
    for path in patch.changed_files:
        norm = normalize_repo_path(path)
        if not norm or is_protected_path(norm):
            raise PolicyViolationError(f"VCS adapter refused write to protected/invalid path: {path!r}")


# --------------------------------------------------------------------------- #
# Multi-provider Inline Review Comment Parser
# --------------------------------------------------------------------------- #


def build_dedupe_key(provider: str, repository: str, pr_number: int, comment_id: str) -> str:
    """Canonical dedupe key for an interactive ``@boss`` inline PR-review comment."""
    return (
        f"pr-loop:{provider.strip().lower()}:{repository.strip()}"
        f":{int(pr_number)}:{str(comment_id).strip()}"
    )


def normalize_repo_path(path: str) -> str:
    """Normalize a repository-relative path (POSIX slashes, no leading ``/`` or ``./``)."""
    raw = str(path or "").strip().replace("\\", "/")
    if not raw:
        return ""
    while raw.startswith("./"):
        raw = raw[2:]
    while raw.startswith("/"):
        raw = raw[1:]
    parts = [p for p in raw.split("/") if p not in ("", ".")]
    return "/".join(parts)


def _has_path_traversal(path: str) -> bool:
    raw = str(path or "").strip().replace("\\", "/")
    if not raw:
        return True
    parts = raw.split("/")
    return any(part == ".." for part in parts)


def _strip_ref_prefix(ref: str) -> str:
    cleaned = str(ref or "").strip()
    if cleaned.startswith("refs/heads/"):
        return cleaned[len("refs/heads/"):]
    return cleaned


def _coerce_int(value: Any, *, field_name: str, required: bool = True) -> Optional[int]:
    if value is None or value == "":
        if required:
            raise ReviewCommentParseError(f"Missing required integer field: {field_name}")
        return None
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ReviewCommentParseError(f"Invalid integer for {field_name}: {value!r}") from exc


def _is_normalized_payload(payload: Mapping[str, Any]) -> bool:
    return all(
        k in payload
        for k in ("repository", "pr_number", "branch", "comment_id", "file_path", "body")
    )


def _parse_normalized(provider: str, payload: Mapping[str, Any]) -> InlineReviewComment:
    repo = str(payload.get("repository") or "").strip()
    branch = _strip_ref_prefix(str(payload.get("branch") or ""))
    comment_id = str(payload.get("comment_id") or "").strip()
    file_path = normalize_repo_path(str(payload.get("file_path") or ""))
    body = str(payload.get("body") or "")
    author = str(payload.get("author") or "reviewer").strip()
    if not repo or not branch or not comment_id or not file_path:
        raise ReviewCommentParseError(
            "Normalized payload requires non-empty repository, branch, comment_id, and file_path."
        )
    pr_number = _coerce_int(payload.get("pr_number"), field_name="pr_number", required=True)
    line = _coerce_int(payload.get("line"), field_name="line", required=False)
    return InlineReviewComment(
        provider=provider,
        repository=repo,
        pr_number=int(pr_number or 0),
        branch=branch,
        comment_id=comment_id,
        file_path=file_path,
        line=line,
        diff_hunk=str(payload.get("diff_hunk") or ""),
        body=body,
        author=author,
        author_is_bot=bool(payload.get("author_is_bot", False)),
        thread_id=(str(payload["thread_id"]).strip() if payload.get("thread_id") is not None else None),
        event_type=str(payload.get("event_type") or "normalized"),
        action=str(payload.get("action") or "created").strip().lower(),
    )


def _parse_github(payload: Mapping[str, Any]) -> InlineReviewComment:
    comment = payload.get("comment")
    pr = payload.get("pull_request")
    repo = payload.get("repository")
    if not isinstance(comment, Mapping) or not isinstance(pr, Mapping) or not isinstance(repo, Mapping):
        raise ReviewCommentParseError(
            "GitHub pull_request_review_comment payload requires comment, pull_request, and repository objects."
        )
    head = pr.get("head") if isinstance(pr.get("head"), Mapping) else {}
    sender = payload.get("sender") if isinstance(payload.get("sender"), Mapping) else {}
    comment_user = comment.get("user") if isinstance(comment.get("user"), Mapping) else {}

    repository = str(repo.get("full_name") or "").strip()
    branch = _strip_ref_prefix(str(head.get("ref") or ""))
    comment_id = str(comment.get("id") or "").strip()
    file_path = normalize_repo_path(str(comment.get("path") or ""))
    pr_number = _coerce_int(pr.get("number"), field_name="pull_request.number", required=True)
    line_raw = comment.get("line") if comment.get("line") is not None else comment.get("original_line")
    line = _coerce_int(line_raw, field_name="comment.line", required=False)

    if not repository or not branch or not comment_id or not file_path:
        raise ReviewCommentParseError(
            "GitHub payload missing required repository.full_name, pull_request.head.ref, comment.id, or comment.path."
        )

    author = str(comment_user.get("login") or sender.get("login") or "").strip() or "unknown"
    author_type = str(comment_user.get("type") or sender.get("type") or "").strip().lower()
    author_is_bot = author_type == "bot" or author.lower().endswith("[bot]")

    in_reply_to = comment.get("in_reply_to_id")
    thread_id = str(in_reply_to) if in_reply_to is not None else comment_id

    return InlineReviewComment(
        provider="github",
        repository=repository,
        pr_number=int(pr_number or 0),
        branch=branch,
        comment_id=comment_id,
        file_path=file_path,
        line=line,
        diff_hunk=str(comment.get("diff_hunk") or ""),
        body=str(comment.get("body") or ""),
        author=author,
        author_is_bot=author_is_bot,
        thread_id=thread_id,
        event_type="pull_request_review_comment",
        action=str(payload.get("action") or "created").strip().lower(),
    )


def _parse_gitlab(payload: Mapping[str, Any]) -> InlineReviewComment:
    attrs = payload.get("object_attributes")
    mr = payload.get("merge_request")
    project = payload.get("project")
    user = payload.get("user") if isinstance(payload.get("user"), Mapping) else {}
    if not isinstance(attrs, Mapping):
        raise ReviewCommentParseError("GitLab Note Hook payload requires object_attributes.")
    noteable_type = str(attrs.get("noteable_type") or "").strip()
    if noteable_type != "MergeRequest":
        raise UnsupportedReviewEventError(
            f"GitLab Note Hook noteable_type must be 'MergeRequest', got {noteable_type!r}."
        )
    if not isinstance(mr, Mapping) or not isinstance(project, Mapping):
        raise ReviewCommentParseError("GitLab Note Hook requires merge_request and project objects.")

    position = attrs.get("position") if isinstance(attrs.get("position"), Mapping) else {}
    file_raw = position.get("new_path") or position.get("old_path") or ""
    line_raw = position.get("new_line") if position.get("new_line") is not None else position.get("old_line")

    repository = str(project.get("path_with_namespace") or "").strip()
    branch = _strip_ref_prefix(str(mr.get("source_branch") or ""))
    comment_id = str(attrs.get("id") or "").strip()
    file_path = normalize_repo_path(str(file_raw))
    pr_number = _coerce_int(mr.get("iid"), field_name="merge_request.iid", required=True)
    line = _coerce_int(line_raw, field_name="position.new_line", required=False)

    if not repository or not branch or not comment_id or not file_path:
        raise ReviewCommentParseError(
            "GitLab Note Hook missing required project.path_with_namespace, merge_request.source_branch, "
            "object_attributes.id, or position.new_path."
        )

    st_diff = attrs.get("st_diff")
    if isinstance(st_diff, Mapping):
        diff_hunk = str(st_diff.get("diff") or "")
    else:
        diff_hunk = str(st_diff or attrs.get("diff_hunk") or "")

    author = str(user.get("username") or user.get("name") or "").strip() or "unknown"
    author_is_bot = bool(attrs.get("system", False)) or bool(user.get("bot", False)) or author.lower().endswith("[bot]")
    discussion_id = attrs.get("discussion_id")

    return InlineReviewComment(
        provider="gitlab",
        repository=repository,
        pr_number=int(pr_number or 0),
        branch=branch,
        comment_id=comment_id,
        file_path=file_path,
        line=line,
        diff_hunk=diff_hunk,
        body=str(attrs.get("note") if attrs.get("note") is not None else attrs.get("body") or ""),
        author=author,
        author_is_bot=author_is_bot,
        thread_id=str(discussion_id) if discussion_id else comment_id,
        event_type="Note Hook",
        action=str(attrs.get("action") or "created").strip().lower(),
    )


def _parse_azure_devops(payload: Mapping[str, Any]) -> InlineReviewComment:
    event_type = str(payload.get("eventType") or "").strip()
    if event_type and event_type != "ms.vss-code.git-pullrequest-comment-event":
        raise UnsupportedReviewEventError(
            f"Unsupported Azure DevOps eventType: {event_type!r}."
        )
    resource = payload.get("resource") if isinstance(payload.get("resource"), Mapping) else payload
    comment = resource.get("comment")
    pr = resource.get("pullRequest")
    if not isinstance(comment, Mapping) or not isinstance(pr, Mapping):
        raise ReviewCommentParseError(
            "Azure DevOps payload requires resource.comment and resource.pullRequest."
        )

    thread = resource.get("thread") if isinstance(resource.get("thread"), Mapping) else {}
    thread_ctx = (
        thread.get("threadContext")
        if isinstance(thread.get("threadContext"), Mapping)
        else resource.get("threadContext")
        if isinstance(resource.get("threadContext"), Mapping)
        else payload.get("threadContext")
        if isinstance(payload.get("threadContext"), Mapping)
        else {}
    )
    if not isinstance(thread_ctx, Mapping):
        thread_ctx = {}

    repo_obj = (
        pr.get("repository")
        if isinstance(pr.get("repository"), Mapping)
        else resource.get("repository")
        if isinstance(resource.get("repository"), Mapping)
        else payload.get("repository")
        if isinstance(payload.get("repository"), Mapping)
        else {}
    )
    repo_name = str(repo_obj.get("name") or "").strip()
    project_obj = repo_obj.get("project") if isinstance(repo_obj.get("project"), Mapping) else {}
    project_name = str(project_obj.get("name") or "").strip()
    repository = f"{project_name}/{repo_name}" if project_name and repo_name else repo_name

    branch = _strip_ref_prefix(str(pr.get("sourceRefName") or ""))
    pr_number = _coerce_int(pr.get("pullRequestId"), field_name="pullRequest.pullRequestId", required=True)
    comment_id = str(comment.get("id") or "").strip()
    file_path = normalize_repo_path(str(thread_ctx.get("filePath") or ""))

    right_start = thread_ctx.get("rightFileStart") if isinstance(thread_ctx.get("rightFileStart"), Mapping) else {}
    left_start = thread_ctx.get("leftFileStart") if isinstance(thread_ctx.get("leftFileStart"), Mapping) else {}
    line_raw = right_start.get("line") if right_start.get("line") is not None else left_start.get("line")
    line = _coerce_int(line_raw, field_name="threadContext.rightFileStart.line", required=False)

    if not repository or not branch or not comment_id or not file_path:
        raise ReviewCommentParseError(
            "Azure DevOps payload missing required repository.name, pullRequest.sourceRefName, "
            "comment.id, or threadContext.filePath."
        )

    author_obj = comment.get("author") if isinstance(comment.get("author"), Mapping) else {}
    author = (
        str(author_obj.get("uniqueName") or author_obj.get("displayName") or "").strip()
        or "unknown"
    )
    comment_type = str(comment.get("commentType") or "").strip().lower()
    author_is_bot = (
        comment_type == "system"
        or bool(author_obj.get("isContainer", False))
        or author.lower().endswith("[bot]")
    )
    thread_id_raw = thread.get("id") or comment.get("threadId") or resource.get("threadId")
    thread_id = str(thread_id_raw) if thread_id_raw is not None else comment_id

    return InlineReviewComment(
        provider="azure_devops",
        repository=repository,
        pr_number=int(pr_number or 0),
        branch=branch,
        comment_id=comment_id,
        file_path=file_path,
        line=line,
        diff_hunk=str(resource.get("diffHunk") or thread_ctx.get("diffHunk") or ""),
        body=str(comment.get("content") if comment.get("content") is not None else comment.get("body") or ""),
        author=author,
        author_is_bot=author_is_bot,
        thread_id=thread_id,
        event_type=event_type or "ms.vss-code.git-pullrequest-comment-event",
        action="created",
    )


def parse_inline_review_comment(provider: str, payload: Mapping[str, Any]) -> InlineReviewComment:
    """Parse a raw provider webhook or normalized dict into :class:`InlineReviewComment`."""
    prov = str(provider or "").strip().lower()
    if prov not in SUPPORTED_PROVIDERS:
        raise ReviewCommentParseError(
            f"Unsupported VCS provider {provider!r}; expected one of {sorted(SUPPORTED_PROVIDERS)}."
        )
    if not isinstance(payload, Mapping):
        raise ReviewCommentParseError("Webhook payload must be a JSON object.")
    if _is_normalized_payload(payload):
        return _parse_normalized(prov, payload)
    if prov == "github":
        return _parse_github(payload)
    if prov == "gitlab":
        return _parse_gitlab(payload)
    return _parse_azure_devops(payload)


# --------------------------------------------------------------------------- #
# Trigger Detection & Bot Self-Reply Guard
# --------------------------------------------------------------------------- #


def is_bot_self_reply(
    comment: InlineReviewComment,
    *,
    bot_identities: Optional[Sequence[str]] = None,
) -> bool:
    """True when ``comment`` came from a bot account or contains BOSS's own reply marker."""
    if BOT_REPLY_MARKER_PREFIX in (comment.body or ""):
        return True
    if comment.author_is_bot:
        return True
    known = {b.strip().lower() for b in DEFAULT_BOT_IDENTITIES}
    if bot_identities:
        known.update(b.strip().lower() for b in bot_identities if str(b).strip())
    author_norm = (comment.author or "").strip().lower()
    if author_norm in known or author_norm.endswith("[bot]"):
        return True
    return False


def extract_atboss_instruction(body: str) -> Optional[str]:
    """Extract the clean reviewer instruction when an explicit ``@boss`` mention is present.

    Returns ``None`` when no word-boundary ``@boss`` mention appears (or when the
    comment contains no actionable instruction text after removing ``@boss``).
    """
    text_body = str(body or "")
    match = _ATBOSS_MENTION_RE.search(text_body)
    if not match:
        return None
    after = text_body[match.end():].lstrip(" \t:,-—–")
    before = text_body[:match.start()].strip()
    if after.strip():
        # Strip any repeated @boss mentions cleanly while keeping context if present.
        cleaned_after = _ATBOSS_MENTION_RE.sub("", after).strip()
        if before and not re.fullmatch(r"(?:hi|hey|hello|please|pls|cc)?[,:!\s-]*", before, re.IGNORECASE):
            combined = f"{before} {cleaned_after}".strip()
        else:
            combined = cleaned_after
    else:
        combined = _ATBOSS_MENTION_RE.sub("", before).strip()
    cleaned = re.sub(r"[ \t]+", " ", combined).strip()
    return cleaned or None


# --------------------------------------------------------------------------- #
# Strict File-Scope Confinement Guard
# --------------------------------------------------------------------------- #


def is_protected_path(path: str) -> bool:
    """True if ``path`` touches CI workflows, known-failures, credentials, or secrets."""
    if _has_path_traversal(path):
        return True
    norm = normalize_repo_path(path)
    if not norm:
        return True
    lower = norm.lower()
    for prefix in _PROTECTED_PATH_PREFIXES:
        if lower.startswith(prefix) or f"/{prefix}" in lower:
            return True
    base = posixpath.basename(lower)
    if base in _PROTECTED_EXACT_NAMES:
        return True
    if any(base.endswith(ext) for ext in _PROTECTED_EXTENSIONS):
        return True
    if _PROTECTED_FILENAME_RE.search(lower):
        return True
    return False


def _is_sibling_test_for(candidate_norm: str, commented_norm: str) -> bool:
    """Deterministic check: is ``candidate_norm`` a sibling test file for ``commented_norm``?"""
    commented_dir = posixpath.dirname(commented_norm)
    commented_base = posixpath.basename(commented_norm)
    stem, ext = posixpath.splitext(commented_base)
    if not stem or stem.startswith("test_") or stem.endswith("_test") or ".test" in commented_base or ".spec" in commented_base:
        return False
    expected_names = {
        pat.format(stem=stem, ext=ext).lower()
        for pat in _TEST_FILE_PATTERNS
    }
    cand_dir = posixpath.dirname(candidate_norm)
    cand_base = posixpath.basename(candidate_norm).lower()
    if cand_base not in expected_names:
        return False
    # Allow same directory, immediate sibling tests/ subdir, or top-level/package tests/ subdir.
    if cand_dir == commented_dir:
        return True
    if cand_dir == (f"{commented_dir}/tests" if commented_dir else "tests"):
        return True
    parts = commented_dir.split("/") if commented_dir else []
    if parts:
        # e.g. engine/boss_engine/services/foo.py -> engine/tests/test_foo.py or tests/test_foo.py
        if cand_dir in (f"{parts[0]}/tests", "tests"):
            return True
    return False


def validate_patch_scope(
    commented_file: str,
    proposed_files: Sequence[str],
    *,
    allowed_sibling_tests: Optional[Sequence[str]] = None,
    allow_inferred_sibling_tests: bool = True,
) -> ScopeCheckResult:
    """Fail-closed confinement check for a Quick Lane PR-review patch.

    A patch is allowed ONLY when:
    - ``proposed_files`` is non-empty,
    - ZERO files match :func:`is_protected_path` (including ``commented_file`` itself),
    - EVERY file is either ``commented_file`` or an allowed sibling test file for it.
    """
    commented_norm = normalize_repo_path(commented_file)
    explicit_siblings = {
        normalize_repo_path(p)
        for p in (allowed_sibling_tests or ())
        if p and not _has_path_traversal(p) and not is_protected_path(p)
    }
    allowed_set = {commented_norm} | explicit_siblings

    if not proposed_files:
        return ScopeCheckResult(
            allowed=False,
            commented_file=commented_norm,
            allowed_files=tuple(sorted(allowed_set)),
            reason="empty_patch",
            detail="Proposed patch touched zero files.",
        )

    protected_hits: list[str] = []
    offending: list[str] = []

    for raw_path in proposed_files:
        if _has_path_traversal(raw_path):
            protected_hits.append(str(raw_path))
            offending.append(str(raw_path))
            continue
        norm = normalize_repo_path(raw_path)
        if not norm or is_protected_path(norm):
            protected_hits.append(norm or str(raw_path))
            offending.append(norm or str(raw_path))
            continue
        if norm == commented_norm or norm in explicit_siblings:
            continue
        if allow_inferred_sibling_tests and _is_sibling_test_for(norm, commented_norm):
            allowed_set.add(norm)
            continue
        offending.append(norm)

    if protected_hits:
        return ScopeCheckResult(
            allowed=False,
            commented_file=commented_norm,
            allowed_files=tuple(sorted(allowed_set)),
            offending_files=tuple(offending),
            protected_files=tuple(protected_hits),
            reason="protected_path_violation",
            detail=(
                "Refused fail-closed: proposed patch touches protected path(s): "
                + ", ".join(protected_hits)
            ),
        )

    if offending:
        return ScopeCheckResult(
            allowed=False,
            commented_file=commented_norm,
            allowed_files=tuple(sorted(allowed_set)),
            offending_files=tuple(offending),
            reason="out_of_scope_file",
            detail=(
                f"Refused fail-closed: proposed patch touches file(s) outside commented scope "
                f"({commented_norm}): {', '.join(offending)}"
            ),
        )

    return ScopeCheckResult(
        allowed=True,
        commented_file=commented_norm,
        allowed_files=tuple(sorted(allowed_set)),
    )


# --------------------------------------------------------------------------- #
# Evidence Formatting
# --------------------------------------------------------------------------- #


def generate_evidence_id() -> str:
    """Return a canonical ``E<id>`` evidence identifier."""
    return f"E{uuid4().hex[:10].upper()}"


def format_usd_from_micros(micros: int) -> str:
    dollars = float(int(micros or 0)) / 1_000_000.0
    return f"${dollars:.4f}"


def format_evidence_reply(
    *,
    outcome: str,
    evidence_id: str,
    comment: InlineReviewComment,
    changed_files: Sequence[str],
    commit_sha: Optional[str],
    verification: Optional[TestVerificationResult],
    budget_spent_usd_micros: int,
    duration_seconds: float,
    reason: Optional[str] = None,
    summary: Optional[str] = None,
) -> str:
    """Render a structured inline thread reply with canonical ``E<id>`` evidence."""
    marker = f"{BOT_REPLY_MARKER_PREFIX} evidence={evidence_id} dedupe={comment.dedupe_key} -->"
    files_str = ", ".join(f"`{f}`" for f in changed_files) if changed_files else "_none_"

    if outcome == "completed":
        header = f"**BOSS Quick Lane Fix Applied** (`{evidence_id}`)"
    elif outcome == "tests_failed":
        header = f"**BOSS Quick Lane Blocked — Verification Failed (Not Pushed)** (`{evidence_id}`)"
    elif outcome == "refused":
        header = f"**BOSS Quick Lane Refused — Policy Guard (Not Pushed)** (`{evidence_id}`)"
    else:
        header = f"**BOSS Quick Lane Escalated** (`{evidence_id}`)"

    lines = [header, ""]
    if summary:
        lines.append(f"- **Summary:** {summary}")
    if reason:
        lines.append(f"- **Reason:** {reason}")
    lines.append(f"- **Evidence ID:** `{evidence_id}`")
    lines.append(f"- **Commit SHA:** `{commit_sha}`" if commit_sha else "- **Commit SHA:** _none (not pushed)_")
    lines.append(f"- **Scoped Files Changed:** {files_str}")
    if verification is not None:
        verdict = "PASS" if verification.passed else "FAIL"
        counts = (
            f"{verification.tests_passed} passed, "
            f"{verification.tests_failed} failed, "
            f"{verification.tests_skipped} skipped"
        )
        lines.append(f"- **Test Command:** `{verification.command}`")
        lines.append(f"- **Verification:** {verdict} (exit `{verification.exit_code}`, {counts})")
        excerpt = (verification.output or "").strip()
        if excerpt:
            trimmed = excerpt if len(excerpt) <= 800 else excerpt[:800] + "…"
            lines.extend(["", "```text", trimmed, "```"])
    lines.append(
        f"- **Budget Spent:** {format_usd_from_micros(budget_spent_usd_micros)} "
        f"({int(budget_spent_usd_micros)} micros)"
    )
    lines.append(f"- **Duration:** {duration_seconds:.2f}s")
    lines.extend(["", marker])
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Storage / Governance Ports (Postgres default + In-Memory doubles for tests)
# --------------------------------------------------------------------------- #


class InMemoryReceiptStore:
    """In-memory canonical receipt store mirroring :class:`ReceiptService` semantics."""

    def __init__(self) -> None:
        self._by_id: dict[str, dict[str, Any]] = {}
        self._by_key: dict[tuple[str, str], str] = {}

    def get_by_dedupe_key(
        self, connection: Any, org_id: str, dedupe_key: str
    ) -> Optional[dict[str, Any]]:
        rid = self._by_key.get((org_id, dedupe_key))
        return dict(self._by_id[rid]) if rid and rid in self._by_id else None

    def create_or_reuse(
        self,
        connection: Any,
        org_id: str,
        workspace_id: str,
        project_id: str,
        dedupe_key: str,
        effect_kind: str,
        effect_scope: dict[str, Any],
        payload: dict[str, Any],
        created_by_job_id: Optional[str] = None,
        data_boundary: Optional[str] = None,
    ) -> tuple[dict[str, Any], bool]:
        existing = self.get_by_dedupe_key(connection, org_id, dedupe_key)
        if existing is not None:
            return existing, False
        rid = make_id("rcpt")
        now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        record: dict[str, Any] = {
            "id": rid,
            "org_id": org_id,
            "workspace_id": workspace_id,
            "project_id": project_id,
            "dedupe_key": dedupe_key,
            "effect_kind": effect_kind,
            "effect_scope": dict(effect_scope),
            "status": "in_progress",
            "provider_ref": None,
            "created_by_job_id": created_by_job_id,
            "data_boundary": data_boundary or "internal",
            "result": None,
            "error": None,
            "created_at": now_iso,
            "updated_at": now_iso,
        }
        self._by_id[rid] = record
        self._by_key[(org_id, dedupe_key)] = rid
        return dict(record), True

    def mark_succeeded(
        self,
        connection: Any,
        receipt_id: str,
        provider_ref: Optional[str],
        result: dict[str, Any],
    ) -> None:
        rec = self._by_id[receipt_id]
        rec["status"] = "succeeded"
        rec["provider_ref"] = provider_ref
        rec["result"] = dict(result)
        rec["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    def mark_failed(self, connection: Any, receipt_id: str, error: dict[str, Any]) -> None:
        rec = self._by_id[receipt_id]
        rec["status"] = "failed"
        rec["error"] = dict(error)
        rec["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    def list_by_project(
        self,
        connection: Any,
        project_id: str,
        *,
        limit: int = 50,
        provider: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        rows = [
            dict(r)
            for r in reversed(list(self._by_id.values()))
            if r["project_id"] == project_id and r["effect_kind"] == EFFECT_KIND
        ]
        if provider:
            rows = [r for r in rows if (r.get("effect_scope") or {}).get("provider") == provider]
        return rows[: max(1, min(200, int(limit)))]


class InMemoryBudgetGovernor:
    """Deterministic budget governor double matching :class:`BudgetGovernor` reserve/consume/release."""

    def __init__(self, *, allow: bool = True, deny_message: str = "Daily budget cap exceeded.") -> None:
        self.allow = allow
        self.deny_message = deny_message
        self.reservations: dict[str, dict[str, Any]] = {}
        self.consumed: list[dict[str, Any]] = []
        self.released: list[dict[str, Any]] = []

    def reserve(
        self,
        connection: Any,
        project_id: str,
        category: str,
        amount_usd_micros: int,
        reason: str,
        expires_in_minutes: int,
        **kwargs: Any,
    ) -> dict[str, Any]:
        if not self.allow:
            return {
                "status": "denied",
                "reservation_id": None,
                "budget_state": "red",
                "message": self.deny_message,
            }
        res_id = make_id("res")
        self.reservations[res_id] = {
            "id": res_id,
            "project_id": project_id,
            "category": category,
            "amount_usd_micros": int(amount_usd_micros),
            "reason": reason,
            "status": "active",
        }
        return {
            "status": "reserved",
            "reservation_id": res_id,
            "amount_usd_micros": int(amount_usd_micros),
            "budget_state": "green",
            "message": "Reservation active.",
        }

    def consume(
        self,
        connection: Any,
        project_id: str,
        reservation_id: str,
        receipt_id: str,
        category: str,
        skill_or_model_id: str,
        estimated_usd_micros: int,
        actual_usd_micros: Optional[int],
        actor: str,
        **kwargs: Any,
    ) -> dict[str, Any]:
        rec = self.reservations[reservation_id]
        rec["status"] = "consumed"
        rec["actual_usd_micros"] = actual_usd_micros
        rec["receipt_id"] = receipt_id
        self.consumed.append(dict(rec))
        return {
            "status": "consumed",
            "reservation_id": reservation_id,
            "actual_usd_micros": actual_usd_micros,
            "budget_state": "green",
        }

    def release(
        self,
        connection: Any,
        project_id: str,
        reservation_id: str,
        reason: str,
    ) -> dict[str, Any]:
        rec = self.reservations[reservation_id]
        rec["status"] = "released"
        rec["release_reason"] = reason
        self.released.append(dict(rec))
        return {
            "status": "released",
            "reservation_id": reservation_id,
            "budget_state": "green",
            "message": reason,
        }


def _resolve_project_scope(connection: Optional[Connection], project_id: str) -> tuple[str, str]:
    if connection is None:
        return "org_default", "ws_default"
    try:
        row = connection.execute(
            text(
                "SELECT w.org_id, p.workspace_id FROM projects p "
                "JOIN workspaces w ON w.id = p.workspace_id WHERE p.id = :p"
            ),
            {"p": project_id},
        ).mappings().first()
        if row:
            return str(row["org_id"]), str(row["workspace_id"])
    except Exception:  # noqa: BLE001 — fallback for minimal schemas in unit tests
        pass
    return "org_default", "ws_default"


def _emit_audit(
    connection: Optional[Connection],
    project_id: str,
    event_type: str,
    actor: str,
    entity_id: str,
    data: dict[str, Any],
    event_sink: Optional[Callable[[str, str, str, str, dict[str, Any]], Any]] = None,
) -> None:
    if event_sink is not None:
        event_sink(project_id, event_type, actor, entity_id, data)
        return
    if connection is not None:
        emit_event(
            connection,
            project_id,
            event_type,
            actor,
            "pr_review_loop",
            entity_id,
            data,
        )


def _decode_json_field(val: Any) -> dict[str, Any]:
    if isinstance(val, dict):
        return val
    if isinstance(val, str) and val.strip():
        try:
            loaded = json.loads(val)
            return loaded if isinstance(loaded, dict) else {}
        except ValueError:
            return {}
    return {}


def _result_from_existing_receipt(
    existing: Mapping[str, Any],
    comment: InlineReviewComment,
    project_id: str,
) -> PrReviewLoopResult:
    res = _decode_json_field(existing.get("result"))
    err = _decode_json_field(existing.get("error"))
    prior_status = str(res.get("status") or existing.get("status") or "succeeded")
    return PrReviewLoopResult(
        status="duplicate",
        provider=comment.provider,
        project_id=project_id,
        dedupe_key=str(existing.get("dedupe_key") or comment.dedupe_key),
        receipt_id=str(existing.get("id") or ""),
        duplicate=True,
        evidence_id=res.get("evidence_id") or err.get("evidence_id"),
        reservation_id=res.get("reservation_id") or err.get("reservation_id"),
        budget_status=res.get("budget_status") or err.get("budget_status"),
        budget_spent_usd_micros=int(res.get("budget_spent_usd_micros") or 0),
        commit_sha=res.get("commit_sha") or existing.get("provider_ref"),
        pushed=bool(res.get("pushed", False)),
        reply_id=res.get("reply_id") or err.get("reply_id"),
        reply_body=res.get("reply_body") or err.get("reply_body"),
        changed_files=tuple(res.get("changed_files") or ()),
        verification=res.get("verification") or err.get("verification"),
        duration_seconds=float(res.get("duration_seconds") or 0.0),
        reason=f"Duplicate delivery for {comment.dedupe_key} (prior status: {prior_status}).",
        error=err.get("error") or err.get("reason"),
        comment=comment.to_scope_dict(),
    )


# --------------------------------------------------------------------------- #
# Core Orchestrator
# --------------------------------------------------------------------------- #


def handle_pr_review_event(
    connection: Optional[Connection],
    *,
    project_id: str,
    provider: str,
    payload: Mapping[str, Any],
    sandbox_runner: Optional[SandboxRunner] = None,
    vcs_adapter: Optional[VcsReviewAdapter] = None,
    receipt_service: Optional[Any] = None,
    budget_governor: Optional[Any] = None,
    event_sink: Optional[Callable[[str, str, str, str, dict[str, Any]], Any]] = None,
    budget_cap_usd_micros: int = DEFAULT_QUICK_LANE_CAP_USD_MICROS,
    allowed_sibling_tests: Optional[Sequence[str]] = None,
    allow_inferred_sibling_tests: bool = True,
    bot_identities: Optional[Sequence[str]] = None,
    dry_run: bool = False,
    actor: str = "pr_review_loop",
    clock: Callable[[], float] = time.monotonic,
) -> PrReviewLoopResult:
    """Execute the governed interactive ``@boss`` inline PR-review fix loop."""
    t_start = clock()
    comment = parse_inline_review_comment(provider, payload)

    # 1. Ignore deleted comments, bot self-replies, or comments without explicit @boss trigger.
    if comment.action == "deleted":
        return PrReviewLoopResult(
            status="ignored",
            provider=comment.provider,
            project_id=project_id,
            ignored_reason="comment_deleted",
            duration_seconds=max(0.0, clock() - t_start),
            comment=comment.to_scope_dict(),
        )

    if is_bot_self_reply(comment, bot_identities=bot_identities):
        return PrReviewLoopResult(
            status="ignored",
            provider=comment.provider,
            project_id=project_id,
            ignored_reason="bot_self_reply",
            duration_seconds=max(0.0, clock() - t_start),
            comment=comment.to_scope_dict(),
        )

    instruction = extract_atboss_instruction(comment.body)
    if not instruction:
        return PrReviewLoopResult(
            status="ignored",
            provider=comment.provider,
            project_id=project_id,
            ignored_reason="no_atboss_mention",
            duration_seconds=max(0.0, clock() - t_start),
            comment=comment.to_scope_dict(),
        )

    # 2. Resolve services and tenant scope.
    receipts = receipt_service or ReceiptService()
    governor = budget_governor or BudgetGovernor(Settings())
    runner = sandbox_runner or DefaultDryRunSandboxRunner()
    vcs = vcs_adapter or MockVcsReviewAdapter()
    org_id, workspace_id = _resolve_project_scope(connection, project_id)
    dedupe_key = comment.dedupe_key

    # 3. Canonical receipt & idempotency check (zero duplicate effects).
    receipt, created = receipts.create_or_reuse(
        connection,
        org_id,
        workspace_id,
        project_id,
        dedupe_key,
        EFFECT_KIND,
        comment.to_scope_dict(),
        {
            "provider": comment.provider,
            "repository": comment.repository,
            "pr_number": comment.pr_number,
            "comment_id": comment.comment_id,
            "file_path": comment.file_path,
            "line": comment.line,
            "instruction": instruction,
            "dry_run": dry_run,
        },
        data_boundary="internal",
    )
    receipt_id = str(receipt["id"])

    if not created:
        return _result_from_existing_receipt(receipt, comment, project_id)

    _emit_audit(
        connection,
        project_id,
        EVENT_RECEIVED,
        actor,
        receipt_id,
        {
            "dedupe_key": dedupe_key,
            "provider": comment.provider,
            "repository": comment.repository,
            "pr_number": comment.pr_number,
            "comment_id": comment.comment_id,
            "file_path": comment.file_path,
            "line": comment.line,
            "author": comment.author,
            "dry_run": dry_run,
        },
        event_sink=event_sink,
    )

    # 4. Budget reservation BEFORE any sandbox execution.
    cap_micros = max(0, int(budget_cap_usd_micros))
    reservation = governor.reserve(
        connection,
        project_id,
        BUDGET_CATEGORY,
        cap_micros,
        f"pr_review_loop:{dedupe_key}",
        15,
    )
    res_status = str(reservation.get("status") or "")
    reservation_id = (
        str(reservation.get("reservation_id") or reservation.get("id") or "") or None
    )

    if res_status != "reserved" or not reservation_id:
        denial_msg = str(reservation.get("message") or "Budget reservation denied.")
        elapsed = max(0.0, clock() - t_start)
        receipts.mark_failed(
            connection,
            receipt_id,
            {
                "status": "budget_denied",
                "reason": "budget_denied",
                "error": denial_msg,
                "budget_status": "denied",
                "duration_seconds": round(elapsed, 4),
            },
        )
        _emit_audit(
            connection,
            project_id,
            EVENT_REFUSED,
            actor,
            receipt_id,
            {
                "dedupe_key": dedupe_key,
                "reason": "budget_denied",
                "message": denial_msg,
                "requested_usd_micros": cap_micros,
            },
            event_sink=event_sink,
        )
        return PrReviewLoopResult(
            status="budget_denied",
            provider=comment.provider,
            project_id=project_id,
            dedupe_key=dedupe_key,
            receipt_id=receipt_id,
            reservation_id=reservation_id,
            budget_status="denied",
            budget_spent_usd_micros=0,
            pushed=False,
            duration_seconds=elapsed,
            reason=denial_msg,
            error=denial_msg,
            instruction=instruction,
            comment=comment.to_scope_dict(),
        )

    _emit_audit(
        connection,
        project_id,
        EVENT_BUDGET_RESERVED,
        actor,
        receipt_id,
        {
            "dedupe_key": dedupe_key,
            "reservation_id": reservation_id,
            "amount_usd_micros": cap_micros,
            "category": BUDGET_CATEGORY,
        },
        event_sink=event_sink,
    )

    evidence_id = generate_evidence_id()

    def _safe_release(reason_text: str) -> None:
        if reservation_id:
            governor.release(connection, project_id, reservation_id, reason_text)

    # Fail-closed check if the commented file itself is protected before even invoking sandbox.
    if is_protected_path(comment.file_path):
        elapsed = max(0.0, clock() - t_start)
        refusal_reason = (
            f"Refused fail-closed: commented path `{comment.file_path}` is protected "
            "and cannot be modified by Quick Lane @boss fixes."
        )
        _safe_release("protected_commented_path")
        reply_body = format_evidence_reply(
            outcome="refused",
            evidence_id=evidence_id,
            comment=comment,
            changed_files=(),
            commit_sha=None,
            verification=None,
            budget_spent_usd_micros=0,
            duration_seconds=elapsed,
            reason=refusal_reason,
        )
        reply_res: Optional[InlineReplyResult] = None
        if not dry_run:
            reply_res = vcs.post_inline_reply(comment, reply_body, evidence_id=evidence_id)
            _emit_audit(
                connection,
                project_id,
                EVENT_REPLIED,
                actor,
                receipt_id,
                {
                    "evidence_id": evidence_id,
                    "reply_id": reply_res.reply_id,
                    "outcome": "refused",
                },
                event_sink=event_sink,
            )
        receipts.mark_failed(
            connection,
            receipt_id,
            {
                "status": "refused",
                "reason": "protected_path_violation",
                "error": refusal_reason,
                "evidence_id": evidence_id,
                "reservation_id": reservation_id,
                "budget_status": "released",
                "reply_id": reply_res.reply_id if reply_res else None,
                "reply_body": reply_body,
                "duration_seconds": round(elapsed, 4),
            },
        )
        _emit_audit(
            connection,
            project_id,
            EVENT_REFUSED,
            actor,
            receipt_id,
            {
                "dedupe_key": dedupe_key,
                "evidence_id": evidence_id,
                "reason": "protected_path_violation",
                "protected_files": [comment.file_path],
            },
            event_sink=event_sink,
        )
        return PrReviewLoopResult(
            status="refused",
            provider=comment.provider,
            project_id=project_id,
            dedupe_key=dedupe_key,
            receipt_id=receipt_id,
            evidence_id=evidence_id,
            reservation_id=reservation_id,
            budget_status="released",
            budget_spent_usd_micros=0,
            pushed=False,
            reply_id=reply_res.reply_id if reply_res else None,
            reply_body=reply_body,
            duration_seconds=elapsed,
            reason=refusal_reason,
            error=refusal_reason,
            instruction=instruction,
            comment=comment.to_scope_dict(),
        )

    # 5. Propose scoped patch inside the Quick Lane sandbox.
    allowed_hint = tuple(
        sorted(
            {comment.file_path}
            | {
                normalize_repo_path(p)
                for p in (allowed_sibling_tests or ())
                if p and not is_protected_path(p)
            }
        )
    )
    try:
        patch = runner.propose_patch(comment, instruction, allowed_hint)
    except Exception as exc:  # noqa: BLE001 — fail visibly, never silently drop
        elapsed = max(0.0, clock() - t_start)
        err_msg = f"Sandbox patch generation failed: {type(exc).__name__}: {exc}"
        _safe_release("sandbox_patch_failed")
        receipts.mark_failed(
            connection,
            receipt_id,
            {
                "status": "failed",
                "reason": "sandbox_patch_failed",
                "error": err_msg,
                "evidence_id": evidence_id,
                "reservation_id": reservation_id,
                "budget_status": "released",
                "duration_seconds": round(elapsed, 4),
            },
        )
        _emit_audit(
            connection,
            project_id,
            EVENT_FAILED,
            actor,
            receipt_id,
            {
                "dedupe_key": dedupe_key,
                "evidence_id": evidence_id,
                "stage": "propose_patch",
                "error": err_msg,
            },
            event_sink=event_sink,
        )
        return PrReviewLoopResult(
            status="failed",
            provider=comment.provider,
            project_id=project_id,
            dedupe_key=dedupe_key,
            receipt_id=receipt_id,
            evidence_id=evidence_id,
            reservation_id=reservation_id,
            budget_status="released",
            budget_spent_usd_micros=0,
            pushed=False,
            duration_seconds=elapsed,
            reason="sandbox_patch_failed",
            error=err_msg,
            instruction=instruction,
            comment=comment.to_scope_dict(),
        )

    # 6. Strict File-Scope Confinement Guard (fail-closed BEFORE tests or push).
    scope_check = validate_patch_scope(
        comment.file_path,
        patch.changed_files,
        allowed_sibling_tests=allowed_sibling_tests,
        allow_inferred_sibling_tests=allow_inferred_sibling_tests,
    )
    if not scope_check.allowed:
        elapsed = max(0.0, clock() - t_start)
        _safe_release(scope_check.reason or "scope_violation")
        reply_body = format_evidence_reply(
            outcome="refused",
            evidence_id=evidence_id,
            comment=comment,
            changed_files=patch.changed_files,
            commit_sha=None,
            verification=None,
            budget_spent_usd_micros=0,
            duration_seconds=elapsed,
            reason=scope_check.detail,
            summary=patch.summary,
        )
        reply_res = None
        if not dry_run:
            reply_res = vcs.post_inline_reply(comment, reply_body, evidence_id=evidence_id)
            _emit_audit(
                connection,
                project_id,
                EVENT_REPLIED,
                actor,
                receipt_id,
                {
                    "evidence_id": evidence_id,
                    "reply_id": reply_res.reply_id,
                    "outcome": "refused",
                },
                event_sink=event_sink,
            )
        receipts.mark_failed(
            connection,
            receipt_id,
            {
                "status": "refused",
                "reason": scope_check.reason,
                "error": scope_check.detail,
                "evidence_id": evidence_id,
                "reservation_id": reservation_id,
                "budget_status": "released",
                "offending_files": list(scope_check.offending_files),
                "protected_files": list(scope_check.protected_files),
                "reply_id": reply_res.reply_id if reply_res else None,
                "reply_body": reply_body,
                "duration_seconds": round(elapsed, 4),
            },
        )
        _emit_audit(
            connection,
            project_id,
            EVENT_REFUSED,
            actor,
            receipt_id,
            {
                "dedupe_key": dedupe_key,
                "evidence_id": evidence_id,
                "reason": scope_check.reason,
                "detail": scope_check.detail,
                "offending_files": list(scope_check.offending_files),
                "protected_files": list(scope_check.protected_files),
            },
            event_sink=event_sink,
        )
        return PrReviewLoopResult(
            status="refused",
            provider=comment.provider,
            project_id=project_id,
            dedupe_key=dedupe_key,
            receipt_id=receipt_id,
            evidence_id=evidence_id,
            reservation_id=reservation_id,
            budget_status="released",
            budget_spent_usd_micros=0,
            pushed=False,
            reply_id=reply_res.reply_id if reply_res else None,
            reply_body=reply_body,
            changed_files=tuple(patch.changed_files),
            duration_seconds=elapsed,
            reason=scope_check.detail,
            error=scope_check.detail,
            instruction=instruction,
            comment=comment.to_scope_dict(),
        )

    # 7. Run scoped & transitive regression verification before any push.
    try:
        verification = runner.run_tests(comment, patch, patch.test_commands)
    except Exception as exc:  # noqa: BLE001 — fail visibly and release reservation
        elapsed = max(0.0, clock() - t_start)
        err_msg = f"Transitive verification runner failed: {type(exc).__name__}: {exc}"
        _safe_release("verification_runner_error")
        receipts.mark_failed(
            connection,
            receipt_id,
            {
                "status": "failed",
                "reason": "verification_runner_error",
                "error": err_msg,
                "evidence_id": evidence_id,
                "reservation_id": reservation_id,
                "budget_status": "released",
                "duration_seconds": round(elapsed, 4),
            },
        )
        _emit_audit(
            connection,
            project_id,
            EVENT_FAILED,
            actor,
            receipt_id,
            {
                "dedupe_key": dedupe_key,
                "evidence_id": evidence_id,
                "stage": "run_tests",
                "error": err_msg,
            },
            event_sink=event_sink,
        )
        return PrReviewLoopResult(
            status="failed",
            provider=comment.provider,
            project_id=project_id,
            dedupe_key=dedupe_key,
            receipt_id=receipt_id,
            evidence_id=evidence_id,
            reservation_id=reservation_id,
            budget_status="released",
            budget_spent_usd_micros=0,
            pushed=False,
            changed_files=tuple(patch.changed_files),
            duration_seconds=elapsed,
            reason="verification_runner_error",
            error=err_msg,
            instruction=instruction,
            comment=comment.to_scope_dict(),
        )

    _emit_audit(
        connection,
        project_id,
        EVENT_VERIFIED,
        actor,
        receipt_id,
        {
            "dedupe_key": dedupe_key,
            "evidence_id": evidence_id,
            "passed": verification.passed,
            "command": verification.command,
            "exit_code": verification.exit_code,
            "tests_passed": verification.tests_passed,
            "tests_failed": verification.tests_failed,
            "transitive_targets": list(verification.transitive_targets),
        },
        event_sink=event_sink,
    )

    if not verification.passed:
        elapsed = max(0.0, clock() - t_start)
        _safe_release("transitive_tests_failed")
        fail_reason = (
            f"Transitive verification failed (exit {verification.exit_code}) — "
            "commit was NOT pushed; escalated with executed failure evidence."
        )
        reply_body = format_evidence_reply(
            outcome="tests_failed",
            evidence_id=evidence_id,
            comment=comment,
            changed_files=patch.changed_files,
            commit_sha=None,
            verification=verification,
            budget_spent_usd_micros=0,
            duration_seconds=elapsed,
            reason=fail_reason,
            summary=patch.summary,
        )
        reply_res = None
        if not dry_run:
            reply_res = vcs.post_inline_reply(comment, reply_body, evidence_id=evidence_id)
            _emit_audit(
                connection,
                project_id,
                EVENT_REPLIED,
                actor,
                receipt_id,
                {
                    "evidence_id": evidence_id,
                    "reply_id": reply_res.reply_id,
                    "outcome": "tests_failed",
                },
                event_sink=event_sink,
            )
        receipts.mark_failed(
            connection,
            receipt_id,
            {
                "status": "tests_failed",
                "reason": "transitive_tests_failed",
                "error": fail_reason,
                "evidence_id": evidence_id,
                "reservation_id": reservation_id,
                "budget_status": "released",
                "pushed": False,
                "changed_files": list(patch.changed_files),
                "verification": verification.to_dict(),
                "reply_id": reply_res.reply_id if reply_res else None,
                "reply_body": reply_body,
                "duration_seconds": round(elapsed, 4),
            },
        )
        _emit_audit(
            connection,
            project_id,
            EVENT_FAILED,
            actor,
            receipt_id,
            {
                "dedupe_key": dedupe_key,
                "evidence_id": evidence_id,
                "reason": "transitive_tests_failed",
                "command": verification.command,
                "exit_code": verification.exit_code,
            },
            event_sink=event_sink,
        )
        return PrReviewLoopResult(
            status="tests_failed",
            provider=comment.provider,
            project_id=project_id,
            dedupe_key=dedupe_key,
            receipt_id=receipt_id,
            evidence_id=evidence_id,
            reservation_id=reservation_id,
            budget_status="released",
            budget_spent_usd_micros=0,
            commit_sha=None,
            pushed=False,
            reply_id=reply_res.reply_id if reply_res else None,
            reply_body=reply_body,
            changed_files=tuple(patch.changed_files),
            verification=verification.to_dict(),
            duration_seconds=elapsed,
            reason=fail_reason,
            error=fail_reason,
            instruction=instruction,
            comment=comment.to_scope_dict(),
        )

    # 8. Dry-run short-circuit (verified without mutating remote VCS).
    if dry_run:
        elapsed = max(0.0, clock() - t_start)
        _safe_release("dry_run_complete")
        reply_body = format_evidence_reply(
            outcome="completed",
            evidence_id=evidence_id,
            comment=comment,
            changed_files=patch.changed_files,
            commit_sha=None,
            verification=verification,
            budget_spent_usd_micros=0,
            duration_seconds=elapsed,
            summary=patch.summary,
            reason="Dry run verified; no commit pushed or reply posted.",
        )
        receipts.mark_succeeded(
            connection,
            receipt_id,
            None,
            {
                "status": "dry_run",
                "evidence_id": evidence_id,
                "reservation_id": reservation_id,
                "budget_status": "released",
                "budget_spent_usd_micros": 0,
                "pushed": False,
                "changed_files": list(patch.changed_files),
                "verification": verification.to_dict(),
                "reply_body": reply_body,
                "duration_seconds": round(elapsed, 4),
            },
        )
        return PrReviewLoopResult(
            status="dry_run",
            provider=comment.provider,
            project_id=project_id,
            dedupe_key=dedupe_key,
            receipt_id=receipt_id,
            evidence_id=evidence_id,
            reservation_id=reservation_id,
            budget_status="released",
            budget_spent_usd_micros=0,
            commit_sha=None,
            pushed=False,
            reply_body=reply_body,
            changed_files=tuple(patch.changed_files),
            verification=verification.to_dict(),
            duration_seconds=elapsed,
            reason="Dry run completed without pushing.",
            instruction=instruction,
            comment=comment.to_scope_dict(),
        )

    # 9. Commit/push via policy-guarded VCS adapter, settle actual budget, post evidence reply.
    commit_message = (
        f"fix(pr-{comment.pr_number}): apply @boss review fix ({evidence_id})\n\n"
        f"Comment: {comment.dedupe_key}\n"
        f"File: {comment.file_path}\n"
        f"Evidence: {evidence_id}"
    )
    try:
        push_res = vcs.commit_and_push(
            comment,
            patch,
            commit_message=commit_message,
            evidence_id=evidence_id,
        )
    except Exception as exc:  # noqa: BLE001 — release budget and surface failure visibly
        elapsed = max(0.0, clock() - t_start)
        err_msg = f"VCS commit/push failed: {type(exc).__name__}: {exc}"
        _safe_release("vcs_commit_failed")
        receipts.mark_failed(
            connection,
            receipt_id,
            {
                "status": "failed",
                "reason": "vcs_commit_failed",
                "error": err_msg,
                "evidence_id": evidence_id,
                "reservation_id": reservation_id,
                "budget_status": "released",
                "duration_seconds": round(elapsed, 4),
            },
        )
        _emit_audit(
            connection,
            project_id,
            EVENT_FAILED,
            actor,
            receipt_id,
            {
                "dedupe_key": dedupe_key,
                "evidence_id": evidence_id,
                "stage": "commit_and_push",
                "error": err_msg,
            },
            event_sink=event_sink,
        )
        return PrReviewLoopResult(
            status="failed",
            provider=comment.provider,
            project_id=project_id,
            dedupe_key=dedupe_key,
            receipt_id=receipt_id,
            evidence_id=evidence_id,
            reservation_id=reservation_id,
            budget_status="released",
            budget_spent_usd_micros=0,
            pushed=False,
            changed_files=tuple(patch.changed_files),
            verification=verification.to_dict(),
            duration_seconds=elapsed,
            reason="vcs_commit_failed",
            error=err_msg,
            instruction=instruction,
            comment=comment.to_scope_dict(),
        )

    actual_spend = max(0, int(patch.actual_cost_usd_micros))
    governor.consume(
        connection,
        project_id,
        reservation_id,
        receipt_id,
        BUDGET_CATEGORY,
        "quick_lane.pr_review_loop",
        cap_micros,
        actual_spend,
        actor,
    )

    elapsed = max(0.0, clock() - t_start)
    reply_body = format_evidence_reply(
        outcome="completed",
        evidence_id=evidence_id,
        comment=comment,
        changed_files=push_res.files_changed,
        commit_sha=push_res.commit_sha,
        verification=verification,
        budget_spent_usd_micros=actual_spend,
        duration_seconds=elapsed,
        summary=patch.summary,
    )
    reply_res = vcs.post_inline_reply(comment, reply_body, evidence_id=evidence_id)

    _emit_audit(
        connection,
        project_id,
        EVENT_REPLIED,
        actor,
        receipt_id,
        {
            "dedupe_key": dedupe_key,
            "evidence_id": evidence_id,
            "commit_sha": push_res.commit_sha,
            "reply_id": reply_res.reply_id,
            "changed_files": list(push_res.files_changed),
            "budget_spent_usd_micros": actual_spend,
            "duration_seconds": round(elapsed, 4),
        },
        event_sink=event_sink,
    )

    receipt_payload = {
        "status": "completed",
        "evidence_id": evidence_id,
        "reservation_id": reservation_id,
        "budget_status": "consumed",
        "budget_spent_usd_micros": actual_spend,
        "commit_sha": push_res.commit_sha,
        "pushed": True,
        "reply_id": reply_res.reply_id,
        "reply_url": reply_res.url,
        "reply_body": reply_body,
        "changed_files": list(push_res.files_changed),
        "verification": verification.to_dict(),
        "duration_seconds": round(elapsed, 4),
        "instruction": instruction,
    }
    receipts.mark_succeeded(
        connection,
        receipt_id,
        push_res.commit_sha,
        receipt_payload,
    )

    return PrReviewLoopResult(
        status="completed",
        provider=comment.provider,
        project_id=project_id,
        dedupe_key=dedupe_key,
        receipt_id=receipt_id,
        duplicate=False,
        evidence_id=evidence_id,
        reservation_id=reservation_id,
        budget_status="consumed",
        budget_spent_usd_micros=actual_spend,
        commit_sha=push_res.commit_sha,
        pushed=True,
        reply_id=reply_res.reply_id,
        reply_body=reply_body,
        changed_files=tuple(push_res.files_changed),
        verification=verification.to_dict(),
        duration_seconds=elapsed,
        instruction=instruction,
        comment=comment.to_scope_dict(),
    )


# --------------------------------------------------------------------------- #
# Run History Query
# --------------------------------------------------------------------------- #


def _format_receipt_run(row: Mapping[str, Any]) -> dict[str, Any]:
    scope = _decode_json_field(row.get("effect_scope"))
    res = _decode_json_field(row.get("result"))
    err = _decode_json_field(row.get("error"))
    created_at = row.get("created_at")
    updated_at = row.get("updated_at")
    return {
        "receipt_id": str(row.get("id") or ""),
        "project_id": str(row.get("project_id") or ""),
        "dedupe_key": str(row.get("dedupe_key") or ""),
        "receipt_status": str(row.get("status") or ""),
        "status": str(res.get("status") or err.get("status") or row.get("status") or ""),
        "provider": scope.get("provider"),
        "repository": scope.get("repository"),
        "pr_number": scope.get("pr_number"),
        "branch": scope.get("branch"),
        "comment_id": scope.get("comment_id"),
        "file_path": scope.get("file_path"),
        "line": scope.get("line"),
        "author": scope.get("author"),
        "evidence_id": res.get("evidence_id") or err.get("evidence_id"),
        "commit_sha": res.get("commit_sha") or row.get("provider_ref"),
        "pushed": bool(res.get("pushed", False)),
        "reply_id": res.get("reply_id") or err.get("reply_id"),
        "changed_files": list(res.get("changed_files") or err.get("changed_files") or []),
        "budget_status": res.get("budget_status") or err.get("budget_status"),
        "budget_spent_usd_micros": int(res.get("budget_spent_usd_micros") or 0),
        "duration_seconds": float(res.get("duration_seconds") or err.get("duration_seconds") or 0.0),
        "verification": res.get("verification") or err.get("verification"),
        "error": err.get("error") or err.get("reason"),
        "created_at": created_at.isoformat() if hasattr(created_at, "isoformat") else created_at,
        "updated_at": updated_at.isoformat() if hasattr(updated_at, "isoformat") else updated_at,
    }


def list_pr_review_loop_runs(
    connection: Optional[Connection],
    *,
    project_id: str,
    limit: int = 50,
    provider: Optional[str] = None,
    receipt_service: Optional[Any] = None,
) -> list[dict[str, Any]]:
    """List recent ``@boss`` PR-review loop receipts/runs scoped strictly to ``project_id``."""
    bounded_limit = max(1, min(200, int(limit)))
    prov_filter = str(provider).strip().lower() if provider else None

    if isinstance(receipt_service, InMemoryReceiptStore):
        rows = receipt_service.list_by_project(
            connection, project_id, limit=bounded_limit, provider=prov_filter
        )
        return [_format_receipt_run(r) for r in rows]

    if connection is None:
        return []

    where = "project_id = :project_id AND effect_kind = :effect_kind"
    params: dict[str, Any] = {
        "project_id": project_id,
        "effect_kind": EFFECT_KIND,
        "limit": bounded_limit,
    }
    if prov_filter:
        where += " AND effect_scope->>'provider' = :provider"
        params["provider"] = prov_filter

    rows = connection.execute(
        text(
            f"""
            SELECT id, project_id, dedupe_key, effect_kind, effect_scope, status,
                   provider_ref, result, error, created_at, updated_at
            FROM receipts
            WHERE {where}
            ORDER BY created_at DESC, id DESC
            LIMIT :limit
            """
        ),
        params,
    ).mappings().all()
    return [_format_receipt_run(dict(r)) for r in rows]
