"""ONE TEST VERDICT FOR THE CARD (video 2, round 4, laptop main d7ca0d955): the PR listed every
failing Go test as "fails on the base commit too" and the gates said "Old tests pass ✅", while
the merge card said "Not ready — a failing test suite": the review packet's test row read the
raw suite result (`ok: false`) and never the build's baseline verdict. The packet now reads the
one verdict (test_evidence.suite_unknown_words over the build's state)."""
from boss_engine.services import review_packet as rp

RUN = {"command": "go vet ./... && go test ./...", "ok": False, "exit_code": 1}
PRE = {"tests_passed": False, "test_command": "go vet ./... && go test ./...",
       "old_tests": {"state": "pre_existing",
                     "why": "fails on the base commit too, not caused by this change: "
                            "northgate/cmd/northgate-gateway::TestGateway_BootsWithShippedSampleConfig"}}
ENV = {"tests_passed": False, "test_command": "go vet ./... && go test ./...",
       "old_tests": {"state": "pre_existing", "why": "couldn't run here: the sandbox refused the test's own loopback "
                                                "connection on the base commit and on this change"}}
CAUSED = {"tests_passed": False, "old_tests": {"state": "failed", "why": "TestX broke"}}


def _packet(state, runs=(RUN,)):
    return rp.build_packet(work={"title": "t"}, head_sha="abc", tests=list(runs),
                           tests_not_caused=rp._suite_not_caused(state),
                           tests_judged_suite=state.get("test_command"))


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


def test_an_unnamed_crash_is_never_excused():
    """PR #441 review: a change-caused crash names no test, the gate records `unknown` — it
    stays failed and the card blocks."""
    crashed = {"tests_passed": False, "test_command": RUN["command"],
               "old_tests": {"state": "unknown", "why": "no test named"}}
    p = _packet(crashed)
    assert p["tests"][0]["ok"] is False and "tests_failed:T-1" in p["verdict"]["reasons"]


def test_the_excuse_covers_only_the_suite_the_base_judged():
    """A crashed OTHER suite beside a pre-existing failure in the judged one still blocks."""
    other = {"command": "npm test", "ok": False, "exit_code": 1}
    p = _packet(PRE, runs=(RUN, other))
    rows = {r["suite"]: r for r in p["tests"]}
    assert rows[RUN["command"]]["ok"] is None and rows[RUN["command"]]["not_caused"]
    assert rows["npm test"]["ok"] is False
    assert p["verdict"]["state"] == "blocked"
    assert rp.merge_state(p)["words"].endswith("a failing test suite")
