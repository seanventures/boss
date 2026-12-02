"""ONE TEST OUTCOME ON EVERY CHANGE SURFACE (video 2, round 4, laptop wfr_7ac818b4): the PR said
every failing Go test "fails on the base commit too" and "Old tests pass ✅", while the Checks tab
said "✗ Tests failed", the card "Not ready — a failing test suite" and the retrospective "tests
did not pass". Every reader now asks test_evidence.tests_state — the baseline-aware reading —
and a suite whose failures are all pre-existing or environment is never "failed"."""
from boss_engine.services import change_review, console_v2, run_retrospective, test_evidence
from boss_engine.services.project_experience import explained

PRE = {"tests_passed": False,
       "old_tests": {"state": "pre_existing",
                     "why": "fails on the base commit too, not caused by this change: "
                            "northgate/cmd/northgate-gateway::TestGateway_BootsWithShippedSampleConfig"}}
ENV = {"tests_passed": False, "old_tests": {"state": "pre_existing", "why": "couldn't run here: the "
                                           "sandbox refused the test's own loopback connection "
                                           "on the base commit and on this change"}}
UNNAMED = {"tests_passed": False, "old_tests": {"state": "unknown", "why": "no test named"}}
CAUSED = {"tests_passed": False, "old_tests": {"state": "caused"}}


def test_tests_state_is_baseline_aware():
    assert test_evidence.tests_state(PRE)[0] == "not_caused"
    assert "base commit" in test_evidence.tests_state(PRE)[1]
    state, why = test_evidence.tests_state(ENV)
    assert state == "not_caused" and why.startswith("couldn't run here")
    assert test_evidence.tests_state(CAUSED) == ("failed", None)
    # PR #441 review: a crash or compile error that names no test is a failure.
    assert test_evidence.tests_state(UNNAMED) == ("failed", None)
    assert test_evidence.tests_state({"tests_passed": True}) == ("passed", None)
    assert test_evidence.tests_state({"tests_passed": "false", "old_tests": PRE["old_tests"]})[0] \
        == "not_caused"
    assert test_evidence.tests_state({})[0] == "unknown"


def test_the_change_checks_carry_the_one_reading():
    row = {"tests": "false", "old_tests": PRE["old_tests"]}
    fields = change_review._tests_fields(row)
    assert fields["tests_state"] == "not_caused" and "base commit" in fields["tests_why"]
    assert change_review._tests_reading(row) == (None, PRE["old_tests"]["why"])
    assert change_review._tests_fields({"tests": "false", "old_tests": {}})["tests_state"] == "failed"


def test_no_surface_says_tests_failed_for_a_failure_not_caused_here():
    delivery = run_retrospective.score_delivery(
        dict(PRE, adversarial_verdict="survived", security_verdict="clean",
             consistency_verdict="consistent"), pr_number=32, review_comments_posted=True)
    assert "tests did not pass" not in delivery["problems"]
    facts = " ".join(explained.built_from(PRE, {})["facts"])
    assert "failing at the end" not in facts and "not this change's" in facts
    row = console_v2._gate_rows(dict(PRE), {})[0]
    assert row["ok"] is True and "base commit" in (row["note"] or "")


def test_a_caused_failure_still_reads_failed_everywhere():
    delivery = run_retrospective.score_delivery(CAUSED, pr_number=32, review_comments_posted=True)
    assert "tests did not pass" in delivery["problems"]
    assert "failing at the end" in " ".join(explained.built_from(CAUSED, {})["facts"])
    assert console_v2._gate_rows(dict(CAUSED), {})[0]["ok"] is False
