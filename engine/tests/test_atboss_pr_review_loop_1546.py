"""Comprehensive tests for BOSSAPP-1546: Interactive ``@boss`` inline PR-review fix loop.

Covers:
- Multi-provider inline review comment parsing & end-to-end Quick Lane fix -> verify ->
  commit -> evidence reply for GitHub, GitLab, and Azure DevOps (plus normalized payloads).
- Explicit word-boundary ``@boss`` trigger detection and bot self-reply loop prevention
  (zero budget reserved, zero receipts, zero sandbox/VCS actions).
- Canonical ``Receipt`` idempotency (``pr-loop:<provider>:<repo>:<pr_number>:<comment_id>``):
  duplicate deliveries return the existing receipt with ``duplicate=True`` and execute
  zero duplicate commits or replies.
- Bounded ``BudgetReservation`` governance: denial blocks execution before sandbox runs;
  failures and refusals release the reservation; success consumes actual spend.
- Strict file-scope confinement guard: permits commented file + sibling test file;
  refuses unrelated files, path traversal, and protected paths (``.github/workflows/*``,
  ``tests/known-failures/*``, credentials/secrets) fail-closed without pushing.
- Transitive regression verification: failing tests block push and post executed failure
  evidence ``E<id>``.
- Policy-guarded ``VcsReviewAdapter`` boundary & structured audit trail events.
- API router permission decorators (``@permit``), FastAPI mounting in ``apps.api.app.main``,
  and HTTP endpoint round-trip tests.
"""
from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Optional

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from apps.api.app.routers import pr_review_loop as pr_loop_router_mod
from boss_engine.identity import P, Scope, access_of
from boss_engine.services.pr_review_loop import (
    BOT_REPLY_MARKER_PREFIX,
    DEFAULT_QUICK_LANE_CAP_USD_MICROS,
    EVENT_BUDGET_RESERVED,
    EVENT_FAILED,
    EVENT_RECEIVED,
    EVENT_REFUSED,
    EVENT_REPLIED,
    EVENT_VERIFIED,
    InMemoryBudgetGovernor,
    InMemoryReceiptStore,
    InlineReviewComment,
    MockVcsReviewAdapter,
    PolicyGuardedVcsReviewAdapter,
    PolicyViolationError,
    ProposedPatch,
    ReviewCommentParseError,
    TestVerificationResult,
    UnsupportedReviewEventError,
    build_dedupe_key,
    extract_atboss_instruction,
    handle_pr_review_event,
    is_protected_path,
    list_pr_review_loop_runs,
    parse_inline_review_comment,
    validate_patch_scope,
)


# --------------------------------------------------------------------------- #
# Sample Provider Payloads
# --------------------------------------------------------------------------- #


def _github_payload(
    *,
    body: str = "@boss handle empty list gracefully before dividing",
    path: str = "src/billing/calc.py",
    line: int = 42,
    comment_id: int = 99101,
    pr_number: int = 17,
    branch: str = "feat/billing-calc",
    repo: str = "acme/payments",
    sender_login: str = "alice",
    sender_type: str = "User",
    action: str = "created",
) -> dict[str, Any]:
    return {
        "action": action,
        "comment": {
            "id": comment_id,
            "body": body,
            "path": path,
            "line": line,
            "original_line": line,
            "diff_hunk": "@@ -40,5 +40,6 @@ def average(items):\n+    return sum(items) / len(items)",
            "user": {"login": sender_login, "type": sender_type},
        },
        "pull_request": {
            "number": pr_number,
            "head": {"ref": branch},
        },
        "repository": {
            "full_name": repo,
        },
        "sender": {
            "login": sender_login,
            "type": sender_type,
        },
    }


def _gitlab_payload(
    *,
    note: str = "Hey @BOSS, guard against missing currency code here",
    new_path: str = "app/services/fx.py",
    new_line: int = 88,
    comment_id: int = 55201,
    mr_iid: int = 23,
    source_branch: str = "fix/fx-rates",
    repo: str = "acme/platform/fx-service",
    username: str = "bob",
    noteable_type: str = "MergeRequest",
    system: bool = False,
) -> dict[str, Any]:
    return {
        "object_kind": "note",
        "event_type": "Note Hook",
        "user": {"username": username, "name": "Bob Reviewer"},
        "project": {"path_with_namespace": repo},
        "merge_request": {
            "iid": mr_iid,
            "source_branch": source_branch,
        },
        "object_attributes": {
            "id": comment_id,
            "note": note,
            "noteable_type": noteable_type,
            "discussion_id": "disc_abc123",
            "system": system,
            "position": {
                "new_path": new_path,
                "new_line": new_line,
            },
            "st_diff": {"diff": "@@ -85,3 +85,4 @@ def convert(code):"},
        },
    }


