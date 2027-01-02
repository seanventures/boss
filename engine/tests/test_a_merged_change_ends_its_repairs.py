"""A merged change is a finished piece of work (laptop first run, 2027-01-02).

Idea Wall's first build opened change #1; its preview failed, so BOSS queued a fix build
("· retry 1"). The person merged #1. The fix build stayed queued and then held the only build
slot; the workflow's Report step, which said "Change #1 is merged … nothing more is built",
dead-lettered asking for a record id, and the project read "Build · failed / BOSS is fixing it".
Word of the Day did the same with "· retry 2", and its outer run kept previewing the dead first
attempt "that has not opened a pull request yet". Three repairs were cancelled by hand.

Enforced here, with no database (the records are faked):
  * every capability's step after a direct change ended succeeds (workflow_outcomes.judge);
  * the outer run reads the LINEAGE's merge, not only the attempt it adopted;
  * a repair BOSS starts on an unmerged change is marked, and the merge stops it (moot_on_merge),
    while a person's attempt, or one the merge holds, is left alone;
  * a step awaiting a repair stopped by the merge completes;
  * a failed workflow run whose change merged is not the project's "Build failed".
"""
from __future__ import annotations

import contextlib
import inspect
from datetime import datetime, timedelta, timezone

import pytest

from boss_engine.services import build_failure, moot_on_merge, pr_merge, workflow_outcomes
from boss_engine.services import code_task_service
from boss_engine.services import workflow_capability_runner as runner


class _Rows:
    def __init__(self, rows):
        self._rows = rows if isinstance(rows, list) else ([rows] if rows else [])

    def mappings(self):
        return self

    def first(self):
        return self._rows[0] if self._rows else None

    def all(self):
        return list(self._rows)

    def scalar(self):
        return None

    def scalars(self):
        return self


# ── every later step of an ended direct change succeeds ─────────────────────────────────────

@pytest.mark.parametrize("key", sorted(workflow_outcomes.VERDICTS))
def test_every_capability_succeeds_when_its_direct_change_ended(key):
    ended = {"capability": key, "tool": None, "status": "not_applicable",
             "direct_change_ended": True, "note": "Change #1 is merged. …"}
    assert workflow_outcomes.judge(key, ended, {}).outcome == workflow_outcomes.SUCCEEDED


def test_the_report_of_a_merged_change_is_not_dead_lettered():
    ended = {"status": "not_applicable", "direct_change_ended": True, "note": "merged"}
    out = workflow_outcomes.apply("report", ended, {})
    assert out["verdict"] == "succeeded" and out["status"] == "not_applicable"
    # without the mark, the report still needs its written record
    assert workflow_outcomes.judge("report", {"status": "recorded"}, {}).outcome == "failed"


# ── the outer run reads the lineage's merge ─────────────────────────────────────────────────

class LineageRecord:
    """The adopted attempt died with no merge; its platform retry merged #1."""

    def __init__(self, *, retry_merged: bool):
        self.retry_merged = retry_merged

    def begin_nested(self):
        return contextlib.nullcontext()

    def execute(self, statement, params=None):
        sql = str(statement)
        if "FROM code_task_runs WHERE id = :i" in sql:
            return _Rows({"project_id": "wotd", "pull_request_number": 1,
                          "pull_request_url": "http://boss-local/local_w/w/pull/1",
                          "finalize_ctx": {}, "decision_id": None})
        if "FROM code_task_runs" in sql and "root_run_id" in sql:
            fctx = {"merge": {"sha": "f753b3a4"}} if self.retry_merged else {}
            return _Rows({"pull_request_number": 1, "finalize_ctx": fctx,
                          "pull_request_url": "http://boss-local/local_w/w/pull/1"}
                         if self.retry_merged else None)
        return _Rows(None)


def _context():
    return {"run_id": "wfr_w", "input": {"adopt_code_task_run_id": "crun_dead",
                                         "direct_change": True}}


def test_a_direct_change_ends_when_a_later_attempt_of_its_lineage_merged():
    note = runner._direct_change_ended(LineageRecord(retry_merged=True), "preview", _context())
    assert note and "merged" in note
    assert runner._direct_change_ended(LineageRecord(retry_merged=False), "preview",
                                       _context()) is None


