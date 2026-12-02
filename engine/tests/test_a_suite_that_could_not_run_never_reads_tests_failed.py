"""A SUITE THAT COULD NOT RUN HERE NEVER READS "TESTS FAILED" (laptop chain, 2026-12-01).

crun_954c6a59 took the config-only lane (code_task.config_only_lane fired: the remediation and
its validator were there). What leaked was the REPORTING: the repository's suite
(`go vet ./... && go test ./...`) is kept as the regression seat (PR #436), it failed on a Go
module download, and the gate rightly judged "nothing broke" UNKNOWN (`old_tests.state:
unknown`) — but the stored `tests_passed: false` was what the PR's Tests line, its Test evidence
("❌ Failed") and the change's header ("Tests failed") read. They all read one function now
(test_evidence.suite_unknown).
"""
from __future__ import annotations

from boss_engine.services import change_review, pr_description, test_evidence

# PROVEN by the base compare (PR #441 review): the base failed the same way, recorded
# `pre_existing` with the couldn't-run words. An UNPROVEN "unknown" is a failure (below).
WHY = ("couldn't run here: the sandbox refused the test's own loopback connection on the base "
       "commit and on this change: northgate/internal/proxy::TestOAuth2")
EVIDENCE = {"test_command": "go vet ./... && go test ./...", "tests_passed": False,
            "last_verify_output": "dial tcp 127.0.0.1:33503: connect: connection refused",
            "old_tests": {"state": "pre_existing", "why": WHY}}


def test_the_test_evidence_says_couldnt_run_here():
    rec = test_evidence.build_evidence_record(evidence=EVIDENCE, gates={"nothing_broke": True})
    assert rec["status"] == "could_not_run"
    section = test_evidence.render_pr_section(rec)
    assert "Couldn't run here" in section and "❌" not in section
    assert any("couldn't run here" in x for x in rec["not_run"])


def test_the_prs_tests_line_says_couldnt_run_here():
    body = pr_description.render(title="Lumen Pay tenant onboarding", evidence=dict(EVIDENCE),
                                 gates={"nothing_broke": True}, paths=["config/x.yaml"])
    tests = body.split("### Tests", 1)[1].split("###", 1)[0]
    assert "❌" not in tests and "couldn't run here" in tests


def test_the_change_header_never_says_tests_failed():
    row = {"tests": "false", "old_tests": {"state": "pre_existing", "why": WHY}}
    assert change_review._tests_reading(row) == (None, WHY)
    row = {"tests": "false", "old_tests": '{"state": "pre_existing", "why": "x"}'}
    assert change_review._tests_reading(row)[0] is None


def test_an_unproven_unknown_is_a_failure_not_an_excuse():
    """PR #441 review: a suite that failed naming no test (a crash, a compile error the change
    caused) is `unknown` to the gate — never "couldn't run here" without the base's proof."""
    crashed = {**EVIDENCE, "old_tests": {"state": "unknown", "why": "no test named"}}
    assert test_evidence.suite_unknown(crashed) is None
    assert test_evidence.tests_state(crashed) == ("failed", None)
    assert change_review._tests_reading({"tests": "false",
                                         "old_tests": crashed["old_tests"]})[0] == "false"


def test_a_real_failure_still_fails_everywhere():
    failed = {**EVIDENCE, "old_tests": {"state": "crashed", "why": "it crashed"}}
    assert test_evidence.build_evidence_record(evidence=failed)["status"] == "failed"
    assert test_evidence.suite_unknown(failed) is None
    assert change_review._tests_reading({"tests": "false", "old_tests": None}) == ("false", None)
    named = {**EVIDENCE, "old_tests": {}}
    assert test_evidence.build_evidence_record(evidence=named)["status"] == "failed"
