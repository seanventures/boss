"""Runs carry tags, are found by them, and are stopped and purged by filter (BOSSAPP-1519).

Before: runs were found by workflow, status and title only, and stopped or removed one at a
time, with nothing recording what a clean-up deleted. The acceptance, end to end over HTTP: tag
50 runs, find them by tag (paged, stable), stop 20 by filter, purge 10 — and the organisation's
audit log shows the purge, with the ids, the filter, the reason and who.

Around it, the guards: a bulk action acts only on the count the person confirmed, never on
another project's runs, never on a run on hold, never on a run its own button would refuse; a
purge needs a filter and a reason.
"""
from __future__ import annotations

import json
from uuid import uuid4

import pytest
from sqlalchemy import text

from boss_engine.identity import audit
from boss_engine.services import workflows

PROJECT = "boss-dogfood"
OTHER = "runtags-other"


@pytest.fixture
def workflow(engine):
    key = f"tags_{uuid4().hex[:10]}"
    with engine.begin() as c:
        c.execute(text("INSERT INTO projects (id, workspace_id, name, slug) "
                       "SELECT :o, workspace_id, 'Other', :o FROM projects WHERE id = :p "
                       "ON CONFLICT (id) DO NOTHING"), {"o": OTHER, "p": PROJECT})
        versions = {}
        for project in (PROJECT, OTHER):
            definition = workflows.create_definition(
                c, project_id=project, workflow_key=key, name="Tagged", description=None,
                actor="ceo", namespace=workflows.PRODUCT_NAMESPACE)
            versions[project] = workflows.publish_version(
                c, project_id=project, definition_id=definition["id"], actor="ceo",
                spec={"entry_step": "say", "steps": [
                    {"id": "say", "kind": "capability",
                     "binding": {"capability": "notify", "inputs": {"message": "on"}},
                     "next": []},
                ]})["id"]
    return key, versions


def _start(engine, version_id, project=PROJECT, title="tagged run"):
    with engine.begin() as c:
        return workflows.start_run(
            c, project_id=project, actor="ceo", input_data={"directive": "x", "title": title},
            dedupe_key=f"dk_{uuid4().hex[:10]}", workflow_version_id=version_id)["id"]


def _tag(client, run_id, tags, project=PROJECT):
    response = client.post(f"/v1/delivery-workflows/runs/{run_id}/tags",
                           json={"project_id": project, "actor": "ceo", "set": tags})
    assert response.status_code == 200, response.text
    return response.json()["tags"]


def _search(client, **params):
    response = client.get("/v1/delivery-workflows/runs/search",
                          params={"project_id": PROJECT, **params})
    assert response.status_code == 200, response.text
    return response.json()


def _bulk(client, route, **body):
    return client.post(f"/v1/delivery-workflows/runs/bulk/{route}",
                       json={"project_id": PROJECT, "actor": "ceo", **body})


def _statuses(engine, ids):
    with engine.begin() as c:
        return dict(c.execute(text("SELECT id, status FROM workflow_runs WHERE id = ANY(:i)"),
                              {"i": list(ids)}).all())