# ── the mark, and the stop on merge ─────────────────────────────────────────────────────────

def test_only_boss_repairs_of_an_unmerged_change_are_marked():
    unmerged, merged = {"finalize_ctx": {}}, {"finalize_ctx": {"merge": {"sha": "d1f1c17e"}}}
    assert moot_on_merge.mark(automatic=True, recheck=False, prev=unmerged) == {
        moot_on_merge.MARK: True}
    assert moot_on_merge.mark(automatic=False, recheck=False, prev=unmerged) == {}
    assert moot_on_merge.mark(automatic=True, recheck=True, prev=unmerged) == {}
    assert moot_on_merge.mark(automatic=True, recheck=False, prev=merged) == {}


def test_retry_code_task_writes_the_mark_with_the_attempt():
    src = inspect.getsource(code_task_service.retry_code_task)
    assert "_moot_on_merge.mark(automatic=automatic, recheck=recheck, prev=prev)" in src


def test_recording_a_merge_stops_the_moot_attempts(monkeypatch):
    seen = []
    import boss_engine.services.moot_on_merge as module

    monkeypatch.setattr(module, "stop_moot_attempts",
                        lambda c, run_id, sha: seen.append((run_id, sha)) or [])
    monkeypatch.setattr("boss_engine.services.cleared_causes.on_pull_request_settled",
                        lambda *a, **k: [])

    class Conn:
        def execute(self, *a, **k):
            return _Rows(None)

        def begin_nested(self):
            return contextlib.nullcontext()

    pr_merge.record(Conn(), "crun_first", "d1f1c17e", source="boss")
    assert seen == [("crun_first", "d1f1c17e")]


class MergeRecord:
    """Change #1 merged on crun_first; two live attempts of its lineage are marked."""

    def __init__(self, live):
        self.live = live
        self.updates: list[dict] = []

    def begin_nested(self):
        return contextlib.nullcontext()

    def execute(self, statement, params=None):
        sql = str(statement)
        if "COALESCE(finalize_ctx->>'root_run_id', id) AS root" in sql:
            return _Rows({"project_id": "idea-wall", "pull_request_number": 1, "root": "crun_first",
                          "pull_request_url": "http://boss-local/local_i/i/pull/1"})
        if "status = ANY(:live)" in sql:
            assert params["mark"] == moot_on_merge.MARK and "crun_first" == params["i"]
            return _Rows(self.live)
        if sql.startswith("UPDATE code_task_runs"):
            self.updates.append(dict(params))
        return _Rows(None)


def test_the_merge_stops_boss_repairs_it_does_not_hold(monkeypatch):
    stopped = []
    monkeypatch.setattr(code_task_service, "cancel_run",
                        lambda c, rid, pid, **kw: stopped.append((rid, pid, kw)) or {})
    monkeypatch.setattr("boss_engine.services.core.emit_event", lambda *a, **k: None)
    repair = {"id": "crun_retry1", "project_id": "idea-wall", "decision_id": None,
              "pull_request_url": None, "finalize_ctx": {moot_on_merge.MARK: True}}
    held = {"id": "crun_held", "project_id": "idea-wall", "decision_id": None,
            "pull_request_url": "http://boss-local/local_i/i/pull/1",
            "finalize_ctx": {moot_on_merge.MARK: True, "final_head_sha": "d1f1c17e"}}
    record = MergeRecord([repair, held])
    assert moot_on_merge.stop_moot_attempts(record, "crun_first", "d1f1c17e") == ["crun_retry1"]
    rid, pid, kw = stopped[0]
    assert (rid, pid, kw["actor"]) == ("crun_retry1", "idea-wall", "boss")
    assert "Change #1 was merged" in kw["reason"]
    assert record.updates[0]["k"] == moot_on_merge.CANCELLED
    assert record.updates[0]["s"] == "d1f1c17e"
    assert (record.updates[0]["mk"], record.updates[0]["m"]) == (moot_on_merge.MERGED_RUN,
                                                                "crun_first")