def _azure_devops_payload(
    *,
    content: str = "@boss: normalize trailing slash in route matcher",
    file_path: str = "/services/router/matcher.py",
    line: int = 19,
    comment_id: int = 77301,
    pr_id: int = 31,
    source_ref: str = "refs/heads/feature/matcher",
    repo_name: str = "edge-router",
    project_name: str = "CoreNet",
    author: str = "carol@acme.com",
    comment_type: str = "text",
) -> dict[str, Any]:
    return {
        "eventType": "ms.vss-code.git-pullrequest-comment-event",
        "resource": {
            "comment": {
                "id": comment_id,
                "content": content,
                "commentType": comment_type,
                "author": {"uniqueName": author, "displayName": "Carol"},
            },
            "thread": {
                "id": 9001,
                "threadContext": {
                    "filePath": file_path,
                    "rightFileStart": {"line": line, "offset": 1},
                },
            },
            "pullRequest": {
                "pullRequestId": pr_id,
                "sourceRefName": source_ref,
                "repository": {
                    "name": repo_name,
                    "project": {"name": project_name},
                },
            },
        },
    }


# --------------------------------------------------------------------------- #
# Deterministic Sandbox Runner Double
# --------------------------------------------------------------------------- #


class StubSandboxRunner:
    def __init__(
        self,
        *,
        changed_files: Optional[tuple[str, ...]] = None,
        actual_cost_usd_micros: int = 185_000,
        test_passed: bool = True,
        test_command: str = "pytest -q tests/test_calc.py tests/test_billing_transitive.py",
        test_output: str = "4 passed in 0.21s",
        tests_passed: int = 4,
        tests_failed: int = 0,
        raise_on_patch: Optional[Exception] = None,
        raise_on_tests: Optional[Exception] = None,
    ) -> None:
        self.changed_files = changed_files
        self.actual_cost_usd_micros = actual_cost_usd_micros
        self.test_passed = test_passed
        self.test_command = test_command
        self.test_output = test_output
        self.tests_passed = tests_passed
        self.tests_failed = tests_failed
        self.raise_on_patch = raise_on_patch
        self.raise_on_tests = raise_on_tests
        self.patch_calls: list[dict[str, Any]] = []
        self.test_calls: list[dict[str, Any]] = []

    def propose_patch(
        self,
        comment: InlineReviewComment,
        instruction: str,
        allowed_files: tuple[str, ...],
    ) -> ProposedPatch:
        self.patch_calls.append(
            {
                "comment": comment,
                "instruction": instruction,
                "allowed_files": allowed_files,
            }
        )
        if self.raise_on_patch is not None:
            raise self.raise_on_patch
        files = self.changed_files if self.changed_files is not None else (comment.file_path,)
        return ProposedPatch(
            summary=f"Applied review fix for {comment.file_path}: {instruction}",
            changed_files=files,
            file_contents={f: f"# patched: {instruction}\n" for f in files},
            diff=f"--- a/{comment.file_path}\n+++ b/{comment.file_path}\n+# fix",
            actual_cost_usd_micros=self.actual_cost_usd_micros,
            test_commands=(self.test_command,),
        )

    def run_tests(
        self,
        comment: InlineReviewComment,
        patch: ProposedPatch,
        test_commands: tuple[str, ...],
    ) -> TestVerificationResult:
        self.test_calls.append({"comment": comment, "patch": patch, "commands": test_commands})
        if self.raise_on_tests is not None:
            raise self.raise_on_tests
        return TestVerificationResult(
            passed=self.test_passed,
            command=self.test_command,
            exit_code=0 if self.test_passed else 1,
            output=self.test_output,
            tests_passed=self.tests_passed,
            tests_failed=self.tests_failed,
            tests_skipped=0,
            duration_seconds=0.21,
            transitive_targets=("tests/test_calc.py", "tests/test_billing_transitive.py"),
        )


def _new_audit_collector():
    events: list[dict[str, Any]] = []

    def _sink(project_id: str, event_type: str, actor: str, entity_id: str, data: dict[str, Any]):
        events.append(
            {
                "project_id": project_id,
                "event_type": event_type,
                "actor": actor,
                "entity_id": entity_id,
                "data": data,
            }
        )

    return events, _sink


