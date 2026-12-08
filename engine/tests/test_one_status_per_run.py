"""ONE STATUS PER RUN (UI walk 2026-12-07, P-6), without a database.

Four runs had waited with no activity for 8+ days, yet Runs said "Running 2 · Stalled 1 ·
Waiting 1" while the Overview called some of them Stalled. Both now read work.settle: a run
that claims to be live, has no step working and has not moved past the stall horizon is
Stalled, and the status every surface shows (`shown`) is made once, by work.status_of. The
same fixture drives apps/web/tests/one-status-per-run.test.tsx (the Overview and Runs say it).
"""
import copy
import json
from datetime import datetime
from pathlib import Path

from boss_engine.services.project_experience import runs, work

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "one_status_per_run.json").read_text())


def _settled() -> list[dict]:
    now = datetime.fromisoformat(FIXTURE["now"])
    found = [copy.deepcopy(r["raw"]) for r in FIXTURE["runs"]]
    work._quiet_is_stalled(found, now, float(FIXTURE["horizon_seconds"]))
    for w in found:
        w["shown"] = work.status_of(w)
    return found


def test_a_quiet_live_run_is_stalled_and_every_row_gets_its_one_status():
    got = {w["id"]: w["shown"] for w in _settled()}
    assert got == {r["raw"]["id"]: r["shown"] for r in FIXTURE["runs"]}


def test_runs_buckets_and_work_counts_agree_with_the_shown_status():
    settled = _settled()
    rows = [runs._row(w) for w in settled]
    # The Runs filter bucket IS the shown status, row for row.
    assert [r["bucket"] for r in rows] == [w["shown"]["key"] for w in settled]
    # The Overview's counts (work.counts, by state) and the Runs counts (by bucket) say the same
    # number of Stalled, Waiting and Running runs.
    by_state = work.counts(settled)
    by_bucket = {b: sum(1 for r in rows if r["bucket"] == b) for b in runs.BUCKETS}
    assert by_bucket["stalled"] == by_state["stalled"] == 3
    assert by_bucket["waiting"] == by_state["needs_you"] == 1
    assert by_bucket["running"] == by_state["running"] + by_state["planned"] == 2


def test_a_wait_boss_resumes_itself_and_a_working_step_stay_running():
    settled = {w["id"]: w for w in _settled()}
    assert settled["wfr_github"]["state"] == "running"
    assert settled["wfr_live"]["state"] == "running"
    env = {"id": "e", "source": "workflow_run", "state": "running", "live_step": False,
           "moved_at": "2026-11-01T00:00:00+00:00",
           "why": {"code": "environment:disk_full", "who": "boss", "words": "Waiting on disk"}}
    work._quiet_is_stalled([env], datetime.fromisoformat(FIXTURE["now"]), 60.0)
    assert env["state"] == "running"


def test_a_build_row_and_a_planned_row_keep_their_own_rule():
    now = datetime.fromisoformat(FIXTURE["now"])
    build = {"id": "crun_1", "source": "build", "state": "running", "moved_at": "2026-11-01T00:00:00+00:00"}
    work._quiet_is_stalled([build], now, 60.0)
    assert build["state"] == "running"  # a build's own staleness is attempt_state's rule
    assert work.status_of({"state": "planned"})["word"] == "Queued"
    assert work.status_of({"state": "done", "status": "cancelled"})["key"] == "stopped"