def test_an_attempt_already_ending_is_left_to_end(monkeypatch):
    def refused(*a, **k):
        raise code_task_service.CancelRefused("run is already terminal: cancelled")

    monkeypatch.setattr(code_task_service, "cancel_run", refused)
    repair = {"id": "crun_retry2", "project_id": "idea-wall", "decision_id": None,
              "pull_request_url": None, "finalize_ctx": {moot_on_merge.MARK: True}}
    assert moot_on_merge.stop_moot_attempts(MergeRecord([repair]), "crun_first", "d1") == []


def test_a_step_awaiting_a_repair_the_merge_stopped_follows_the_merged_attempt():
    class Conn:
        def __init__(self, fctx):
            self.fctx = fctx

        def begin_nested(self):
            return contextlib.nullcontext()

        def execute(self, *a, **k):
            return _Rows({"finalize_ctx": self.fctx})

    stopped = {moot_on_merge.CANCELLED: "d1f1c17e", moot_on_merge.MERGED_RUN: "crun_first"}
    assert runner._moot_by_merge(Conn(stopped), "p", "crun_r") == "crun_first"
    assert runner._moot_by_merge(Conn({"cancelled_by": "usr_1"}), "p", "crun_r") == ""
    src = inspect.getsource(runner.resume_awaited)
    # before the bad-state branch follows a successor attempt (its last use here), and by
    # repointing the step: a cancelled build never force-completes one
    moot = src.index("_moot_by_merge(")
    assert moot < src.rindex("_successor_attempt(")
    assert "repoint_waiting_step(" in src[moot:moot + 600]


# ── the project's status ────────────────────────────────────────────────────────────────────

class ProjectRecord:
    """One workflow run, dead-lettered at its Report step after its build's change merged."""

    def __init__(self, *, merged: bool):
        now = datetime.now(timezone.utc)
        self.build = {"id": "crun_first", "project_id": "idea-wall", "status": "completed",
                      "error": None, "title": "Idea Wall: first version",
                      "created_at": now - timedelta(minutes=30), "updated_at": now,
                      "pull_request_url": "http://boss-local/local_i/i/pull/1",
                      "wfr": "wfr_first", "root": "crun_first", "failure_class": None,
                      "reason_code": None, "merged_sha": "d1f1c17e" if merged else None,
                      "deferred_from": None, "decision_status": "approved",
                      "merged_at": now.isoformat() if merged else None, "asks_change": False,
                      "auto_retries": None, "restart_recovery": None, "needs_ok": None,
                      "is_followup": None}
        self.run = {"id": "wfr_first", "project_id": "idea-wall", "status": "deadlettered",
                    "error": "nothing was written — the record has no id",
                    "title": "Idea Wall", "created_at": now - timedelta(minutes=31),
                    "updated_at": now, "workflow_version_id": "wfv_1"}

    def begin_nested(self):
        return contextlib.nullcontext()

    def execute(self, statement, params=None):
        sql = str(statement)
        if "FROM code_task_runs c" in sql:
            return _Rows([self.build])
        if "FROM workflow_runs r" in sql:
            return _Rows([self.run])
        if "FROM workflow_step_runs s" in sql:
            return _Rows([{"workflow_run_id": "wfr_first", "step_id": "report",
                           "step_kind": "capability",
                           "spec": {"steps": [{"id": "report",
                                               "binding": {"capability": "report"}}]}}])
        return _Rows(None)


def test_a_merged_change_is_not_the_projects_build_failure(monkeypatch):
    monkeypatch.setattr(build_failure, "with_owners", lambda c, failures: failures)
    assert build_failure.latest_failures(ProjectRecord(merged=True), ["idea-wall"]) == {}
    failed = build_failure.latest_failures(ProjectRecord(merged=False), ["idea-wall"])
    assert failed["idea-wall"]["word"] == "Build failed"


def test_a_deploy_that_failed_after_the_merge_still_says_so(monkeypatch):
    monkeypatch.setattr(build_failure, "with_owners", lambda c, failures: failures)
    record = ProjectRecord(merged=True)
    monkeypatch.setattr(build_failure, "_failed_at_ship", lambda c, ids: set(ids))
    assert build_failure.latest_failures(record, ["idea-wall"])["idea-wall"]["word"] == \
        "Deploy failed"