# --------------------------------------------------------------------------- #
# 1. Multi-Provider Parsing & End-to-End Quick Lane Loop
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("provider", "payload_fn", "expected_repo", "expected_pr", "expected_branch", "expected_file", "expected_line", "expected_cid"),
    [
        (
            "github",
            _github_payload,
            "acme/payments",
            17,
            "feat/billing-calc",
            "src/billing/calc.py",
            42,
            "99101",
        ),
        (
            "gitlab",
            _gitlab_payload,
            "acme/platform/fx-service",
            23,
            "fix/fx-rates",
            "app/services/fx.py",
            88,
            "55201",
        ),
        (
            "azure_devops",
            _azure_devops_payload,
            "CoreNet/edge-router",
            31,
            "feature/matcher",
            "services/router/matcher.py",
            19,
            "77301",
        ),
    ],
)
def test_all_three_providers_parse_and_complete_end_to_end(
    provider: str,
    payload_fn,
    expected_repo: str,
    expected_pr: int,
    expected_branch: str,
    expected_file: str,
    expected_line: int,
    expected_cid: str,
):
    payload = payload_fn()
    parsed = parse_inline_review_comment(provider, payload)
    assert parsed.provider == provider
    assert parsed.repository == expected_repo
    assert parsed.pr_number == expected_pr
    assert parsed.branch == expected_branch
    assert parsed.file_path == expected_file
    assert parsed.line == expected_line
    assert parsed.comment_id == expected_cid
    assert parsed.dedupe_key == f"pr-loop:{provider}:{expected_repo}:{expected_pr}:{expected_cid}"

    receipts = InMemoryReceiptStore()
    governor = InMemoryBudgetGovernor(allow=True)
    sandbox = StubSandboxRunner(actual_cost_usd_micros=250_000)
    vcs = MockVcsReviewAdapter()
    events, sink = _new_audit_collector()

    result = handle_pr_review_event(
        None,
        project_id="prj_demo",
        provider=provider,
        payload=payload,
        sandbox_runner=sandbox,
        vcs_adapter=vcs,
        receipt_service=receipts,
        budget_governor=governor,
        event_sink=sink,
    )

    assert result.status == "completed"
    assert result.duplicate is False
    assert result.pushed is True
    assert result.commit_sha is not None and len(result.commit_sha) == 40
    assert result.evidence_id is not None and result.evidence_id.startswith("E")
    assert result.dedupe_key == build_dedupe_key(provider, expected_repo, expected_pr, expected_cid)
    assert result.budget_status == "consumed"
    assert result.budget_spent_usd_micros == 250_000
    assert result.changed_files == (expected_file,)

    # VCS boundary received exactly 1 commit and 1 inline evidence reply
    assert len(vcs.commits) == 1
    assert vcs.commits[0]["branch"] == expected_branch
    assert vcs.commits[0]["files_changed"] == [expected_file]
    assert len(vcs.replies) == 1
    reply_body = vcs.replies[0]["body"]
    assert result.evidence_id in reply_body
    assert result.commit_sha in reply_body
    assert expected_file in reply_body
    assert sandbox.test_command in reply_body
    assert "4 passed" in reply_body
    assert "$0.2500" in reply_body
    assert BOT_REPLY_MARKER_PREFIX in reply_body

    # Budget reserved & consumed
    assert len(governor.consumed) == 1
    assert governor.consumed[0]["actual_usd_micros"] == 250_000
    assert len(governor.released) == 0

    # Full audit trail emitted
    emitted_types = [e["event_type"] for e in events]
    assert emitted_types == [
        EVENT_RECEIVED,
        EVENT_BUDGET_RESERVED,
        EVENT_VERIFIED,
        EVENT_REPLIED,
    ]


def test_gitlab_non_merge_request_note_rejected():
    payload = _gitlab_payload(noteable_type="Issue")
    with pytest.raises(UnsupportedReviewEventError):
        parse_inline_review_comment("gitlab", payload)

    with pytest.raises(ReviewCommentParseError):
        parse_inline_review_comment("bitbucket", {})


def test_normalized_payload_accepted():
    parsed = parse_inline_review_comment(
        "github",
        {
            "repository": "acme/web",
            "pr_number": 9,
            "branch": "refs/heads/fix/typo",
            "comment_id": "c_42",
            "file_path": "./web/index.ts",
            "line": 12,
            "body": "@boss fix typo",
            "author": "dana",
        },
    )
    assert parsed.branch == "fix/typo"
    assert parsed.file_path == "web/index.ts"
    assert parsed.dedupe_key == "pr-loop:github:acme/web:9:c_42"


