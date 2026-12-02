"""A BUILD WAITING ON THE ENVIRONMENT NEVER SAYS "RUNNING" (BOSSAPP-1561).

"proper error info to user": a build parked on no internet, a login, a limit or the disk had
status `running` and nothing else to say. It is `waiting_on_environment` now, and every surface
reads it the same way: the build card (factory_view.build_state), its why line on the card,
Project › Work and the Command Center (stuck_work.wait_reason), the Work list's state
(attempt_state), `boss runs inspect` (run_inspector), the Command Center banners (one per
blocker). When it clears the build goes back to `running` with "Resumed at HH:MM" on its
timeline.
"""
from __future__ import annotations

import os
import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine, text

from boss_engine.services import environment_blockers as eb
from boss_engine.services import factory_view, stuck_work
from boss_engine.services.project_experience.work import attempt_state

WAIT = {"key": "network_down:network", "cause": "network_down", "label": "the network",
        "headline": "No internet on this host.",
        "fix": "Check this host's network. It resumes by itself the moment api.github.com answers.",
        "since": "2026-12-02T13:02:00+00:00"}


def _run(**kw):
    return {"id": "crun_env", "status": eb.WAITING_STATUS, "phase": "coding",
            "finalize_ctx": {"waiting_on_environment": WAIT}, "created_at": None,
            "updated_at": None, **kw}


def test_the_build_card_says_waiting_on_what_since_when_and_the_fix():
    st = factory_view.build_state(_run())
    assert st["state"] == "env_wait" and st["verb"] == "Waiting"
    assert st["word"] == "Waiting on the network · since 13:02 UTC"
    assert "No internet on this host." in st["tip"] and "resumes by itself" in st["tip"]


def test_the_why_line_every_surface_draws_is_the_environment():
    why = stuck_work.wait_reason(None, _run(), job=None)
    assert why["code"] == "environment:network_down" and why["who"] == "boss"
    assert why["words"] == "Waiting on the network · since 13:02 UTC"
    assert why["detail"].startswith("No internet on this host. Check this host's network.")


def test_the_work_list_never_calls_it_stalled_or_failed():
    state, since = attempt_state({"status": eb.WAITING_STATUS}, datetime.now(timezone.utc), 900)
    assert (state, since) == ("running", None)


def test_a_parked_build_is_never_stalled_while_its_job_waits_and_is_when_it_has_none():
    from datetime import timedelta

    from boss_engine.services.run_liveness import stalled_since

    now = datetime.now(timezone.utc)
    quiet = now - timedelta(hours=2)
    assert stalled_since(status=eb.WAITING_STATUS, phase="coding", last_activity=quiet,
                         live_job=True, now=now, horizon_seconds=900) is None
    assert stalled_since(status=eb.WAITING_STATUS, phase="coding", last_activity=quiet,
                         live_job=False, now=now, horizon_seconds=900) == quiet


def test_the_new_status_is_live_everywhere_a_live_build_is_listed():
    from boss_engine.services import build_failure, code_task_service, deploy_repair, failure_owner

    for live in (failure_owner._BUILD_LIVE, code_task_service.FOLLOWUP_IN_FLIGHT,
                 deploy_repair._BUILD_WORKING, build_failure._LIVE_BUILD):
        assert eb.WAITING_STATUS in live


# ── on Postgres: park, the banner, resume ────────────────────────────────────────────────────

TEST_DB = os.environ.get("BOSS_TEST_DATABASE_URL", "")


@pytest.fixture()
def pg():
    if not TEST_DB.startswith("postgres"):
        pytest.skip("needs BOSS_TEST_DATABASE_URL")
    eng = create_engine(TEST_DB, future=True)
    with eng.begin() as c:
        c.execute(text("DELETE FROM system_state WHERE key = :k"), {"k": eb.KEY})
        pid = c.execute(text("SELECT id FROM projects ORDER BY created_at LIMIT 1")).scalar()
    if pid is None:
        pytest.skip("no project")
    yield eng, pid
    with eng.begin() as c:
        c.execute(text("DELETE FROM system_state WHERE key = :k"), {"k": eb.KEY})
    eng.dispose()


