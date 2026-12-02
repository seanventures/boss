"""A config-only change's merge was blocked by `northgate/internal/proxy` (laptop chain
2026-12-02, crun_b3e35837: baseline "caused 3, pre_existing 0") — a package whose tests start
loopback servers the sandbox's fence refuses, so it fails on ANY commit there. Go output was read
as a vitest line and the base rerun ran `go vet && go test` as one argv: no evidence, so every
failure was "caused". The base compare now understands `go test`, and a failure that fails on
the base too neither blocks (nothing_broke) nor starts a follow-up."""
import inspect

from boss_engine.services import baseline_verify as bv
from boss_engine.services import governed_code_task_service as g
from boss_engine.services import pr_description, test_evidence

PROXY = "northgate/internal/proxy"
OAUTH = f"{PROXY}::TestOAuth2Route_ValidJWTAuthenticates"
HEAD = ("--- FAIL: TestOAuth2Route_ValidJWTAuthenticates (0.02s)\nFAIL\n"
        "FAIL\tnorthgate/internal/proxy\t0.832s\nok  \tnorthgate/internal/auth\t2.1s\n"
        "FAIL\tnorthgate/cmd/gwlint [build failed]\nFAIL\n")
BASE = ("--- FAIL: TestOAuth2Route_ValidJWTAuthenticates (0.03s)\nFAIL\n"
        "FAIL\tnorthgate/internal/proxy\t0.9s\nok  \tnorthgate/cmd/gwlint\t1.0s\nFAIL\n")


def test_go_failures_are_read_per_test_and_per_package_only_without_a_test_name():
    assert bv.extract_test_ids(HEAD) == [OAUTH, "northgate/cmd/gwlint"]
    assert bv.extract_test_ids("FAIL src/a.test.ts > s > t\n") == ["src/a.test.ts > s > t"]


def test_the_base_rerun_is_the_test_segment_of_a_compound_command():
    argv = g.base_rerun_argv("go vet ./... && go test ./...", [OAUTH, f"{PROXY}::TestB"])
    assert argv == ["go", "test", "-count=1", "northgate/internal/proxy"]
    assert g.base_rerun_argv("python3 -m pytest -q tests/a.py", ["tests/a.py::t"]) == [
        "python3", "-m", "pytest", "-q", "tests/a.py::t"]


def test_a_failure_on_the_base_too_is_pre_existing_and_does_not_block():
    ids = bv.extract_test_ids(HEAD)
    rec = bv.classify(ids, HEAD, bv.base_outcomes_from_output(ids, BASE),
                      classify_environment=bv.default_classify_environment)
    assert [c.test_id for c in rec.pre_existing] == [OAUTH]
    assert [c.test_id for c in rec.caused] == ["northgate/cmd/gwlint"]
    assert g.suite_failures_not_caused(rec) == ""          # one caused: still the change's
    only_base = bv.classify([OAUTH], HEAD, {OAUTH: "failed"},
                            classify_environment=bv.default_classify_environment)
    assert "fails on the base commit too" in g.suite_failures_not_caused(only_base)


def test_the_gate_the_surfaces_and_the_followups_read_it():
    src = inspect.getsource(g._run_governed_code_task)
    assert "suite_failures_not_caused(baseline_record)" in src
    ev = {"tests_passed": False, "old_tests": {"state": "pre_existing",
                                               "why": "fails on the base commit too: x"}}
    assert test_evidence.suite_unknown_words(ev) == "fails on the base commit too: x"
    assert "suite_unknown_words" in inspect.getsource(pr_description)


# ── PR #439 review: TEST BY TEST, never a whole package ─────────────────────────────────────────

HEAD_NEW = ("--- FAIL: TestX (0.01s)\n    x_test.go:9: old bug\n"
            "--- FAIL: TestY (0.01s)\n    y_test.go:3: new bug\nFAIL\n"
            f"FAIL\t{PROXY}\t0.5s\nFAIL\n")
BASE_X = f"--- FAIL: TestX (0.01s)\n    x_test.go:9: old bug\nFAIL\nFAIL\t{PROXY}\t0.4s\nFAIL\n"


def _classify(head, base):
    ids = bv.extract_test_ids(head)
    return bv.classify(ids, head, bv.base_outcomes_from_output(ids, base),
                       classify_environment=bv.default_classify_environment)


def test_a_new_failing_test_beside_one_already_failing_on_base_still_fails_nothing_broke():
    rec = _classify(HEAD_NEW, BASE_X)
    assert [c.test_id for c in rec.pre_existing] == [f"{PROXY}::TestX"]
    assert [c.test_id for c in rec.caused] == [f"{PROXY}::TestY"]
    assert g.suite_failures_not_caused(rec) == ""           # nothing_broke stays failed