# --------------------------------------------------------------------------- #
# 2. Trigger Detection & Bot Self-Reply Prevention
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "comment_body",
    [
        "Looks good to me, minor nit on naming.",
        "Contact support@boss.com if this rate limit fires.",
        "@bossy please check this line",
        "@boss-ci rerun",
        "@boss",
        "   @BOSS:   ",
    ],
)
def test_non_atboss_comments_are_ignored_with_zero_side_effects(comment_body: str):
    assert extract_atboss_instruction(comment_body) is None

    receipts = InMemoryReceiptStore()
    governor = InMemoryBudgetGovernor(allow=True)
    sandbox = StubSandboxRunner()
    vcs = MockVcsReviewAdapter()
    events, sink = _new_audit_collector()

    res = handle_pr_review_event(
        None,
        project_id="prj_demo",
        provider="github",
        payload=_github_payload(body=comment_body),
        sandbox_runner=sandbox,
        vcs_adapter=vcs,
        receipt_service=receipts,
        budget_governor=governor,
        event_sink=sink,
    )

    assert res.status == "ignored"
    assert res.ignored_reason == "no_atboss_mention"
    assert res.receipt_id is None
    assert res.reservation_id is None
    assert len(governor.reservations) == 0
    assert len(sandbox.patch_calls) == 0
    assert len(vcs.commits) == 0
    assert len(vcs.replies) == 0
    assert len(events) == 0


def test_bot_self_replies_and_marker_replies_are_ignored_preventing_loops():
    receipts = InMemoryReceiptStore()
    governor = InMemoryBudgetGovernor(allow=True)
    sandbox = StubSandboxRunner()
    vcs = MockVcsReviewAdapter()

    # Case A: GitHub Bot sender type
    res_bot_type = handle_pr_review_event(
        None,
        project_id="prj_demo",
        provider="github",
        payload=_github_payload(
            body="@boss fix loop",
            sender_login="boss[bot]",
            sender_type="Bot",
        ),
        sandbox_runner=sandbox,
        vcs_adapter=vcs,
        receipt_service=receipts,
        budget_governor=governor,
    )
    assert res_bot_type.status == "ignored"
    assert res_bot_type.ignored_reason == "bot_self_reply"

    # Case B: Human PAT posting BOSS's own reply containing the loop-guard marker
    res_marker = handle_pr_review_event(
        None,
        project_id="prj_demo",
        provider="github",
        payload=_github_payload(
            body=f"@boss applied fix\n{BOT_REPLY_MARKER_PREFIX} evidence=E1234567890 -->",
            sender_login="human_pat_user",
            sender_type="User",
        ),
        sandbox_runner=sandbox,
        vcs_adapter=vcs,
        receipt_service=receipts,
        budget_governor=governor,
    )
    assert res_marker.status == "ignored"
    assert res_marker.ignored_reason == "bot_self_reply"

    # Case C: GitLab system note
    res_gl_system = handle_pr_review_event(
        None,
        project_id="prj_demo",
        provider="gitlab",
        payload=_gitlab_payload(note="@boss system update", system=True),
        sandbox_runner=sandbox,
        vcs_adapter=vcs,
        receipt_service=receipts,
        budget_governor=governor,
    )
    assert res_gl_system.status == "ignored"
    assert res_gl_system.ignored_reason == "bot_self_reply"

    assert len(governor.reservations) == 0
    assert len(sandbox.patch_calls) == 0
    assert len(vcs.commits) == 0
    assert len(vcs.replies) == 0


# --------------------------------------------------------------------------- #
# 3. Receipt Idempotency (Duplicate Webhook Delivery)
# --------------------------------------------------------------------------- #


def test_duplicate_webhook_delivery_returns_existing_receipt_with_zero_duplicate_effects():
    receipts = InMemoryReceiptStore()
    governor = InMemoryBudgetGovernor(allow=True)
    sandbox = StubSandboxRunner()
    vcs = MockVcsReviewAdapter()
    payload = _github_payload(comment_id=888111)

    first = handle_pr_review_event(
        None,
        project_id="prj_demo",
        provider="github",
        payload=payload,
        sandbox_runner=sandbox,
        vcs_adapter=vcs,
        receipt_service=receipts,
        budget_governor=governor,
    )
    assert first.status == "completed"
    assert first.duplicate is False

    second = handle_pr_review_event(
        None,
        project_id="prj_demo",
        provider="github",
        payload=payload,
        sandbox_runner=sandbox,
        vcs_adapter=vcs,
        receipt_service=receipts,
        budget_governor=governor,
    )
    assert second.status == "duplicate"
    assert second.duplicate is True
    assert second.receipt_id == first.receipt_id
    assert second.dedupe_key == first.dedupe_key
    assert second.evidence_id == first.evidence_id
    assert second.commit_sha == first.commit_sha
    assert second.reply_id == first.reply_id

    # Zero duplicate sandbox runs, budget reservations, commits, or replies
    assert len(sandbox.patch_calls) == 1
    assert len(sandbox.test_calls) == 1
    assert len(governor.reservations) == 1
    assert len(vcs.commits) == 1
    assert len(vcs.replies) == 1


