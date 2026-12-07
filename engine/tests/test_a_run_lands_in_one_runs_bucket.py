"""The Runs tab's buckets and words (BOSSAPP-1575, project_experience/runs.py), without a database.

Every run lands in exactly one of running · stalled · waiting · done · failed · stopped, from the very
state and status the Work tab gives it; a GOOD run is completed or merged, never a cancelled one.
"""
from boss_engine.services.project_experience import runs


def test_each_state_and_status_has_one_bucket():
    assert runs.bucket_of({"state": "needs_you", "status": "waiting"}) == "waiting"
    for state in ("planned", "running"):
        assert runs.bucket_of({"state": state, "status": "running"}) == "running"
    # P-6 (UI walk 2026-12-07): a run that stopped moving is Stalled on Runs too, as on the
    # Overview and the Work tab — never counted as Running work.
    assert runs.bucket_of({"state": "stalled", "status": "running"}) == "stalled"
    assert runs.bucket_of({"state": "done", "status": "completed"}) == "done"
    assert runs.bucket_of({"state": "done", "status": "merged"}) == "done"
    # A cancelled run is "done" on the Work tab, but it never succeeded: Stopped.
    assert runs.bucket_of({"state": "done", "status": "cancelled"}) == "stopped"
    for status in ("failed", "timed_out", "halted"):
        assert runs.bucket_of({"state": "failed", "status": status}) == "failed"


def test_how_long_it_took_and_where_it_stopped():
    row = runs._row({"state": "failed", "status": "failed", "created_at": "2026-12-01T10:00:00+00:00",
                     "completed_at": "2026-12-01T10:45:00Z",
                     "steps": [{"id": "plan", "name": "Plan", "state": "done"},
                               {"id": "test", "name": "Test", "state": "failed", "sub": "3 failing"},
                               {"id": "ship", "name": "Ship", "state": "todo"}]})
    assert row["bucket"] == "failed" and row["took_s"] == 45 * 60
    assert row["stopped_at"] == {"step_id": "test", "name": "Test", "state": "failed", "sub": "3 failing",
                                 "index": 2, "of": 3}
    good = runs._row({"state": "done", "status": "completed", "created_at": "x", "steps": []})
    assert good["stopped_at"] is None and good["took_s"] is None


def test_filters_by_bucket_workflow_and_words():
    rows = [{"bucket": "done", "workflow_key": "minor_feature", "label": "SLA timers", "id": "wfr_1", "run_number": 4},
            {"bucket": "failed", "workflow_key": "fast_fix", "label": "Merge duplicates", "id": "wfr_2", "run_number": 5}]
    assert [r["id"] for r in runs.matching(rows, status="failed")] == ["wfr_2"]
    assert [r["id"] for r in runs.matching(rows, status="all")] == ["wfr_1", "wfr_2"]
    assert [r["id"] for r in runs.matching(rows, wf="minor_feature")] == ["wfr_1"]
    assert [r["id"] for r in runs.matching(rows, q="duplicates")] == ["wfr_2"]
    assert [r["id"] for r in runs.matching(rows, q="#4")] == ["wfr_1"]
    assert [r["id"] for r in runs.matching(rows, q="wfr_2")] == ["wfr_2"]


def test_an_unknown_bucket_is_refused_and_limit_zero_reads_nothing():
    import pytest

    with pytest.raises(ValueError):
        runs.view(None, "p", status="exploded")  # type: ignore[arg-type]
    got = runs.view(None, "p", limit=0, enabled=False)  # type: ignore[arg-type]
    assert got["enabled"] is False and got["items"] == [] and got["last_good"] is None


def test_a_run_on_a_work_item_the_viewer_may_not_read_is_left_out():
    rows = [{"id": "r1", "work_item_id": "wi_secret"}, {"id": "r2", "work_item_id": "wi_open"},
            {"id": "r3", "work_item_id": None}]
    asked: list[list[str]] = []

    def hidden(ids):
        asked.append(list(ids))
        return {"wi_secret"}

    assert [r["id"] for r in runs._visible(rows, hidden)] == ["r2", "r3"]
    assert asked == [["wi_secret", "wi_open"]]
    # No linked work item: nothing to ask; no viewer filter: every row.
    assert runs._visible([{"id": "r3", "work_item_id": None}], lambda ids: 1 / 0) == [{"id": "r3", "work_item_id": None}]
    assert runs._visible(rows, None) == rows


def test_the_last_good_runs_proof_never_breaks_the_card():
    """Review of #480: a fact the card cannot read (the build lookup, its tests, the merged sha)
    is left out — tests and code_sha None — and the row still answers."""
    import contextlib

    class Broken:
        def begin_nested(self):
            return contextlib.nullcontext()

        def execute(self, *_a, **_k):
            raise RuntimeError("no such table")

    row = {"id": "wfr_1", "steps": [{"id": "plan", "name": "Plan"}], "links": {}}
    runs.good_facts(Broken(), "p", row, roster={})
    assert row["tests"] is None and row["code_sha"] is None
    assert row["steps"] == [{"id": "plan", "name": "Plan"}]
