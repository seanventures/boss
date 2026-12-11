"""for_each takes its concurrency from an earlier step's output when it starts (Operation Vigil:
the scope step knows the host's free cores and the source's rate limit)."""
from __future__ import annotations

from boss_engine.services import workflows


def _shape(step):
    problems = []
    workflows._for_each_shape(step, lambda field, msg: problems.append((field, msg)))
    return problems


def test_concurrency_from_is_a_path_and_is_checked():
    ok = {"id": "regions", "kind": "for_each", "body": "b", "items": "steps.scope.output.regions",
          "concurrency": 4, "concurrency_from": " steps.scope.output.concurrency "}
    assert _shape(ok) == [] and ok["concurrency_from"] == "steps.scope.output.concurrency"
    bad = dict(ok, concurrency_from="not a path!")
    assert [f for f, _m in _shape(bad)] == ["concurrency_from"]


def test_the_number_comes_from_the_step_and_is_bounded():
    t = {"id": "regions", "concurrency": 4, "concurrency_from": "steps.scope.output.concurrency"}
    ctx = {"steps": {"scope": {"output": {"concurrency": 7}}}}
    assert workflows.for_each_concurrency(t, ctx) == 7
    assert workflows.for_each_concurrency(t, {"steps": {"scope": {"output": {"concurrency": 99}}}}) == \
        workflows.FOR_EACH_MAX_CONCURRENCY
    assert workflows.for_each_concurrency(t, {"steps": {"scope": {"output": {}}}}) == 4       # fallback
    assert workflows.for_each_concurrency(t, {"steps": {"scope": {"output": {"concurrency": "x"}}}}) == 4
    # a Retry keeps what the first pass settled on
    assert workflows.for_each_concurrency(t, ctx, {"concurrency": 2}) == 2
    assert workflows.for_each_concurrency({"id": "x", "concurrency": 3}, {}) == 3
