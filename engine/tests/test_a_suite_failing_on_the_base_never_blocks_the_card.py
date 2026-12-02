"""ONE TEST VERDICT FOR THE CARD (video 2, round 4, laptop main d7ca0d955): the PR listed every
failing Go test as "fails on the base commit too" and the gates said "Old tests pass ✅", while
the merge card said "Not ready — a failing test suite": the review packet's test row read the
raw suite result (`ok: false`) and never the build's baseline verdict. The packet now reads the
one verdict (test_evidence.suite_unknown_words over the build's state)."""
from boss_engine.services import review_packet as rp

RUN = {"command": "go vet ./... && go test ./...", "ok": False, "exit_code": 1}
PRE = {"tests_passed": False,
       "old_tests": {"state": "pre_existing",
                     "why": "fails on the base commit too, not caused by this change: "
                            "northgate/cmd/northgate-gateway::TestGateway_BootsWithShippedSampleConfig"}}
ENV = {"tests_passed": False,
       "old_tests": {"state": "unknown", "why": "the sandbox refused the test's own loopback "
                                                "connection on the base commit and on this change"}}
CAUSED = {"tests_passed": False, "old_tests": {"state": "failed", "why": "TestX broke"}}


def _packet(state):
    return rp.build_packet(work={"title": "t"}, head_sha="abc", tests=[RUN],
                           tests_not_caused=rp._suite_not_caused(state))


def test_pre_existing_or_environment_failures_never_block_and_say_why():
    for state in (PRE, ENV):
        p = _packet(state)
        row = p["tests"][0]
        assert row["ok"] is None and row["not_caused"]
        assert not any(r.startswith("tests_failed") for r in p["verdict"]["reasons"])
        assert p["verdict"]["state"] == "ready"


def test_a_caused_failure_still_blocks():
    p = _packet(CAUSED)
    assert p["tests"][0]["ok"] is False
    assert "tests_failed:T-1" in p["verdict"]["reasons"]
    assert p["verdict"]["state"] == "blocked"


def test_the_card_reads_ready_when_the_only_failures_are_not_caused():
    for state in (PRE, ENV):
        assert rp.merge_state(_packet(state))["state"] == "ready"
    assert rp.merge_state(_packet(CAUSED))["words"].endswith("a failing test suite")
