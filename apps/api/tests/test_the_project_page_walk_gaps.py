"""THE PROJECT PAGE, AS AN INDEPENDENT WALK FOUND IT (UI walk 2026-12-07, GAPS.md), on Postgres.

* P-1  Change from the project page listed RUN TITLES as apps ("This project has 5 apps (Open
       draft PR bumping esbuild, …)") and held Start. The plan's `app_choices` now holds the
       project's REAL apps: each repository's first app and the apps a person declared new; a
       dependency bump or a fix started fresh in that repository is a change to its app. One app
       is called by the project's name and New work builds onto it without asking.
* P-4  Who does what: the plan's steps say which a person may swap before Start (never a gate),
       the plan lists the crew on duty, and Start carries the person's picks as `step_agents`.
"""
from __future__ import annotations

import json
import uuid

from sqlalchemy import text

from apps.api.tests.test_new_work_goes_through_the_one_start_door import (  # noqa: F401 — fixtures
    client, project, world,
)
from apps.api.tests.test_new_work_picks_a_quality_bar_for_one_run import _start, _stamped


def _build(engine, project_id, run_id, title, *, repo="helpdesk-ai-v3", owner="acme", new_app=False,
           root=None, minutes_ago=0):
    fctx = {"app_id": f"app_{run_id}"}
    if new_app:
        fctx["new_app"] = True
    if root:
        fctx["root_run_id"] = root
    with engine.begin() as db:
        db.execute(text(
            "INSERT INTO code_task_runs (id, project_id, status, phase, title, spec, state, finalize_ctx, "
            "created_at) VALUES (:i, :p, 'completed', 'done', :t, CAST(:s AS JSONB), '{}'::jsonb, "
            "CAST(:f AS JSONB), now() - make_interval(mins => :m))"),
            {"i": run_id, "p": project_id, "t": title, "m": minutes_ago,
             "s": json.dumps({"owner": owner, "repo": repo, "instructions": title}),
             "f": json.dumps(fctx)})


def _plan(world, client, project_id, **params):  # noqa: F811
    with world.acting_as(world.ctx(world.owner)):
        r = client.get(f"/v1/projects/{project_id}/work/plan",
                       params={"kind": "feature", "detail": "true", **params})
    assert r.status_code == 200, r.text
    return r.json()


def _ids(n=1):
    return [f"crun_{uuid.uuid4().hex[:20]}" for _ in range(n)]


def test_a_change_to_the_repository_is_never_offered_as_an_app(world, client, engine, project):  # noqa: F811
    first, bump1, bump2, fix = _ids(4)
    _build(engine, project, first, "Route new tickets to a queue", minutes_ago=600)
    _build(engine, project, bump1, "Open draft PR bumping esbuild", minutes_ago=300)
    _build(engine, project, bump2, "Start the dependencycve workflow to patch lodash", minutes_ago=200)
    _build(engine, project, fix, "Open a draft PR bumping vite", minutes_ago=100)
    got = _plan(world, client, project)
    # The repository's own app is offered; no bump or fix of it is (the project's seed may hold
    # another repository's app, which is its own choice).
    ids = [c["run_id"] for c in got["app_choices"]]
    assert first in ids and not {bump1, bump2, fix} & set(ids)
    assert not any("bumping" in c["app"] or "dependencycve" in c["app"] for c in got["app_choices"])
    # Named, it builds onto it.
    assert _plan(world, client, project, app=first)["anchor"]["run_id"] == first


def test_a_declared_new_app_is_an_app_and_then_new_work_asks_which(world, client, engine, project):  # noqa: F811
    first, bump, board = _ids(3)
    _build(engine, project, first, "HelpDesk", minutes_ago=600)
    _build(engine, project, bump, "Open draft PR bumping esbuild", minutes_ago=300)
    _build(engine, project, board, "Neighborhood Board", new_app=True, minutes_ago=100)
    got = _plan(world, client, project)
    ids = [c["run_id"] for c in got["app_choices"]]
    assert first in ids and board in ids and bump not in ids
    assert {"HelpDesk", "Neighborhood Board"} <= {c["app"] for c in got["app_choices"]}
    assert "apps (" in got["anchor_error"] and "esbuild" not in got["anchor_error"]
    # Named, it builds onto that app.
    assert _plan(world, client, project, app=board)["anchor"]["run_id"] == board


def test_the_plan_says_who_does_each_step_and_who_may_take_it(world, client, project):  # noqa: F811
    got = _plan(world, client, project)
    assert got["steps"], got
    for step in got["steps"]:
        assert isinstance(step["swappable"], bool) and step["why"]
        if step["you"]:
            assert step["swappable"] is False          # a gate is a person's, always
    crew = got["crew"]
    assert crew and all(c["name"] and c["role_key"] != "human" for c in crew)


def test_start_carries_the_step_agents_the_person_chose(world, client, engine, project,  # noqa: F811
                                                        monkeypatch):
    from boss_engine.identity import grants

    monkeypatch.setattr(grants, "repo_guard_active", lambda *a, **k: False)
    with world.acting_as(world.ctx(world.owner)):
        r = _start(client, project, {"kind": "feature", "text": "Add CSV export.",
                                     "step_agents": {"build": "QA "}})
    assert r.status_code == 200, r.text
    assert _stamped(engine, r.json()["run_id"]).get("step_agents") == {"build": "qa"}


def test_step_agents_that_are_not_a_map_of_steps_are_refused(world, client, project):  # noqa: F811
    with world.acting_as(world.ctx(world.owner)):
        r = client.post(f"/v1/projects/{project}/work", json={
            "kind": "feature", "text": "Add CSV export.",
            "step_agents": {f"s{i}": "qa" for i in range(61)}})
    assert r.status_code == 422, r.text
    assert "step_agents" in r.text


def test_change_it_from_a_build_really_starts_a_run_on_that_app(world, client, engine, project,  # noqa: F811
                                                                monkeypatch):
    """The Build drawer's Change it (and the project page's Change with one app) goes through the
    real start door with the app named: the run is recorded, stamped onto that app's build."""
    from boss_engine.identity import grants

    monkeypatch.setattr(grants, "repo_guard_active", lambda *a, **k: False)
    first, bump = _ids(2)
    _build(engine, project, first, "HelpDesk", minutes_ago=600)
    _build(engine, project, bump, "Open draft PR bumping esbuild", minutes_ago=100)
    with world.acting_as(world.ctx(world.owner)):
        r = _start(client, project, {"kind": "feature", "text": "Show the SLA countdown.",
                                     "app": bump})
    assert r.status_code == 200, r.text
    run_id = r.json()["run_id"]
    stamped = _stamped(engine, run_id)
    # A bump's build is not an app: naming it builds onto ITS lineage, never a fresh main build
    # that pretends the bump was the app — and the run is on record (a reload lists it).
    assert stamped.get("extends_run_id") == bump
    with world.acting_as(world.ctx(world.owner)):
        listed = client.get(f"/v1/projects/{project}/runs", params={"q": run_id})
    assert listed.status_code == 200 and any(i["id"] == run_id for i in listed.json()["items"])