# --------------------------------------------------------------------------- #
# 4. Budget Reservation Denial & Release on Failure
# --------------------------------------------------------------------------- #


def test_budget_denial_blocks_execution_before_sandbox_runs():
    receipts = InMemoryReceiptStore()
    governor = InMemoryBudgetGovernor(allow=False, deny_message="Daily cap $5.00 exhausted.")
    sandbox = StubSandboxRunner()
    vcs = MockVcsReviewAdapter()
    events, sink = _new_audit_collector()

    res = handle_pr_review_event(
        None,
        project_id="prj_demo",
        provider="github",
        payload=_github_payload(),
        sandbox_runner=sandbox,
        vcs_adapter=vcs,
        receipt_service=receipts,
        budget_governor=governor,
        event_sink=sink,
    )

    assert res.status == "budget_denied"
    assert res.budget_status == "denied"
    assert res.pushed is False
    assert "Daily cap" in (res.reason or "")
    assert len(sandbox.patch_calls) == 0
    assert len(sandbox.test_calls) == 0
    assert len(vcs.commits) == 0
    assert len(vcs.replies) == 0
    assert [e["event_type"] for e in events] == [EVENT_RECEIVED, EVENT_REFUSED]


def test_sandbox_failure_releases_budget_reservation_and_records_failure():
    receipts = InMemoryReceiptStore()
    governor = InMemoryBudgetGovernor(allow=True)
    sandbox = StubSandboxRunner(raise_on_patch=RuntimeError("sandbox container OOM"))
    vcs = MockVcsReviewAdapter()
    events, sink = _new_audit_collector()

    res = handle_pr_review_event(
        None,
        project_id="prj_demo",
        provider="github",
        payload=_github_payload(),
        sandbox_runner=sandbox,
        vcs_adapter=vcs,
        receipt_service=receipts,
        budget_governor=governor,
        event_sink=sink,
    )

    assert res.status == "failed"
    assert res.budget_status == "released"
    assert res.pushed is False
    assert "sandbox container OOM" in (res.error or "")
    assert len(governor.released) == 1
    assert len(governor.consumed) == 0
    assert len(vcs.commits) == 0
    assert [e["event_type"] for e in events] == [
        EVENT_RECEIVED,
        EVENT_BUDGET_RESERVED,
        EVENT_FAILED,
    ]


# --------------------------------------------------------------------------- #
# 5. Strict File-Scope Confinement Guard
# --------------------------------------------------------------------------- #


def test_scope_guard_allows_commented_file_and_sibling_test_file():
    ok_same = validate_patch_scope("src/billing/calc.py", ["src/billing/calc.py"])
    assert ok_same.allowed is True

    ok_inferred_sibling = validate_patch_scope(
        "src/billing/calc.py",
        ["src/billing/calc.py", "tests/test_calc.py"],
    )
    assert ok_inferred_sibling.allowed is True

    ok_explicit_sibling = validate_patch_scope(
        "src/billing/calc.py",
        ["src/billing/calc.py", "tests/billing_regression_suite.py"],
        allowed_sibling_tests=["tests/billing_regression_suite.py"],
    )
    assert ok_explicit_sibling.allowed is True


@pytest.mark.parametrize(
    ("bad_path", "expected_reason"),
    [
        ("src/auth/permissions.py", "out_of_scope_file"),
        (".github/workflows/ci.yml", "protected_path_violation"),
        ("tests/known-failures/engine.txt", "protected_path_violation"),
        (".env.production", "protected_path_violation"),
        ("secrets/api_credentials.json", "protected_path_violation"),
        ("../outside_repo.py", "protected_path_violation"),
    ],
)
def test_scope_confinement_refuses_unrelated_and_protected_paths_fail_closed(
    bad_path: str,
    expected_reason: str,
):
    check = validate_patch_scope("src/billing/calc.py", ["src/billing/calc.py", bad_path])
    assert check.allowed is False
    assert check.reason == expected_reason

    receipts = InMemoryReceiptStore()
    governor = InMemoryBudgetGovernor(allow=True)
    sandbox = StubSandboxRunner(changed_files=("src/billing/calc.py", bad_path))
    vcs = MockVcsReviewAdapter()
    events, sink = _new_audit_collector()

    res = handle_pr_review_event(
        None,
        project_id="prj_demo",
        provider="github",
        payload=_github_payload(path="src/billing/calc.py"),
        sandbox_runner=sandbox,
        vcs_adapter=vcs,
        receipt_service=receipts,
        budget_governor=governor,
        event_sink=sink,
    )

    assert res.status == "refused"
    assert res.pushed is False
    assert res.commit_sha is None
    assert res.budget_status == "released"
    assert res.evidence_id is not None and res.evidence_id.startswith("E")
    assert len(governor.released) == 1
    assert len(governor.consumed) == 0
    assert len(sandbox.test_calls) == 0  # blocked before tests & push
    assert len(vcs.commits) == 0
    assert len(vcs.replies) == 1
    assert bad_path in vcs.replies[0]["body"]
    assert res.evidence_id in vcs.replies[0]["body"]
    assert EVENT_REFUSED in [e["event_type"] for e in events]