def test_the_same_test_failing_on_base_is_pre_existing():
    rec = _classify(BASE_X.replace("0.4s", "0.6s"), BASE_X)
    assert [c.test_id for c in rec.pre_existing] == [f"{PROXY}::TestX"] and not rec.caused
    assert "fails on the base commit too" in g.suite_failures_not_caused(rec)


def test_a_new_subtest_failure_is_caused_though_its_parent_fails_on_base():
    head = ("--- FAIL: TestX (0.01s)\n    --- FAIL: TestX/old (0.00s)\n"
            "    --- FAIL: TestX/new (0.00s)\n        x_test.go:20: new\nFAIL\n"
            f"FAIL\t{PROXY}\t0.5s\n")
    base = ("--- FAIL: TestX (0.01s)\n    --- FAIL: TestX/old (0.00s)\nFAIL\n"
            f"FAIL\t{PROXY}\t0.5s\n")
    rec = _classify(head, base)
    assert f"{PROXY}::TestX/new" in [c.test_id for c in rec.caused]
    assert {f"{PROXY}::TestX", f"{PROXY}::TestX/old"} <= {c.test_id for c in rec.pre_existing}


def test_a_package_level_failure_is_pre_existing_only_against_the_same_on_base():
    head = f"FAIL\t{PROXY} [build failed]\nFAIL\n"
    assert bv.extract_test_ids(head) == [PROXY]
    assert not _classify(head, f"FAIL\t{PROXY} [build failed]\nFAIL\t{PROXY}\t0.1s\n").caused
    # the base fails the package only by a NAMED test: the build failure is still the change's
    assert _classify(head, BASE_X).caused


def test_a_refused_loopback_connection_is_couldnt_run_here_not_a_failure():
    """The laptop's northgate/internal/proxy: its tests' own httptest servers sit on ephemeral
    127.0.0.1 ports outside the run's loopback slice (BOSSAPP-1537), so the sandbox refuses
    them (`dial tcp 127.0.0.1:33503: connect: connection refused`) on every commit."""
    head = ("2026/12/02 13:18:39 auth failed for GET /v1/widgets: jwks lookup: jwks fetch failed "
            'and no usable cache: Get "https://127.0.0.1:33503": dial tcp 127.0.0.1:33503: '
            "connect: connection refused\n"
            "--- FAIL: TestOAuth2Route_ValidJWTAuthenticates (0.02s)\n"
            "    oauth2_test.go:113: expected 200, got status 401\n"
            "--- FAIL: TestPlain (0.00s)\n    p_test.go:4: wrong answer\nFAIL\n"
            f"FAIL\t{PROXY}\t0.8s\n")
    ids = bv.extract_test_ids(head)
    # The run's own slice is 21000-21009: port 33503 is outside it, so the fence refused it.
    fenced = bv.environment_classifier((21000, 21009))
    rec = bv.classify(ids, head, {}, classify_environment=fenced)
    assert [c.test_id for c in rec.environment] == [OAUTH]
    assert "couldn't run here" in rec.environment[0].reason
    assert [c.test_id for c in rec.caused] == [f"{PROXY}::TestPlain"]   # its own output: a defect
    only_env = bv.classify([OAUTH], head, {}, classify_environment=fenced)
    assert g.suite_failures_not_caused(only_env).startswith("couldn't run here")
    # No slice known: a refusal is never assumed to be the sandbox's.
    unknown = bv.classify([OAUTH], head, {}, classify_environment=bv.default_classify_environment)
    assert [c.test_id for c in unknown.caused] == [OAUTH]


def test_a_refused_connection_inside_the_runs_own_ports_is_the_changes_failure():
    """PR #439 review: TestHealth fails with `connection refused` on a port INSIDE the run's
    slice and passed on the base — the change stopped the server from starting. Caused, and
    nothing_broke fails."""
    health = f"{PROXY}::TestHealth"
    head = ("    health_test.go:20: Get \"http://127.0.0.1:21004/healthz\": dial tcp "
            "127.0.0.1:21004: connect: connection refused\n"
            "--- FAIL: TestHealth (0.01s)\nFAIL\n"
            f"FAIL\t{PROXY}\t0.3s\n")
    ids = bv.extract_test_ids(head)
    assert ids == [health] or health in ids
    rec = bv.classify([health], head, {health: "passed"},
                      classify_environment=bv.environment_classifier((21000, 21009)))
    assert [c.test_id for c in rec.caused] == [health] and not rec.environment
    assert g.suite_failures_not_caused(rec) == ""        # nothing_broke stays failed