def test_tag_fifty_find_them_stop_twenty_purge_ten_and_the_audit_shows_it(
        client, engine, workflow):
    key, versions = workflow
    batch = uuid4().hex[:8]
    runs = [_start(engine, versions[PROJECT], title=f"run {i}") for i in range(50)]
    for i, run_id in enumerate(runs):
        _tag(client, run_id, {"batch": batch, "group": "stop" if i < 20 else "keep"})
    noise = [_start(engine, versions[PROJECT]) for _ in range(3)]   # untagged: never selected

    # FOUND BY TAG, paged with a cursor that neither skips nor repeats.
    first = _search(client, tag=[f"batch={batch}"], limit=20)
    assert first["total"] == 50 and len(first["runs"]) == 20
    seen = [r["id"] for r in first["runs"]]
    cursor = first["next_cursor"]
    while cursor:
        page = _search(client, tag=[f"batch={batch}"], limit=20, cursor=cursor)
        seen += [r["id"] for r in page["runs"]]
        cursor = page["next_cursor"]
    assert sorted(seen) == sorted(runs) and len(set(seen)) == 50
    assert first["runs"][0]["tags"]["batch"] == batch
    # The console's list filters with the same rule and carries the tags.
    listed = client.get("/v1/delivery-workflows/runs", params={
        "project_id": PROJECT, "limit": 100, "tag": [f"batch={batch}", "group=stop"]})
    assert listed.status_code == 200, listed.text
    assert {r["id"] for r in listed.json()["runs"]} == set(runs[:20])
    assert all(r["tags"]["group"] == "stop" for r in listed.json()["runs"])

    # STOP 20 BY FILTER: preview, then act for exactly the runs the preview showed.
    stop_filter = {"tag": [f"batch={batch}", "group=stop"]}
    preview = _bulk(client, "preview", action="cancel", **stop_filter)
    assert preview.status_code == 200, preview.text
    assert preview.json()["count"] == 20 and preview.json()["matched"] == 20
    unconfirmed = _bulk(client, "cancel", reason="clean-up", **stop_filter)
    assert unconfirmed.status_code == 422 and "selection" in unconfirmed.json()["detail"]
    stale = _bulk(client, "cancel", selection="0" * 32, reason="clean-up", **stop_filter)
    assert stale.status_code == 409 and stale.json()["error"] == "selection_changed"
    assert stale.json()["preview"]["count"] == 20
    assert set(_statuses(engine, runs).values()) == {"running"}, "a stale confirm stops nothing"
    stopped = _bulk(client, "cancel", selection=preview.json()["selection"], reason="clean-up",
                    **stop_filter)
    assert stopped.status_code == 200, stopped.text
    assert sorted(stopped.json()["cancelled"]) == sorted(runs[:20])
    after = _statuses(engine, runs + noise)
    assert [after[r] for r in runs[:20]] == ["cancelled"] * 20
    assert {after[r] for r in runs[20:] + noise} == {"running"}

    # PURGE 10 of the stopped ones, in a batch of ten.
    purge_filter = {"tag": [f"batch={batch}"], "status": ["cancelled"], "limit": 10}
    preview = _bulk(client, "preview", action="purge", **purge_filter).json()
    assert preview["count"] == 10 and preview["remaining"] == 10
    # The 30 still running matched the tag and are not purgeable: said, not silently skipped.
    assert preview["matched"] == 20
    refused = _bulk(client, "purge", selection=preview["selection"], **purge_filter)
    assert refused.status_code == 422 and "why" in refused.json()["detail"]
    purged = _bulk(client, "purge", selection=preview["selection"],
                   reason="test clean-up of batch", **purge_filter)
    assert purged.status_code == 200, purged.text
    deleted = purged.json()["deleted"]
    assert len(deleted) == 10 and set(deleted) <= set(runs[:20]) and purged.json()["audited"]
    assert set(_statuses(engine, runs)) == set(runs) - set(deleted)
    assert _search(client, tag=[f"batch={batch}"])["total"] == 40

    # THE AUDIT LOG SHOWS IT: what, how many, which filter, why and who — on an intact chain.
    with engine.begin() as c:
        row = c.execute(text(
            "SELECT org_id, details, target_id, permission FROM identity_security_events "
            "WHERE event_type = 'workflow_run.purged' AND details->>'reason' = :why "
            "ORDER BY seq DESC LIMIT 1"), {"why": "test clean-up of batch"}).mappings().one()
        details = row["details"] if isinstance(row["details"], dict) else json.loads(row["details"])
        assert sorted(details["run_ids"]) == sorted(deleted) and details["deleted"] == 10
        assert details["filter"]["tags"] == [f"batch={batch}"]
        assert details["filter"]["status"] == ["cancelled"]
        assert details["actor"] and row["target_id"] == PROJECT
        assert row["permission"] == "workflow_run:delete"
        assert audit.verify_chain(row["org_id"], db=c).ok