def test_comment_directly_on_protected_workflow_file_refused_before_sandbox():
    assert is_protected_path(".github/workflows/deploy.yml") is True
    assert is_protected_path("tests/known-failures/api.json") is True

    receipts = InMemoryReceiptStore()
    governor = InMemoryBudgetGovernor(allow=True)
    sandbox = StubSandboxRunner()
    vcs = MockVcsReviewAdapter()

    res = handle_pr_review_event(
        None,
        project_id="prj_demo",
        provider="github",
        payload=_github_payload(path=".github/workflows/deploy.yml"),
        sandbox_runner=sandbox,
        vcs_adapter=vcs,
        receipt_service=receipts,
        budget_governor=governor,
    )

    assert res.status == "refused"
    assert res.pushed is False
    assert res.budget_status == "released"
    assert len(sandbox.patch_calls) == 0
    assert len(vcs.commits) == 0
    assert len(vcs.replies) == 1


# --------------------------------------------------------------------------- #
# 6. Transitive Regression Test Failures Block Push & Post Evidence
# --------------------------------------------------------------------------- #


def test_failing_transitive_regression_tests_refuse_push_and_post_evidence():
    receipts = InMemoryReceiptStore()
    governor = InMemoryBudgetGovernor(allow=True)
    sandbox = StubSandboxRunner(
        test_passed=False,
        test_command="pytest -q tests/test_calc.py tests/test_invoice_totals.py",
        test_output="FAILED tests/test_invoice_totals.py::test_zero_items - ZeroDivisionError",
        tests_passed=3,
        tests_failed=1,
    )
    vcs = MockVcsReviewAdapter()
    events, sink = _new_audit_collector()

    res = handle_pr_review_event(
        None,
        project_id="prj_demo",
        provider="gitlab",
        payload=_gitlab_payload(),
        sandbox_runner=sandbox,
        vcs_adapter=vcs,
        receipt_service=receipts,
        budget_governor=governor,
        event_sink=sink,
    )

    assert res.status == "tests_failed"
    assert res.pushed is False
    assert res.commit_sha is None
    assert res.budget_status == "released"
    assert res.evidence_id is not None and res.evidence_id.startswith("E")
    assert res.verification is not None
    assert res.verification["passed"] is False
    assert res.verification["exit_code"] == 1

    # Never pushes broken commit; posts executed failure evidence E<id>
    assert len(vcs.commits) == 0
    assert len(vcs.replies) == 1
    reply = vcs.replies[0]["body"]
    assert res.evidence_id in reply
    assert "Not Pushed" in reply
    assert "pytest -q tests/test_calc.py tests/test_invoice_totals.py" in reply
    assert "ZeroDivisionError" in reply
    assert len(governor.released) == 1
    assert len(governor.consumed) == 0

    emitted_types = [e["event_type"] for e in events]
    assert EVENT_VERIFIED in emitted_types
    assert EVENT_FAILED in emitted_types
    assert EVENT_REPLIED in emitted_types


# --------------------------------------------------------------------------- #
# 7. Policy-Guarded VCS Adapter Boundary & Run History Listing
# --------------------------------------------------------------------------- #


