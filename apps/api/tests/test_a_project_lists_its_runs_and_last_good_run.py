"""The project's run history and its last good run (BOSSAPP-1575, T12).

GET /v1/projects/{id}/runs is what the project page's Runs tab and the Overview's "Last good
run" card read, so the operator never leaves the project for Workflows › Done:

* every run of the project, newest first, each the same row the Work tab draws, with its bucket
  (running · waiting · done · failed · stopped), how long it took and where it stopped;
* filters by bucket, workflow and words; counts per bucket over the runs listed;
* `last_good`: the newest completed or merged run, even when it is older than the page, and
  None when no run has succeeded (the card says so instead of an empty Done filter);
* test runs are never listed; a reader may read it, someone outside the project may not;
* `limit=0` answers only whether the page's switch (BOSS_PROJECT_PAGE_V2) is on.

Real Postgres; no model, no GitHub.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from apps.api.app import main
from apps.api.tests.identity_fixtures import IdentityWorld
from apps.api.tests.project_experience_seed import _minor_feature, _run


@pytest.fixture(scope="module")
def world(engine) -> IdentityWorld:
    w = IdentityWorld.create(engine)
    w.owner = w.person("runs-owner")
    w.bind(w.owner, "owner")
    w.viewer = w.person("runs-viewer")
    w.bind(w.viewer, "viewer")
    return w


@pytest.fixture(scope="module")
def client():
    return TestClient(main.app, raise_server_exceptions=False)


def _project(world, client, name="Runs Demo") -> str:
    slug = f"runs-{uuid.uuid4().hex[:6]}"
    with world.acting_as(world.ctx(world.owner)):
        made = client.post("/v1/projects", json={"name": name, "slug": slug})
    assert made.status_code == 201, made.text
    return slug


@pytest.fixture
def story(world, client, engine):
    """Seven runs: two completed (old and new), one failed, one cancelled, one waiting on a
    gate, one running, and one test run that must never show."""
    pid = _project(world, client)
    now = datetime.now(timezone.utc)
    with engine.begin() as db:
        did, vid, spec = _minor_feature(db, pid)
        steps = [s["id"] for s in spec["steps"]]
        mid = steps[len(steps) // 2]
        old_good = _run(db, pid, did, vid, spec, title="SLA timers", status="completed", upto="",
                        at=now - timedelta(days=9), pr=1)
        new_good = _run(db, pid, did, vid, spec, title="Ticket export", status="completed",
                        upto="", at=now - timedelta(days=5), pr=2)
        failed = _run(db, pid, did, vid, spec, title="Merge duplicates", status="failed",
                      upto=mid, at=now - timedelta(days=3))
        db.execute(text("UPDATE workflow_step_runs SET status = 'failed' WHERE "
                        "workflow_run_id = :r AND step_id = :s"), {"r": failed["run_id"], "s": mid})
        stopped = _run(db, pid, did, vid, spec, title="Dark mode inbox", status="cancelled",
                       upto=mid, at=now - timedelta(days=2))
        waiting = _run(db, pid, did, vid, spec, title="Agent reply macros", status="waiting",
                       upto=mid, at=now - timedelta(hours=5),
                       gate="Deploy Agent reply macros to staging?")
        running = _run(db, pid, did, vid, spec, title="Search filters", status="running",
                       upto=mid, at=now - timedelta(minutes=10))
        test_run = _run(db, pid, did, vid, spec, title="A test run", status="completed", upto="",
                        at=now - timedelta(minutes=1))
        db.execute(text("UPDATE workflow_runs SET mode = 'test' WHERE id = :r"),
                   {"r": test_run["run_id"]})
    return {"id": pid, "old_good": old_good["run_id"], "new_good": new_good["run_id"],
            "failed": failed["run_id"], "stopped": stopped["run_id"],
            "waiting": waiting["run_id"], "running": running["run_id"],
            "test": test_run["run_id"]}


def _runs(world, client, pid, who=None, **params):
    with world.acting_as(world.ctx(who or world.owner)):
        r = client.get(f"/v1/projects/{pid}/runs", params=params)
    assert r.status_code == 200, r.text
    return r.json()


def test_every_run_newest_first_with_its_bucket_and_never_a_test_run(world, client, story):
    got = _runs(world, client, story["id"])
    ids = [i["id"] for i in got["items"]]
    assert story["test"] not in ids
    assert ids == [story["running"], story["waiting"], story["stopped"], story["failed"],
                   story["new_good"], story["old_good"]]
    buckets = {i["id"]: i["bucket"] for i in got["items"]}
    assert buckets == {story["running"]: "running", story["waiting"]: "waiting",
                       story["stopped"]: "stopped", story["failed"]: "failed",
                       story["new_good"]: "done", story["old_good"]: "done"}
    assert got["counts"] == {"all": 6, "running": 1, "stalled": 0, "waiting": 1, "done": 2,
                             "failed": 1, "stopped": 1}
    assert got["total"] == 6 and got["enabled"] is True


def test_each_row_is_the_work_row_plus_how_long_and_where_it_stopped(world, client, story):
    rows = {i["id"]: i for i in _runs(world, client, story["id"])["items"]}
    good = rows[story["new_good"]]
    # The Work tab's own row: its name, steps, PR and cost.
    assert good["label"] and good["steps"] and good["links"]["pr"]["number"] == 2
    assert good["workflow_key"] == "minor_feature" and good["run_number"]
    assert good["took_s"] == 40 * 60 and good["stopped_at"] is None
    failed = rows[story["failed"]]
    assert failed["stopped_at"]["state"] == "failed" and failed["stopped_at"]["name"]
    assert 1 <= failed["stopped_at"]["index"] <= failed["stopped_at"]["of"]


def test_the_last_good_run_is_the_newest_completed_one(world, client, story):
    got = _runs(world, client, story["id"])
    assert got["last_good"]["id"] == story["new_good"]
    assert got["latest"]["id"] == story["running"]
    # P-5 (UI walk 2026-12-07): the card's proof — who did each step, the tests, the code.
    good = got["last_good"]
    assert "tests" in good and "code_sha" in good
    assert any((step.get("agent") or {}).get("name") or step.get("you") for step in good["steps"])


def test_the_last_good_run_is_found_beyond_the_page(world, client, story):
    got = _runs(world, client, story["id"], limit=2)
    assert [i["id"] for i in got["items"]] == [story["running"], story["waiting"]]
    assert got["last_good"]["id"] == story["new_good"]


def test_no_run_has_succeeded_says_none(world, client, engine):
    pid = _project(world, client, "Gateway")
    with engine.begin() as db:
        did, vid, spec = _minor_feature(db, pid)
        _run(db, pid, did, vid, spec, title="Rate limit", status="failed",
             upto=spec["steps"][1]["id"], at=datetime.now(timezone.utc) - timedelta(hours=1))
    got = _runs(world, client, pid)
    assert got["last_good"] is None and got["counts"]["done"] == 0 and len(got["items"]) == 1


def test_an_empty_project_answers_empty(world, client):
    got = _runs(world, client, _project(world, client, "Empty"))
    assert got["items"] == [] and got["last_good"] is None and got["latest"] is None


def test_filters_by_bucket_workflow_and_words(world, client, story):
    pid = story["id"]
    assert [i["id"] for i in _runs(world, client, pid, status="failed")["items"]] == [story["failed"]]
    assert [i["id"] for i in _runs(world, client, pid, status="done")["items"]] == [
        story["new_good"], story["old_good"]]
    # Counts stay the project's, whatever the filter: the chips never change under you.
    assert _runs(world, client, pid, status="failed")["counts"]["all"] == 6
    assert len(_runs(world, client, pid, wf="minor_feature")["items"]) == 6
    assert _runs(world, client, pid, wf="no_such_flow")["items"] == []
    assert [i["id"] for i in _runs(world, client, pid, q="dark mode")["items"]] == [story["stopped"]]
    flows = _runs(world, client, pid)["workflows"]
    assert flows and flows[0]["key"] == "minor_feature" and flows[0]["count"] == 6


def test_the_stalled_filter_is_a_real_bucket(world, client, story):
    """P-6 (UI walk 2026-12-07): the Runs tab's Stalled chip asks the real route; it answers 200,
    lists only stalled runs, and counts them apart from Running."""
    got = _runs(world, client, story["id"], status="stalled")
    assert got["status"] == "stalled"
    assert all(i["bucket"] == "stalled" for i in got["items"])
    assert set(got["counts"]) == {"all", "running", "stalled", "waiting", "done", "failed", "stopped"}


def test_an_unknown_bucket_is_refused(world, client, story):
    with world.acting_as(world.ctx(world.owner)):
        r = client.get(f"/v1/projects/{story['id']}/runs", params={"status": "exploded"})
    assert r.status_code == 422


def test_a_viewer_reads_it_and_an_outsider_does_not(world, client, story, engine):
    assert len(_runs(world, client, story["id"], who=world.viewer)["items"]) == 6
    stranger = IdentityWorld.create(engine)
    outsider = stranger.person("runs-outsider")
    stranger.bind(outsider, "owner")
    with stranger.acting_as(stranger.ctx(outsider)):
        r = client.get(f"/v1/projects/{story['id']}/runs")
    assert r.status_code in (403, 404)


def test_limit_zero_says_only_whether_the_page_is_on(world, client, story, monkeypatch):
    got = _runs(world, client, story["id"], limit=0)
    assert got["enabled"] is True and got["items"] == []
    from boss_engine.services.project_experience import overview

    monkeypatch.setattr(overview, "page_v2", lambda: False)
    assert _runs(world, client, story["id"], limit=0)["enabled"] is False
    with world.acting_as(world.ctx(world.owner)):
        ov = client.get(f"/v1/projects/{story['id']}/overview").json()
    assert ov["page"] == {"v2": False}


def test_each_row_carries_its_own_rerun_and_retry_as_the_run_offers_them(world, client, story):
    rows = {i["id"]: i for i in _runs(world, client, story["id"])["items"]}
    for r in rows.values():
        assert {a["key"] for a in r["actions"]} <= {"rerun", "retry_step"}
        assert all("enabled" in a and "label" in a for a in r["actions"])
    # A finished run offers Rerun; a failed one's stopped step offers Retry (the run's own verdicts).
    assert any(a["key"] == "rerun" for a in rows[story["new_good"]]["actions"])
    retry = next((a for a in rows[story["failed"]]["actions"] if a["key"] == "retry_step"), None)
    assert retry is not None and retry.get("step_id")