def test_a_parked_build_is_waiting_shows_one_banner_and_resumes_running(pg):
    from boss_engine.services import run_inspector

    eng, pid = pg
    run_ids = [f"crun_env_{uuid.uuid4().hex[:8]}" for _ in range(2)]
    with eng.begin() as c:
        for rid in run_ids:
            c.execute(text("INSERT INTO code_task_runs (id, project_id, title, status) "
                           "VALUES (:i, :p, 'env test', 'running')"), {"i": rid, "p": pid})
    blocker = eb.classify("claude CLI exited 1: Not logged in · Please run /login",
                          source_id="anthropic_claude_code")
    for rid in run_ids:
        out = eb.park_build(eng, object(), rid, pid, None, blocker, stage="implement")
        assert out["status"] == eb.WAITING_STATUS
    with eng.begin() as c:
        rows = c.execute(text("SELECT status, finalize_ctx FROM code_task_runs WHERE id = ANY(:i)"),
                         {"i": run_ids}).mappings().all()
        assert {r["status"] for r in rows} == {eb.WAITING_STATUS}, "never `running` while parked"
        banners = eb.banners(c)
        inspected = run_inspector._environment_wait(c, "build", run_ids[0])
    # One banner for the blocker, however many builds wait on it.
    mine = [b for b in banners if b["key"] == blocker.key]
    assert len(mine) == 1 and mine[0]["waiting"] == 2
    assert mine[0]["headline"].startswith("Waiting on Claude Code sign-in · since ")
    assert mine[0]["action"] == "Run `boss connect claude` or Setup › Models › Sign in."
    assert inspected["words"] == mine[0]["headline"] and "boss connect claude" in inspected["fix"]

    with eng.begin() as c:
        done = eb.resolve(c, blocker.key, by="test")
        assert done["woken_builds"] == 2
        rows = c.execute(text("SELECT status, finalize_ctx FROM code_task_runs WHERE id = ANY(:i)"),
                         {"i": run_ids}).mappings().all()
        assert {r["status"] for r in rows} == {"running"}
        assert all(r["finalize_ctx"]["waiting_on_environment"]["resumed_at"] for r in rows)
        said = c.execute(text("SELECT data->>'sentence' FROM events WHERE event_type = "
                              "'code_task.resumed_from_environment' AND entity_id = :r"),
                         {"r": run_ids[0]}).scalar()
        assert said.startswith("Resumed at ") and "Claude Code sign-in is back" in said
        run = {"id": run_ids[0], "finalize_ctx": {}, "state": {}, "status": "running",
               "phase": "coding", "created_at": None, "updated_at": None}
        story = [r for r in factory_view._story(
            c, pid, run, factory_view.Facts(), factory_view.build_state(run), [], None,
            datetime.now(timezone.utc), None) if str(r.get("what", "")).startswith("env_")]
        assert [r["what"] for r in story] == ["env_waiting", "env_resumed"]
        c.execute(text("DELETE FROM code_task_runs WHERE id = ANY(:i)"), {"i": run_ids})


def test_a_parked_build_still_holds_its_branch(pg):
    from boss_engine.services.code_task_service import lineage_branch_owner

    eng, pid = pg
    rid = f"crun_env_{uuid.uuid4().hex[:8]}"
    with eng.begin() as c:
        c.execute(text("INSERT INTO code_task_runs (id, project_id, title, status) "
                       "VALUES (:i, :p, 'env test', :s)"), {"i": rid, "p": pid, "s": eb.WAITING_STATUS})
        owner = lineage_branch_owner(c, pid, rid)
        c.execute(text("DELETE FROM code_task_runs WHERE id = :i"), {"i": rid})
    assert owner is not None and owner["id"] == rid


def test_an_orphaned_park_is_handed_back(pg):
    eng, pid = pg
    rid = f"crun_env_{uuid.uuid4().hex[:8]}"
    with eng.begin() as c:
        c.execute(text("INSERT INTO code_task_runs (id, project_id, title, status, finalize_ctx, "
                       "updated_at) VALUES (:i, :p, 'env test', :s, CAST(:f AS jsonb), "
                       "now() - interval '10 minutes')"),
                  {"i": rid, "p": pid, "s": eb.WAITING_STATUS,
                   "f": '{"waiting_on_environment": {"key": "network_down:network"}}'})
    assert rid in eb._unstick_orphans(eng)
    with eng.begin() as c:
        assert c.execute(text("SELECT status FROM code_task_runs WHERE id = :i"),
                         {"i": rid}).scalar() == "running"
        c.execute(text("DELETE FROM code_task_runs WHERE id = :i"), {"i": rid})


def test_the_watcher_runs_in_exactly_one_process(pg):
    eng, _ = pg
    first = eb._hold_leader(eng)
    try:
        assert first is not None
        assert eb._hold_leader(eng) is None, "a second process stands by"
    finally:
        eb._release_leader(first)
    again = eb._hold_leader(eng)
    assert again is not None, "released, the next process takes it"
    eb._release_leader(again)


def test_a_retry_on_another_model_never_names_one():
    import inspect

    src = inspect.getsource(eb.park_step)
    assert "routing can use another" in src and "Routing to" not in src
