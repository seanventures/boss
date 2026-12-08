"""ONE STATUS PER RUN (UI walk 2026-12-07, P-6), without a database.

Four runs had waited with no activity for 8+ days, yet Runs said "Running 2 · Stalled 1 ·
Waiting 1" while the Overview called some of them Stalled. Both now read work.settle: a run
that claims to be live and has not moved past the stall horizon is Stalled ONLY when nothing
explains the silence (no wait reason, or one that says stuck or lost); a queue, a timer, a
retry backing off, GitHub, the environment or a person keep their own words. The status every
surface shows (`shown`) is made once, by work.status_of. The same fixture drives
apps/web/tests/one-status-per-run.test.tsx (the Overview and Runs say it).
"""
import copy
import json
from datetime import datetime
from pathlib import Path

from boss_engine.services.project_experience import runs, work

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "one_status_per_run.json").read_text())
NOW = datetime.fromisoformat(FIXTURE["now"])


def _raw() -> list[dict]:
    found = []
    for r in FIXTURE["runs"]:
        w = copy.deepcopy(r["raw"])
        if "run_steps" in w:
            # As _run_items decides it: a step a worker holds NOW (its lease still current).
            w["live_step"] = any(work.step_is_live(
                {**s, "lease_expires_at": work._parse_iso(s.get("lease_expires_at"))}, NOW)
                for s in w.pop("run_steps"))
        found.append(w)
    return found


def _settled() -> list[dict]:
    found = _raw()
    work._quiet_is_stalled(found, NOW, float(FIXTURE["horizon_seconds"]))
    for w in found:
        w["shown"] = work.status_of(w, NOW)
    return found


def test_every_row_gets_its_one_status():
    got = {w["id"]: w["shown"] for w in _settled()}
    assert got == {r["raw"]["id"]: r["shown"] for r in FIXTURE["runs"]}


def test_an_expired_lease_is_not_live_and_a_lost_worker_never_reads_running():
    raw = {w["id"]: w for w in _raw()}
    assert raw["wfr_lost_lease"]["live_step"] is False     # the lease ran out 8 days ago
    assert raw["wfr_live"]["live_step"] is True            # the lease is current
    # Even a step still claiming a live lease never outweighs a worker BOSS knows is lost.
    claimed = {"id": "x", "source": "workflow_run", "state": "running", "live_step": True,
               "moved_at": "2026-11-29T09:00:00+00:00", "why": {"code": "lost", "who": "boss"}}
    work._quiet_is_stalled([claimed], NOW, 60.0)
    assert claimed["state"] == "stalled"


def test_legitimate_waits_keep_their_words_past_the_horizon():
    settled = {w["id"]: w for w in _settled()}
    for rid, word in (("wfr_queued", "Queued"), ("wfr_timer", "Timer"), ("wfr_retry", "Retrying"),
                      ("wfr_github", "Running"), ("wfr_live", "Running")):
        assert settled[rid]["state"] == "running", rid
        assert settled[rid]["shown"]["word"] == word, rid
    for code, who in (("manager", "boss"), ("next", "queue"), ("quota", "queue"), ("yielded", "queue"),
                      ("host", "queue"), ("environment:disk_full", "boss"), ("person", "you")):
        w = {"id": code, "source": "workflow_run", "state": "running", "live_step": False,
             "moved_at": "2026-11-01T00:00:00+00:00", "why": {"code": code, "who": who, "words": code}}
        work._quiet_is_stalled([w], NOW, 60.0)
        assert w["state"] == "running", code


def test_runs_buckets_and_work_counts_agree_with_the_shown_status():
    settled = _settled()
    rows = [runs._row(w) for w in settled]
    # The Runs filter bucket IS the shown status, row for row.
    assert [r["bucket"] for r in rows] == [w["shown"]["key"] for w in settled]
    # The Overview's counts (work.counts, by state) and the Runs counts (by bucket) agree.
    by_state = work.counts(settled)
    by_bucket = {b: sum(1 for r in rows if r["bucket"] == b) for b in runs.BUCKETS}
    assert by_bucket["stalled"] == by_state["stalled"] == 4
    assert by_bucket["waiting"] == by_state["needs_you"] == 1
    assert by_bucket["running"] == by_state["running"] + by_state["planned"] == 5


def test_a_build_row_and_a_planned_row_keep_their_own_rule():
    build = {"id": "crun_1", "source": "build", "state": "running", "moved_at": "2026-11-01T00:00:00+00:00"}
    work._quiet_is_stalled([build], NOW, 60.0)
    assert build["state"] == "running"  # a build's own staleness is attempt_state's rule
    assert work.status_of({"state": "planned"})["word"] == "Queued"
    assert work.status_of({"state": "done", "status": "cancelled"})["key"] == "stopped"


def test_every_stalled_row_says_it_by_one_rule():
    """N-8 (UI walk 2026-12-08): one Stalled run read "Stuck: nothing has moved for 211h 13m"
    (stuck_work's words), the others "Started, but nothing has moved for a long while" (the
    horizon's). Every Stalled title is now "Nothing has moved for <span>", from its since."""
    stuck = {"id": "s", "source": "workflow_run", "state": "stalled", "status": "running",
             "stalled_since": "2026-11-29T00:47:00+00:00",
             "why": {"code": "quiet", "who": "stuck", "words": "Stuck: nothing has moved for 211h 13m"}}
    quiet = {"id": "q", "source": "workflow_run", "state": "stalled", "status": "running",
             "stalled_since": "2026-11-29T10:00:00+00:00"}
    a, b = work.status_of(stuck, NOW)["title"], work.status_of(quiet, NOW)["title"]
    assert a == "Nothing has moved for 8 days" and b == "Nothing has moved for 8 days"
    for w in _settled():
        if w["shown"]["key"] == "stalled":
            assert w["shown"]["title"].startswith("Nothing has moved for "), w["id"]
            assert "Stuck" not in w["shown"]["title"] and "long while" not in w["shown"]["title"]
    assert work.quiet_words(30 * 60) == "30 min" and work.quiet_words(5 * 3600) == "5 hours"
