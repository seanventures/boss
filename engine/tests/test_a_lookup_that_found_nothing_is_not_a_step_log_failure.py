"""A LOOKUP THAT FOUND NOTHING IS NOT A FAILURE (video 2 practice run 2): "Review panel: a shell
command failed — rg: pkg: No such file or directory (os error 2)" was a step-log line on camera.
An agent's own search or listing of a path that is not there is verbose transcript; a build,
test or edit that failed is still an error."""
import pytest

from boss_engine.services.agent_turns import classify, lookup_miss


@pytest.mark.parametrize("said", [
    "rg: pkg: No such file or directory (os error 2)",
    "ls: cannot access 'cmd/x': No such file or directory",
    "grep: internal/missing.go: No such file or directory",
    "sed: can't read x: No such file or directory\n",
    "",
    "error: pathspec 'a.go' did not match any file(s) known to git".replace("error", "git"),
])
def test_a_miss_from_a_look_only_program_is_verbose(said):
    assert classify("tool_result", tool_name="Bash", content=said, ok=False) == "verbose"


@pytest.mark.parametrize("said", [
    "go: downloading gopkg.in/yaml.v3 v3.0.1\ninternal/lint/doc.go:8:2: cannot find module",
    "--- FAIL: TestGateway (0.10s)\nFAIL",
    "rg: pkg: No such file or directory (os error 2)\npanic: runtime error",
    "npm ERR! missing script: test",
])
def test_a_real_failure_is_still_an_error(said):
    assert classify("tool_result", tool_name="Bash", content=said, ok=False) == "error"
    assert not lookup_miss(said)