def test_a_run_started_with_tags_carries_them_and_bad_ones_refuse_the_start(
        client, engine, workflow):
    key, _ = workflow
    response = client.post("/v1/delivery-workflows/start", json={
        "project_id": PROJECT, "actor": "ceo", "workflow_key": key,
        "input": {"directive": "build it"}, "tags": {"ticket": "BOSS-42", "Release": "r7"}})
    assert response.status_code == 200, response.text
    run_id = response.json()["run"]["id"]
    found = _search(client, tag=["ticket=BOSS-42"])
    assert [r["id"] for r in found["runs"]] == [run_id]
    assert found["runs"][0]["tags"] == {"ticket": "BOSS-42", "release": "r7"}
    for bad, words in (({"Bad Key": "x"}, "is not allowed"),
                       ({"secret": "abc"}, "names a credential"),
                       ({f"k{i}": "v" for i in range(40)}, "at most 32")):
        refused = client.post("/v1/delivery-workflows/start", json={
            "project_id": PROJECT, "actor": "ceo", "workflow_key": key,
            "input": {"directive": "build it"}, "tags": bad})
        assert refused.status_code == 422 and words in refused.json()["detail"], refused.text


def test_tags_are_changed_and_removed_and_bounded(client, engine, workflow):
    _, versions = workflow
    run_id = _start(engine, versions[PROJECT])
    assert _tag(client, run_id, {"a": "1", "b": "2"}) == {"a": "1", "b": "2"}
    response = client.post(f"/v1/delivery-workflows/runs/{run_id}/tags", json={
        "project_id": PROJECT, "actor": "ceo", "set": {"a": "3"}, "remove": ["b"]})
    assert response.json()["tags"] == {"a": "3"}
    too_many = client.post(f"/v1/delivery-workflows/runs/{run_id}/tags", json={
        "project_id": PROJECT, "actor": "ceo", "set": {f"k{i}": "v" for i in range(32)}})
    assert too_many.status_code == 422 and "at most 32" in too_many.json()["detail"]
    # Another project's run is not reachable by naming it under this project.
    other_run = _start(engine, versions[OTHER], project=OTHER)
    missing = client.post(f"/v1/delivery-workflows/runs/{other_run}/tags", json={
        "project_id": PROJECT, "actor": "ceo", "set": {"a": "1"}})
    assert missing.status_code == 404


def test_a_bulk_action_never_reaches_another_projects_runs(client, engine, workflow):
    _, versions = workflow
    batch = uuid4().hex[:8]
    mine = _start(engine, versions[PROJECT])
    theirs = _start(engine, versions[OTHER], project=OTHER)
    _tag(client, mine, {"batch": batch})
    _tag(client, theirs, {"batch": batch}, project=OTHER)
    with engine.begin() as c:
        c.execute(text("UPDATE workflow_runs SET status='cancelled' WHERE id = ANY(:i)"),
                  {"i": [mine, theirs]})
    # Named by id AND by tag: still only this project's run.
    preview = _bulk(client, "preview", action="purge", tag=[f"batch={batch}"],
                    run_ids=[mine, theirs]).json()
    assert preview["run_ids"] == [mine] and preview["matched"] == 1
    purged = _bulk(client, "purge", selection=preview["selection"], reason="cross-project check",
                   tag=[f"batch={batch}"], run_ids=[mine, theirs]).json()
    assert purged["deleted"] == [mine]
    assert _statuses(engine, [theirs]) == {theirs: "cancelled"}


def test_a_purge_needs_a_filter_and_never_takes_a_run_on_hold_or_still_going(
        client, engine, workflow):
    _, versions = workflow
    batch = uuid4().hex[:8]
    held, done, live = (_start(engine, versions[PROJECT]) for _ in range(3))
    for run_id in (held, done, live):
        _tag(client, run_id, {"batch": batch})
    _tag(client, held, {"hold": "legal-42"})
    with engine.begin() as c:
        c.execute(text("UPDATE workflow_runs SET status='completed' WHERE id = ANY(:i)"),
                  {"i": [held, done]})
    everything = _bulk(client, "preview", action="purge")
    assert everything.status_code == 422 and "Name what to act on" in everything.json()["detail"]
    preview = _bulk(client, "preview", action="purge", tag=[f"batch={batch}"]).json()
    assert preview["run_ids"] == [done]
    assert preview["refused"][0]["id"] == held and "on hold" in preview["refused"][0]["reason"]
    assert preview["not_applicable"]["count"] == 1   # the run still going
    # Asking to purge running runs selects none — never "every status".
    running = _bulk(client, "preview", action="purge", tag=[f"batch={batch}"],
                    status=["running"]).json()
    assert running["count"] == 0 and running["not_applicable"]["count"] == 1
    purged = _bulk(client, "purge", selection=preview["selection"], reason="hold check",
                   tag=[f"batch={batch}"]).json()
    assert purged["deleted"] == [done]
    assert set(_statuses(engine, [held, live])) == {held, live}


