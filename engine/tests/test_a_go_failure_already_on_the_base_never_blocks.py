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

HEAD = ("--- FAIL: TestOAuth2Route_ValidJWTAuthenticates (0.02s)\nFAIL\n"
        "FAIL\tnorthgate/internal/proxy\t0.832s\nok  \tnorthgate/internal/auth\t2.1s\n"
        "FAIL\tnorthgate/cmd/gwlint [build failed]\nFAIL\n")
BASE = "FAIL\tnorthgate/internal/proxy\t0.9s\nok  \tnorthgate/cmd/gwlint\t1.0s\nFAIL\n"


def test_go_failures_are_read_per_package():
    assert bv.extract_test_ids(HEAD) == ["northgate/internal/proxy", "northgate/cmd/gwlint"]
    assert bv.extract_test_ids("FAIL src/a.test.ts > s > t\n") == ["src/a.test.ts > s > t"]


def test_the_base_rerun_is_the_test_segment_of_a_compound_command():
    argv = g.base_rerun_argv("go vet ./... && go test ./...", ["northgate/internal/proxy"])
    assert argv == ["go", "test", "-count=1", "northgate/internal/proxy"]
    assert g.base_rerun_argv("python3 -m pytest -q tests/a.py", ["tests/a.py::t"]) == [
        "python3", "-m", "pytest", "-q", "tests/a.py::t"]


def test_a_failure_on_the_base_too_is_pre_existing_and_does_not_block():
    ids = bv.extract_test_ids(HEAD)
    rec = bv.classify(ids, HEAD, bv.base_outcomes_from_output(ids, BASE),
                      classify_environment=bv.default_classify_environment)
    assert [c.test_id for c in rec.pre_existing] == ["northgate/internal/proxy"]
    assert [c.test_id for c in rec.caused] == ["northgate/cmd/gwlint"]
    assert g.suite_failures_not_caused(rec) == ""          # one caused: still the change's
    only_base = bv.classify(["northgate/internal/proxy"], HEAD,
                            {"northgate/internal/proxy": "failed"},
                            classify_environment=bv.default_classify_environment)
    assert "fails on the base commit too" in g.suite_failures_not_caused(only_base)


def test_the_gate_the_surfaces_and_the_followups_read_it():
    src = inspect.getsource(g._run_governed_code_task)
    assert "suite_failures_not_caused(baseline_record)" in src
    ev = {"tests_passed": False, "old_tests": {"state": "pre_existing",
                                               "why": "fails on the base commit too: x"}}
    assert test_evidence.suite_unknown_words(ev) == "fails on the base commit too: x"
    assert "suite_unknown_words" in inspect.getsource(pr_description)
