"""A run's tags: the rules, and the labels its steps put on it (BOSSAPP-1519).

Runs were found by workflow, status and title only. Tags are key=value labels set when a run
starts and by its steps — `run_tags` in a step's spec (checked when the workflow is published)
and in its output (bounded, never fatal: a label never fails the work it labels).
"""
from __future__ import annotations

import json
import uuid

import pytest
from sqlalchemy import text

from boss_engine.services import run_tags, workflows

from .test_workflow_capability_runner import (  # noqa: F401 - fixtures used by name
    _publish,
    _start,
    eng,
    project,
)

WORKER = "test-worker"


def _tags(c, run_id):
    return run_tags.tags_of(c.execute(text("SELECT tags FROM workflow_runs WHERE id=:r"),
                                      {"r": run_id}).scalar())


def _complete(c, project_id, run_id, output):
    claimed = workflows.claim_step(c, project_id=project_id, run_id=run_id, worker_id=WORKER,
                                   lease_seconds=600)
    assert claimed, "the task step should be ready"
    return workflows.complete_step(c, project_id=project_id, step_run_id=claimed["id"],
                                   worker_id=WORKER, output=output, evidence=[])


@pytest.mark.parametrize("raw, words", [
    ({"Bad Key": "x"}, "is not allowed"),
    ({"1st": "x"}, "is not allowed"),
    ({"k" * 65: "x"}, "is not allowed"),
    ({"ticket": "x" * 257}, "at most 256"),
    ({"ticket": {"nested": 1}}, "a value is a string"),
    ({"api_key": "abc"}, "names a credential"),
    ({f"k{i}": "v" for i in range(33)}, "at most 32 tags"),
    (["no-equals"], "is not key=value"),
])
def test_a_tag_that_breaks_the_rules_is_refused_with_the_rule(raw, words):
    with pytest.raises(run_tags.RunTagError, match=words):
        run_tags.clean_tags(raw)


def test_tags_are_cleaned_to_lowercase_keys_and_string_values():
    assert run_tags.clean_tags({"Ticket": 42, "nightly": True, "release.train": " r7 "}) == {
        "ticket": "42", "nightly": "true", "release.train": "r7"}
    assert run_tags.clean_tags(["env=staging", "team=core=infra"]) == {
        "env": "staging", "team": "core=infra"}


def test_a_filter_reads_terms_and_never_names_a_project():
    f = run_tags.parse_filter(tag=["env=staging", "nightly"], status=["failed", "cancelled"],
                              workflow="a,b")
    assert f.tags == {"env": "staging"} and f.has == ["nightly"]
    sql, params = run_tags.where_sql(f)
    assert "project" not in sql
    assert json.loads(params["f_tags"]) == {"env": "staging"}
    with pytest.raises(run_tags.RunTagError, match="unknown run status"):
        run_tags.parse_filter(status=["exploded"])
    with pytest.raises(run_tags.RunTagError, match="at most 8"):
        run_tags.parse_filter(tag=[f"k{i}=v" for i in range(9)])


def test_a_step_labels_its_run_from_its_spec_and_its_output(eng, project):
    with eng.begin() as c:
        _, version = _publish(c, project, f"tags_{uuid.uuid4().hex[:6]}", [
            {"id": "work", "kind": "task", "run_tags": {"Stage": "built"}},
        ], "work")
        run = _start(c, project, version["id"], {})
        _complete(c, project, run["id"], {"done": True, "run_tags": {"ticket": "42"}})
        assert _tags(c, run["id"]) == {"stage": "built", "ticket": "42"}


def test_a_bad_label_from_a_step_is_dropped_and_the_step_still_succeeds(eng, project):
    with eng.begin() as c:
        _, version = _publish(c, project, f"tags_{uuid.uuid4().hex[:6]}", [
            {"id": "work", "kind": "task"},
        ], "work")
        run = _start(c, project, version["id"], {})
        step = _complete(c, project, run["id"], {
            "run_tags": {"good": "yes", "Bad Key": "x", "token": "abc", "long": "x" * 999}})
        assert step["status"] == "succeeded"
        assert _tags(c, run["id"]) == {"good": "yes"}


def test_a_step_never_takes_a_run_past_the_tag_limit(eng, project):
    with eng.begin() as c:
        _, version = _publish(c, project, f"tags_{uuid.uuid4().hex[:6]}", [
            {"id": "work", "kind": "task"},
        ], "work")
        run = _start(c, project, version["id"], {})
        full = {f"k{i}": "v" for i in range(run_tags.MAX_TAGS)}
        run_tags.set_tags(c, project, run["id"], actor="test", tags=full)
        _complete(c, project, run["id"], {"run_tags": {"extra": "no", "k0": "changed"}})
        after = _tags(c, run["id"])
        assert len(after) == run_tags.MAX_TAGS and "extra" not in after
        assert after["k0"] == "changed"


def test_a_workflow_whose_step_tags_break_the_rules_is_not_published(eng, project):
    with eng.begin() as c:
        with pytest.raises(workflows.WorkflowValidationError, match="run_tags"):
            _publish(c, project, f"tags_{uuid.uuid4().hex[:6]}", [
                {"id": "work", "kind": "task", "run_tags": {"Bad Key": "x"}},
            ], "work")