def test_a_batch_is_bounded_and_says_what_is_left(client, engine, workflow):
    _, versions = workflow
    batch = uuid4().hex[:8]
    runs = [_start(engine, versions[PROJECT]) for _ in range(5)]
    for run_id in runs:
        _tag(client, run_id, {"batch": batch})
    preview = _bulk(client, "preview", action="cancel", tag=[f"batch={batch}"], limit=2).json()
    assert preview["count"] == 2 and preview["remaining"] == 3 and preview["limit"] == 2
    huge = _bulk(client, "preview", action="cancel", tag=[f"batch={batch}"], limit=10_000).json()
    assert huge["limit"] == 100
    rerun = _bulk(client, "preview", action="rerun", tag=[f"batch={batch}"], limit=500).json()
    assert rerun["limit"] == 20 and rerun["count"] == 0   # none is finished yet


def test_run_again_in_bulk_starts_each_once_through_the_start_door(client, engine, workflow):
    _, versions = workflow
    batch = uuid4().hex[:8]
    runs = [_start(engine, versions[PROJECT]) for _ in range(2)]
    for run_id in runs:
        _tag(client, run_id, {"batch": batch})
    with engine.begin() as c:
        c.execute(text("UPDATE workflow_runs SET status='completed' WHERE id = ANY(:i)"),
                  {"i": runs})
    flt = {"tag": [f"batch={batch}"], "status": ["completed"]}
    preview = _bulk(client, "preview", action="rerun", **flt).json()
    assert preview["count"] == 2
    press = {"selection": preview["selection"], "request_key": "press-1", **flt}
    first = _bulk(client, "rerun", **press)
    assert first.status_code == 200, first.text
    started = first.json()["started"]
    assert sorted(s["id"] for s in started) == sorted(runs) and first.json()["already"] == []
    new_ids = [s["new_run_id"] for s in started]
    # The re-runs carry the tags of the run they repeat.
    assert _search(client, tag=[f"batch={batch}"], status=["running"])["total"] == 2
    # The same press retried: the runs it started, said as such — nothing new, nothing claimed.
    again = _bulk(client, "rerun", **press).json()
    assert again["started"] == [] and sorted(a["new_run_id"] for a in again["already"]) == sorted(new_ids)
    # A NEW press starts new runs (a fixed key per source run made every later press a no-op
    # that said "started").
    second = _bulk(client, "rerun", **{**press, "request_key": "press-2"}).json()
    assert len(second["started"]) == 2
    assert not {s["new_run_id"] for s in second["started"]} & set(new_ids)
    assert _search(client, tag=[f"batch={batch}"], status=["running"])["total"] == 4


def test_the_agents_start_workflow_tags_its_run_and_refuses_bad_tags(client, engine, workflow):
    """The MCP door takes the same tags, under the same rules, as the console's start."""
    from boss_engine.context import EngineContext
    from boss_engine.tools import build_default_registry

    from apps.api.app.config import get_settings

    key, _ = workflow
    ctx = EngineContext(settings=get_settings(), engine=engine)
    registry = build_default_registry()
    args = {"workflow_key": key, "directive": "say hello", "title": "Hello",
            "tags": {"ticket": "BOSS-7"}, "project_id": PROJECT}
    out = registry.invoke("start_workflow", ctx, project_id=PROJECT, actor="ceo", args=args)
    if out.get("missing"):
        out = registry.invoke("start_workflow", ctx, project_id=PROJECT, actor="ceo",
                              args={**args, "start_anyway": [m["key"] for m in out["missing"]]})
    assert out.get("run_id"), out
    assert out["tags"] == {"ticket": "BOSS-7"} and "tags" not in (out.get("ignored_args") or [])
    assert [r["id"] for r in _search(client, tag=["ticket=BOSS-7"])["runs"]] == [out["run_id"]]
    refused = registry.invoke("start_workflow", ctx, project_id=PROJECT, actor="ceo",
                              args={**args, "tags": {"Bad Key": "x"}})
    assert refused["ok"] is False and "is not allowed" in refused["error"]


