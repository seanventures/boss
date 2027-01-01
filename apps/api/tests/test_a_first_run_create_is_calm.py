"""A first run's Create and start (first-run walk 2027-01-01, a student's journey):

  * "Creating…" showed for about four minutes with nothing else: Create and start now records
    the step it is on (checking, project, repository, team, ready, agents) where any API
    instance can read it, and the console shows it. The steps carry when each began, so the
    slow step of a slow create is on record (recorded here as junit properties too).
  * "Confirm it's you" interrupted a solo owner's LOCAL Create and start: making a project and
    its own empty repository on this machine changes nothing that exists and reaches nothing
    outside BOSS, so it needs no fresh second factor. Making a GitHub repository in someone's
    account still does.
"""
from __future__ import annotations

import uuid

from sqlalchemy import text

from apps.api.app.routers import add_project as route
from apps.api.tests.test_add_a_project_understands_and_creates_in_one_go import (  # noqa: F401
    WORDS, client, world)

START_ANYWAY = ["repository", "model", "deployment_target", "notify_channel"]


def _local(world, name: str, **extra):
    return {"context_project_id": world.project_a, "kind": "idea", "name": name, "words": WORDS,
            "code_location": "local", "start_anyway": START_ANYWAY, **extra}


def _create(client, body):
    """POST it; a refusal for what this install lacks is started anyway (the keys it named), the
    way the console's Start anyway does, so the test reaches the start on any install."""
    r = client.post("/v1/add-project", json=body)
    said = r.json()
    if r.status_code == 409 and said.get("step") == "start" and not said.get("created"):
        missing = [m["key"] for m in (said.get("readiness") or {}).get("missing") or []]
        if missing:
            body.update(start_anyway=sorted({*body["start_anyway"], *missing}))
            if body.get("progress_token"):
                body["progress_token"] = uuid.uuid4().hex   # a new press, its own steps
            r = client.post("/v1/add-project", json=body)
    return r


def _made(engine, name: str) -> bool:
    with engine.connect() as db:
        return bool(db.execute(text("SELECT 1 FROM projects WHERE name = :n"), {"n": name}).first())


def test_a_lapsed_owner_creates_a_local_app_and_a_github_repo_still_asks(client, world, engine):
    lapsed = world.ctx(world.owner, mfa=False)
    name = f"Idea wall {uuid.uuid4().hex[:6]}"
    with world.acting_as(lapsed):
        made = _create(client, _local(world, name))
    assert made.json().get("error") != "step_up_required", made.text
    assert made.status_code != 401, made.text
    assert _made(engine, name), made.text

    other = f"Word of the day {uuid.uuid4().hex[:6]}"
    with world.acting_as(lapsed):
        asked = client.post("/v1/add-project", json={
            **_local(world, other), "code_location": "github",
            "new_repo": {"owner": "acme", "repo": f"wotd-{uuid.uuid4().hex[:5]}", "private": True}})
    assert asked.status_code == 401 and asked.json()["error"] == "step_up_required", asked.text
    assert not _made(engine, other)


def test_create_and_start_says_each_step_as_it_runs(client, world, engine, record_property):
    token = uuid.uuid4().hex
    name = f"Steps {uuid.uuid4().hex[:6]}"
    with world.acting_as(world.ctx(world.owner, mfa=True)):
        body = _local(world, name, progress_token=token)
        made = _create(client, body)
        token = body["progress_token"]
        read = client.get(f"/v1/projects/{world.project_a}/add-project/progress",
                          params={"token": token})
    assert made.status_code in (200, 409), made.text
    assert read.status_code == 200, read.text
    steps = read.json()["steps"]
    keys = [s["key"] for s in steps]
    # In the order they ran, each said in words a person reads.
    assert keys[:6] == ["checking", "project", "repository", "team", "ready", "agents"], keys
    assert all(s["label"] == route.PROGRESS_WORDS[s["key"]] for s in steps)
    assert read.json()["now"] == steps[-1]["label"]
    if made.status_code == 200:
        assert keys[-1] == "done"
    # THE PROFILE: how long each step took, on record for the slow-create hunt.
    seconds = route.step_seconds(steps)
    for key, took in seconds.items():
        record_property(f"create_step_{key}_s", took)
    print("create steps (s):", seconds)
    assert all(took >= 0 for took in seconds.values())

    # Stateless: another instance reads the same rows (a fresh connection, no process memory).
    with engine.connect() as db:
        kept = db.execute(text("SELECT actor, jsonb_array_length(steps) FROM add_project_progress "
                               "WHERE token = :t"), {"t": token}).first()
    assert kept is not None and kept[1] == len(steps)

    # Only the person who pressed reads it; a token that is not one reads nothing.
    with world.acting_as(world.ctx(world.viewer, mfa=True)):
        theirs = client.get(f"/v1/projects/{world.project_a}/add-project/progress",
                            params={"token": token})
    assert theirs.status_code == 200 and theirs.json()["steps"] == [], theirs.text
    with world.acting_as(world.ctx(world.owner, mfa=True)):
        junk = client.get(f"/v1/projects/{world.project_a}/add-project/progress",
                          params={"token": "x\n' OR 1=1"})
    assert junk.status_code == 200 and junk.json() == {"steps": [], "now": None}


def test_step_seconds_measures_each_step_to_the_next():
    steps = [{"key": "checking", "at": "2027-01-01T10:00:00+00:00"},
             {"key": "project", "at": "2027-01-01T10:00:01+00:00"},
             {"key": "agents", "at": "2027-01-01T10:00:31+00:00"}]
    assert route.step_seconds(steps, "2027-01-01T10:00:33+00:00") == {
        "checking": 1.0, "project": 30.0, "agents": 2.0}