def test_policy_guarded_vcs_adapter_rejects_protected_writes_and_delegates_valid():
    class FakeGitHubProvider:
        def __init__(self) -> None:
            self.committed: list[dict[str, Any]] = []
            self.replied: list[dict[str, Any]] = []

        def commit_files(self, *, branch: str, files: dict[str, str], message: str) -> dict[str, str]:
            self.committed.append({"branch": branch, "files": files, "message": message})
            return {"commit_sha": "a" * 40}

        def reply_to_review_comment(
            self, *, pr_number: int, comment_id: str, thread_id: Optional[str], body: str
        ) -> dict[str, str]:
            self.replied.append({"pr_number": pr_number, "comment_id": comment_id, "body": body})
            return {"reply_id": "gh_rep_1", "url": "https://github.com/acme/payments/pull/17#r1"}

    fake_gh = FakeGitHubProvider()
    guarded = PolicyGuardedVcsReviewAdapter({"github": fake_gh})
    comment = parse_inline_review_comment("github", _github_payload())

    # Rejects protected path even if called directly
    with pytest.raises(PolicyViolationError):
        guarded.commit_and_push(
            comment,
            ProposedPatch(summary="bad", changed_files=(".github/workflows/ci.yml",)),
            commit_message="bad",
            evidence_id="E1234567890",
        )

    # Rejects missing canonical E<id>
    with pytest.raises(PolicyViolationError):
        guarded.post_inline_reply(comment, "hello", evidence_id="invalid")

    # Delegates valid write cleanly
    push = guarded.commit_and_push(
        comment,
        ProposedPatch(
            summary="good",
            changed_files=("src/billing/calc.py",),
            file_contents={"src/billing/calc.py": "# ok\n"},
        ),
        commit_message="fix: ok",
        evidence_id="E1234567890",
    )
    assert push.commit_sha == "a" * 40
    assert len(fake_gh.committed) == 1

    rep = guarded.post_inline_reply(comment, "verified", evidence_id="E1234567890")
    assert rep.reply_id == "gh_rep_1"
    assert len(fake_gh.replied) == 1


def test_list_runs_scopes_by_project_and_provider():
    receipts = InMemoryReceiptStore()
    governor = InMemoryBudgetGovernor(allow=True)
    sandbox = StubSandboxRunner()
    vcs = MockVcsReviewAdapter()

    handle_pr_review_event(
        None,
        project_id="prj_alpha",
        provider="github",
        payload=_github_payload(comment_id=1),
        sandbox_runner=sandbox,
        vcs_adapter=vcs,
        receipt_service=receipts,
        budget_governor=governor,
    )
    handle_pr_review_event(
        None,
        project_id="prj_alpha",
        provider="gitlab",
        payload=_gitlab_payload(comment_id=2),
        sandbox_runner=sandbox,
        vcs_adapter=vcs,
        receipt_service=receipts,
        budget_governor=governor,
    )
    handle_pr_review_event(
        None,
        project_id="prj_beta",
        provider="azure_devops",
        payload=_azure_devops_payload(comment_id=3),
        sandbox_runner=sandbox,
        vcs_adapter=vcs,
        receipt_service=receipts,
        budget_governor=governor,
    )

    alpha_all = list_pr_review_loop_runs(None, project_id="prj_alpha", receipt_service=receipts)
    assert len(alpha_all) == 2
    assert {r["provider"] for r in alpha_all} == {"github", "gitlab"}

    alpha_gl = list_pr_review_loop_runs(
        None, project_id="prj_alpha", provider="gitlab", receipt_service=receipts
    )
    assert len(alpha_gl) == 1
    assert alpha_gl[0]["provider"] == "gitlab"
    assert alpha_gl[0]["evidence_id"].startswith("E")

    beta_all = list_pr_review_loop_runs(None, project_id="prj_beta", receipt_service=receipts)
    assert len(beta_all) == 1
    assert beta_all[0]["provider"] == "azure_devops"


# --------------------------------------------------------------------------- #
# 8. API Route Permissions, Mounting & HTTP Round-Trip
# --------------------------------------------------------------------------- #


def test_api_router_permission_decorators_and_main_app_mounting():
    post_access = access_of(pr_loop_router_mod.post_pr_review_loop_event)
    assert post_access is not None
    assert post_access.permission == P.WORKFLOW_RUN_START.value
    assert post_access.scope == Scope.project(body="project_id")

    get_access = access_of(pr_loop_router_mod.get_pr_review_loop_runs)
    assert get_access is not None
    assert get_access.permission == P.WORKFLOW_RUN_READ.value
    assert get_access.scope == Scope.project(query="project_id")

    # Verify routes are mounted on the real FastAPI app
    from apps.api.app.main import app as main_app

    route_map = {
        (tuple(sorted(r.methods or ())), r.path): r
        for r in main_app.router.routes
        if hasattr(r, "methods") and hasattr(r, "path")
    }
    assert (("POST",), "/v1/pr-review-loop/events") in route_map
    assert (("GET",), "/v1/pr-review-loop/runs") in route_map


