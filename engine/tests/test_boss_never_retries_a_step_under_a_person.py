"""BOSS's automatic retry of a failed workflow step never acts under a person's hands.

THE CASE (core-smoke `workflows.retry_failed_step`, red on main and on PRs #711, #724 and others,
2026-12-30 to 2027-01-02). The operator's probe step failed; they pressed Try again, it failed
again, and they pressed Skip. The failure owner (failure_owner.sweep, on the monitor tick) had
read the same failure and retried it in between, three ways:

  * after the Skip: its retry un-skipped the step, which failed again and dead-lettered the run
    that the Skip had already moved on ("after=succeeded … probe=deadlettered");
  * before the Skip: the Skip was refused, "'probe' is leased";
  * at the same moment as Try again: that press answered 500.

Two rules, for the class:
  1. An attempt acts only on the failure BOSS judged. In the retry's own transaction, under the
     run's lock, the run must still be failed, not touched since the read, and its step still
     failed; otherwise `Moved`: nothing is done, no attempt is counted.
  2. A run a PERSON is working (they retried or skipped one of its steps within
     PERSON_GRACE_MINUTES) is theirs: the owner loop says so and does not retry it.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import text

from boss_engine.services import failure_owner as fo

from ._ambient_support import eng, make_project, purge  # noqa: F401

_TABLES = ("failure_owners", "events", "workflow_step_runs", "workflow_runs", "workflow_versions",
           "workflow_definitions")
ERR = "http://probe.invalid/health did not answer: ConnectionError: probe.invalid does not resolve"


@pytest.fixture()
def project(eng):  # noqa: F811
    pid = make_project(eng)
    yield pid
    with eng.begin() as c:
        for table in _TABLES:
            try:
                with c.begin_nested():
                    c.execute(text(f"DELETE FROM {table} WHERE project_id = :p"), {"p": pid})
            except Exception:  # noqa: BLE001 — a table this install lacks
                pass
    purge(eng, pid)


def _failed_run(c, pid):
    wd, wv, wr = (f"wdef_{uuid4().hex[:12]}", f"wver_{uuid4().hex[:12]}", f"wfr_{uuid4().hex[:20]}")
    spec = {"entry_step": "probe", "steps": [{
        "id": "probe", "kind": "capability", "next": [],
        "binding": {"capability": "smoke_test", "inputs": {"url": "http://probe.invalid/health"}}}]}
    c.execute(text("INSERT INTO workflow_definitions (id, project_id, workflow_key, name, created_by, "
                   "namespace) VALUES (:i, :p, :k, 'Probe', 'test', 'product')"),
              {"i": wd, "p": pid, "k": wd})
    c.execute(text("INSERT INTO workflow_versions (id, project_id, workflow_definition_id, version, "
                   "spec, content_hash, created_by) VALUES (:i, :p, :d, 1, CAST(:s AS JSONB), :h, "
                   "'test')"), {"i": wv, "p": pid, "d": wd, "s": json.dumps(spec), "h": wv})
    at = datetime.now(timezone.utc) - timedelta(minutes=2)
    c.execute(text("INSERT INTO workflow_runs (id, project_id, workflow_definition_id, "
                   "workflow_version_id, actor, status, error, input, updated_at) VALUES (:i, :p, "
                   ":d, :v, 'test', 'deadlettered', :e, CAST('{}' AS JSONB), :at)"),
              {"i": wr, "p": pid, "d": wd, "v": wv, "e": ERR, "at": at})
    c.execute(text("INSERT INTO workflow_step_runs (id, project_id, workflow_run_id, step_id, "
                   "step_kind, status, attempt, last_error, output) VALUES (:i, :p, :r, 'probe', "
                   "'capability', 'deadlettered', 3, :e, CAST('{}' AS JSONB))"),
              {"i": f"wsr_{uuid4().hex[:12]}", "p": pid, "r": wr, "e": ERR})
    return wr


def _judged(eng, pid, wr) -> fo.Item:
    """The item exactly as the owner loop reads it."""
    with eng.begin() as c:
        items = [i for i in fo.WorkflowRuns().failed(c, datetime.now(timezone.utc)
                                                     - timedelta(days=1), pid) if i.id == wr]
    assert len(items) == 1 and items[0].hints["step_id"] == "probe"
    return items[0]


def _step(eng, wr) -> str:
    with eng.begin() as c:
        return c.execute(text("SELECT status FROM workflow_step_runs WHERE workflow_run_id = :r"),
                         {"r": wr}).scalar()


def _retried(eng, item):
    return fo.WorkflowRuns._retry(eng, item.project_id, item.id, "probe", actor=fo.ACTOR,
                                  note="test", judged=item)


def test_a_step_the_person_skipped_after_boss_read_it_is_never_unskipped(eng, project):  # noqa: F811
    with eng.begin() as c:
        wr = _failed_run(c, project)
    item = _judged(eng, project, wr)
    with eng.begin() as c:          # the person's Skip lands between BOSS's read and its act
        c.execute(text("UPDATE workflow_step_runs SET status = 'skipped' WHERE workflow_run_id = :r"),
                  {"r": wr})
        c.execute(text("UPDATE workflow_runs SET status = 'completed', updated_at = now() "
                       "WHERE id = :r"), {"r": wr})
    with pytest.raises(fo.Moved):
        _retried(eng, item)
    assert _step(eng, wr) == "skipped"


def test_a_run_that_changed_after_boss_read_it_is_judged_again_not_retried(eng, project):  # noqa: F811
    with eng.begin() as c:
        wr = _failed_run(c, project)
    item = _judged(eng, project, wr)
    with eng.begin() as c:          # failed again since: a newer failure, not the one judged
        c.execute(text("UPDATE workflow_runs SET updated_at = now() WHERE id = :r"), {"r": wr})
    with pytest.raises(fo.Moved):
        _retried(eng, item)
    assert _step(eng, wr) == "deadlettered"


def test_the_failure_boss_judged_is_still_the_one_it_retries(eng, project):  # noqa: F811
    with eng.begin() as c:
        wr = _failed_run(c, project)
    item = _judged(eng, project, wr)
    with eng.begin() as c:
        fo.WorkflowRuns._still_as_judged(c, item, "probe")   # no Moved


def _pressed(eng, pid, wr, actor, event="workflow.step_retried", minutes_ago=1):
    with eng.begin() as c:
        c.execute(text("INSERT INTO events (id, project_id, event_type, actor, entity_type, "
                       "entity_id, data, created_at) VALUES (:i, :p, :e, :a, 'workflow_run', :r, "
                       "CAST(:d AS JSONB), now() - make_interval(mins => :m))"),
                  {"i": f"evt_{uuid4().hex[:16]}", "p": pid, "e": event, "a": actor, "r": wr,
                   "d": json.dumps({"step_id": "probe"}), "m": minutes_ago})


def test_a_run_a_person_is_working_is_theirs_not_retried_by_boss(eng, project):  # noqa: F811
    from boss_engine.services.agent_identity import CONSOLE_OPERATOR

    with eng.begin() as c:
        wr = _failed_run(c, project)
    _pressed(eng, project, wr, CONSOLE_OPERATOR)
    item = _judged(eng, project, wr)
    with eng.begin() as c:
        said = fo.WorkflowRuns().held(c, item)
    assert said is not None and said.state == fo.FIXING and said.by == fo.BY_ITS_PERSON
    assert "retried 'probe'" in said.words and "BOSS takes it back" in said.words


def test_boss_s_own_press_or_an_old_one_leaves_the_run_to_boss(eng, project):  # noqa: F811
    from boss_engine.services.agent_identity import CONSOLE_OPERATOR

    with eng.begin() as c:
        wr = _failed_run(c, project)
    _pressed(eng, project, wr, fo.ACTOR)
    _pressed(eng, project, wr, "agent:step_recovery", event="workflow.step_skipped")
    _pressed(eng, project, wr, CONSOLE_OPERATOR, minutes_ago=fo.PERSON_GRACE_MINUTES + 5)
    item = _judged(eng, project, wr)
    with eng.begin() as c:
        assert fo.WorkflowRuns().held(c, item) is None