def test_a_purge_confirmed_for_some_runs_never_deletes_others_of_the_same_count(
        client, engine, workflow):
    """The review's case: preview A,B; untag A, tag C; the count is still 2. The confirmation
    names the runs, so the purge is refused and nothing is deleted."""
    _, versions = workflow
    batch = uuid4().hex[:8]
    a, b, c = (_start(engine, versions[PROJECT]) for _ in range(3))
    with engine.begin() as conn:
        conn.execute(text("UPDATE workflow_runs SET status='completed' WHERE id = ANY(:i)"),
                     {"i": [a, b, c]})
    for run_id in (a, b):
        _tag(client, run_id, {"batch": batch})
    flt = {"tag": [f"batch={batch}"]}
    preview = _bulk(client, "preview", action="purge", **flt).json()
    assert sorted(preview["run_ids"]) == sorted([a, b])
    client.post(f"/v1/delivery-workflows/runs/{a}/tags",
                json={"project_id": PROJECT, "actor": "ceo", "remove": ["batch"]})
    _tag(client, c, {"batch": batch})
    swapped = _bulk(client, "purge", selection=preview["selection"], reason="swap check", **flt)
    assert swapped.status_code == 409, swapped.text
    assert sorted(swapped.json()["preview"]["run_ids"]) == sorted([b, c])
    assert set(_statuses(engine, [a, b, c])) == {a, b, c}, "nothing was deleted"


def test_a_hold_placed_after_the_preview_stops_that_runs_delete(client, engine, workflow,
                                                                monkeypatch):
    """The hold is checked again under the row lock, at the delete itself."""
    from boss_engine.services import run_bulk, run_tags

    _, versions = workflow
    batch = uuid4().hex[:8]
    one, two = (_start(engine, versions[PROJECT]) for _ in range(2))
    with engine.begin() as conn:
        conn.execute(text("UPDATE workflow_runs SET status='completed' WHERE id = ANY(:i)"),
                     {"i": [one, two]})
    for run_id in (one, two):
        _tag(client, run_id, {"batch": batch})
    real = run_bulk.confirmed

    def confirmed_then_held(connection, *args, **kwargs):
        current = real(connection, *args, **kwargs)
        # The hold lands after the confirmation was checked and before the deletes.
        run_tags.set_tags(connection, PROJECT, one, actor="ceo", tags={"hold": "legal-9"})
        return current
    monkeypatch.setattr(run_bulk, "confirmed", confirmed_then_held)
    with engine.begin() as conn:
        f = run_tags.parse_filter(tag=[f"batch={batch}"])
        selection = run_bulk.plan(conn, PROJECT, f, "purge")["selection"]
        out = run_bulk.purge(conn, PROJECT, f, actor="ceo", reason="hold race",
                             selection=selection)
    assert out["deleted"] == [two]
    assert out["refused"][0]["id"] == one and "on hold" in out["refused"][0]["reason"]
    assert set(_statuses(engine, [one, two])) == {one}


def test_a_has_key_filter_and_the_run_page_carry_tags(client, engine, workflow):
    _, versions = workflow
    key = f"k{uuid4().hex[:8]}"
    run_id = _start(engine, versions[PROJECT])
    _tag(client, run_id, {key: "a,b"})
    # One `tag` string is one term, commas and all, as the repeated query form is.
    assert [r["id"] for r in _search(client, tag=[f"{key}=a,b"])["runs"]] == [run_id]
    assert [r["id"] for r in _search(client, tag=[key])["runs"]] == [run_id]
    detail = client.get(f"/v1/workflow-runs/{run_id}", params={"project_id": PROJECT})
    assert detail.status_code == 200 and detail.json()["tags"] == {key: "a,b"}


def test_a_rerun_refused_for_consent_says_so_in_words():
    from fastapi import HTTPException

    from apps.api.app.routers.workflow_run_bulk import _refusal_words

    words = _refusal_words(HTTPException(status_code=409, detail={
        "error": "consent_required", "agents": [{"name": "Builder"}]}))
    assert "consent" in words and "Builder" in words and "consent_required" not in words
    missing = _refusal_words(HTTPException(status_code=409, detail={
        "message": "Not ready.", "missing": [{"key": "model", "label": "A model"}]}))
    assert missing == "Not ready. Missing: A model."