def test_api_endpoints_http_round_trip(monkeypatch: pytest.MonkeyPatch):
    receipts = InMemoryReceiptStore()
    governor = InMemoryBudgetGovernor(allow=True)
    sandbox = StubSandboxRunner()
    vcs = MockVcsReviewAdapter()

    @contextmanager
    def _fake_begin(_engine):
        yield None

    monkeypatch.setattr(pr_loop_router_mod, "get_engine", lambda _s=None: object())
    monkeypatch.setattr(pr_loop_router_mod, "begin", _fake_begin)

    orig_handle = pr_loop_router_mod.handle_pr_review_event
    orig_list = pr_loop_router_mod.list_pr_review_loop_runs

    def _patched_handle(conn, **kwargs):
        kwargs.setdefault("sandbox_runner", sandbox)
        kwargs.setdefault("vcs_adapter", vcs)
        kwargs.setdefault("receipt_service", receipts)
        kwargs.setdefault("budget_governor", governor)
        return orig_handle(conn, **kwargs)

    def _patched_list(conn, **kwargs):
        kwargs.setdefault("receipt_service", receipts)
        return orig_list(conn, **kwargs)

    monkeypatch.setattr(pr_loop_router_mod, "handle_pr_review_event", _patched_handle)
    monkeypatch.setattr(pr_loop_router_mod, "list_pr_review_loop_runs", _patched_list)

    test_app = FastAPI()
    test_app.include_router(pr_loop_router_mod.router)
    client = TestClient(test_app)

    # POST valid GitHub @boss event
    resp = client.post(
        "/v1/pr-review-loop/events",
        json={
            "provider": "github",
            "project_id": "prj_http",
            "payload": _github_payload(comment_id=555),
            "dry_run": False,
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "completed"
    assert body["dedupe_key"] == "pr-loop:github:acme/payments:17:555"
    assert body["evidence_id"].startswith("E")
    assert body["pushed"] is True

    # GET runs lists the recorded run
    list_resp = client.get("/v1/pr-review-loop/runs", params={"project_id": "prj_http"})
    assert list_resp.status_code == 200
    list_body = list_resp.json()
    assert list_body["total"] == 1
    assert list_body["items"][0]["receipt_id"] == body["receipt_id"]

    # POST malformed payload -> 422
    bad_resp = client.post(
        "/v1/pr-review-loop/events",
        json={
            "provider": "gitlab",
            "project_id": "prj_http",
            "payload": {"object_attributes": {"noteable_type": "Issue"}},
        },
    )
    assert bad_resp.status_code == 422
    assert DEFAULT_QUICK_LANE_CAP_USD_MICROS == 2_000_000


def test_dry_run_verifies_without_pushing_and_releases_budget():
    receipts = InMemoryReceiptStore()
    governor = InMemoryBudgetGovernor(allow=True)
    sandbox = StubSandboxRunner(changed_files=("src/billing/calc.py", "tests/test_calc.py"))
    vcs = MockVcsReviewAdapter()

    res = handle_pr_review_event(
        None,
        project_id="prj_dry",
        provider="github",
        payload=_github_payload(comment_id=7771),
        sandbox_runner=sandbox,
        vcs_adapter=vcs,
        receipt_service=receipts,
        budget_governor=governor,
        dry_run=True,
    )
    assert res.status == "dry_run"
    assert res.pushed is False
    assert res.commit_sha is None
    assert res.budget_status == "released"
    assert res.evidence_id is not None and res.evidence_id.startswith("E")
    assert res.changed_files == ("src/billing/calc.py", "tests/test_calc.py")
    assert len(vcs.commits) == 0
    assert len(vcs.replies) == 0
    assert len(governor.released) == 1
    assert len(governor.consumed) == 0


def test_vcs_commit_failure_releases_budget_and_emits_failed_event():
    receipts = InMemoryReceiptStore()
    governor = InMemoryBudgetGovernor(allow=True)
    sandbox = StubSandboxRunner()
    vcs = MockVcsReviewAdapter(fail_commit=True)
    events, sink = _new_audit_collector()

    res = handle_pr_review_event(
        None,
        project_id="prj_err",
        provider="azure_devops",
        payload=_azure_devops_payload(comment_id=9901),
        sandbox_runner=sandbox,
        vcs_adapter=vcs,
        receipt_service=receipts,
        budget_governor=governor,
        event_sink=sink,
    )
    assert res.status == "failed"
    assert res.pushed is False
    assert res.budget_status == "released"
    assert "Simulated VCS commit failure" in (res.error or "")
    assert len(governor.released) == 1
    assert len(governor.consumed) == 0
    assert EVENT_FAILED in [e["event_type"] for e in events]


def test_deleted_github_comment_ignored():
    receipts = InMemoryReceiptStore()
    governor = InMemoryBudgetGovernor(allow=True)
    res = handle_pr_review_event(
        None,
        project_id="prj_del",
        provider="github",
        payload=_github_payload(action="deleted"),
        receipt_service=receipts,
        budget_governor=governor,
    )
    assert res.status == "ignored"
    assert res.ignored_reason == "comment_deleted"
    assert len(governor.reservations) == 0

