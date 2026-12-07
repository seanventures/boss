"""The start card shows the agent picked for every step, and a swap changes who runs it
(BOSSAPP-1568, T5).

Through the real routes, on real Postgres:
* POST /v1/projects/{id}/work/staffing — the card: who, why, what may be swapped, the candidates
  and why the others cannot; the ONE judgment T4 makes, kept, so Start reuses it;
* POST /v1/projects/{id}/work with `step_agents` — the swap is recorded on the run
  (input.step_agents), with what it moves (Preview follows Build), and with_run_agent then runs
  the step as the swapped agent; refused swaps are 422 with the reason;
* a viewer sees the picks and never makes the model be asked, and cannot start;
* BOSS_START_CARD_AGENTS off: no card, and a swap is refused.
The model is reported connected and the judgment is scripted (Frontend Engineer builds).
"""
from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from apps.api.app import main
from apps.api.app.routers import project_experience as px
from apps.api.tests.identity_fixtures import IdentityWorld
from boss_engine.services import shipped_cast, start_card_staffing, step_agents, step_staffing

UI = ("Sales dashboard: a React screen with responsive charts, accessible forms and a dark mode "
      "for phones")
BUILD_STEP = {"id": "build", "kind": "capability", "binding": {"capability": "build"},
              "captain": "engineering_captain", "default_captain": "engineering_captain"}


@pytest.fixture
def world(engine) -> IdentityWorld:
    w = IdentityWorld.create(engine)
    w.owner = w.person("card-owner")
    w.bind(w.owner, "owner")
    return w


@pytest.fixture
def client():
    return TestClient(main.app, raise_server_exceptions=False)


@pytest.fixture
def project(world, client, engine, monkeypatch) -> str:
    from boss_engine.identity import grants

    monkeypatch.setattr(grants, "repo_guard_active", lambda *a, **k: False)
    monkeypatch.setattr(step_staffing, "_model_ready", lambda *a, **k: True)
    calls: list = []

    def judge(connection, settings, project_id, brief, close, **_):
        calls.append([c["step_id"] for c in close])
        return {"status": "decided", "assignments": {"build": "frontend_engineer"},
                "reasons": {"build": "the screen is UI work"}}

    judge.calls = calls
    monkeypatch.setattr(step_staffing, "ask_model", judge)
    slug = f"card-{uuid.uuid4().hex[:8]}"
    with world.acting_as(world.ctx(world.owner)):
        made = client.post("/v1/projects", json={"name": "Sales", "slug": slug})
    assert made.status_code == 201, made.text
    with engine.begin() as db:
        pid = db.execute(text("SELECT id FROM projects WHERE slug = :s"), {"s": slug}).scalar()
        shipped_cast.install_roles(db, pid, ["engineering_captain", "frontend_engineer",
                                             "backend_engineer"])
    return slug


def _consent(client, refused) -> bool:
    body = refused.json() if refused.status_code == 409 else {}
    if body.get("error") != "consent_required":
        return False
    grant = {"agents": [a["id"] for a in body["agents"]], "permissions": body["permissions"],
             "projects": body["projects"], "kind": "standing", "days": 30, "purpose": body["task"]}
    if body.get("github"):
        grant["github"] = {"repos": body["github"]["repos"], **body["github"]["permissions"]}
    assert client.post("/v1/identity/me/delegations", json=grant).status_code in (200, 201)
    return True


def _missing(refused) -> list:
    body = refused.json() if refused.status_code == 409 else {}
    detail = body.get("detail") if isinstance(body.get("detail"), dict) else body
    ready = detail.get("readiness") if isinstance(detail.get("readiness"), dict) else detail
    return [m["key"] for m in (ready.get("missing") or [])] if isinstance(ready, dict) else []


def _start(client, project, body):
    path = f"/v1/projects/{project}/work"
    r = client.post(path, json=body)
    for _ in range(4):
        if r.status_code != 409:
            return r
        if _consent(client, r):
            r = client.post(path, json=body)
            continue
        missing = _missing(r)
        assert missing, r.text
        body = {**body, "start_anyway": missing}
        r = client.post(path, json=body)
    return r


def _card(client, project, **body):
    r = client.post(f"/v1/projects/{project}/work/staffing",
                    json={"kind": "feature", "text": UI, **body})
    assert r.status_code == 200, r.text
    return r.json()


def _row(card, sid):
    return next(s for s in card["steps"] if s["id"] == sid)


def _run_input(engine, run_id):
    with engine.connect() as db:
        return db.execute(text("SELECT input FROM workflow_runs WHERE id = :r"),
                          {"r": run_id}).scalar()


def test_the_card_shows_who_why_and_start_reuses_the_one_judgment(world, client, engine,
                                                                  project):
    with world.acting_as(world.ctx(world.owner)):
        card = _card(client, project)
        assert card["enabled"] and card["available"] and card["can_start"] is True
        build = _row(card, "build")
        assert (build["agent"]["role_key"], build["tag"], build["swappable"]) == (
            "frontend_engineer", "prompt", True)
        assert build["why"] == "the screen is UI work" and build["why_short"]
        assert build["default"] == "engineering_captain"
        assert {s["kind"] for s in build["signals"]} >= {"brief_fit", "step_fit"}
        cands = {c["role_key"]: c for c in build["candidates"]}
        assert cands["frontend_engineer"]["boss_pick"] and cands["frontend_engineer"]["eligible"]
        assert cands["backend_engineer"]["eligible"]
        assert build["candidates"][0]["role_key"] == "frontend_engineer", "BOSS's pick first"
        refused = [c for c in build["candidates"] if not c["eligible"]]
        assert refused and all(c["blocked_by"] and c["blocked_why"] for c in refused)
        assert _row(card, "preview")["agent"]["role_key"] == "frontend_engineer"
        # A gate and a role agent are locked, with the reason.
        fixed = [s for s in card["steps"] if not s["swappable"]]
        assert fixed and all(s["locked_why"] for s in fixed)
        assert card["counts"]["staffed"] >= 2 and card["model"]["status"] == "decided"
        assert len(step_staffing.ask_model.calls) == 1
        # The same card again, then Start: the kept judgment, never a second model call.
        _card(client, project)
        r = _start(client, project, {"kind": "feature", "text": UI})
    assert r.status_code == 200, r.text
    assert len(step_staffing.ask_model.calls) == 1, "Start reused the card's judgment"
    stored = _run_input(engine, r.json()["run_id"])
    assert stored[step_staffing.RUN_STAFFING]["steps"]["build"]["agent"] == "frontend_engineer"
    assert "step_agents" not in stored, "no swap: T4 staffs the run exactly as before"


def test_a_swap_moves_its_follower_persists_to_the_run_and_runs_the_step(world, client,
                                                                         engine, project):
    with world.acting_as(world.ctx(world.owner)):
        card = _card(client, project, step_agents={"build": "backend_engineer"})
        build, preview = _row(card, "build"), _row(card, "preview")
        assert (build["agent"]["role_key"], build["tag"]) == ("backend_engineer", "picked")
        assert build["previous"] == "frontend_engineer"
        assert (preview["agent"]["role_key"], preview["tag"]) == ("backend_engineer", "follows")
        assert card["start_agents"]["build"] == "backend_engineer"
        assert card["start_agents"]["preview"] == "backend_engineer"
        assert card["refused"] == []
        r = _start(client, project, {"kind": "feature", "text": UI,
                                     "step_agents": {"build": "backend_engineer"}})
    assert r.status_code == 200, r.text
    run_id = r.json()["run_id"]
    stored = _run_input(engine, run_id)
    assert stored[step_agents.RUN_STEP_AGENTS]["build"] == "backend_engineer"
    assert stored[step_agents.RUN_STEP_AGENTS]["preview"] == "backend_engineer"
    # Read again (a reload): the run still says it, and the step runs as the swapped agent.
    assert _run_input(engine, run_id)[step_agents.RUN_STEP_AGENTS]["build"] == "backend_engineer"
    with engine.connect() as db:
        pid = db.execute(text("SELECT id FROM projects WHERE slug = :s"),
                         {"s": project}).scalar()
        as_run = step_agents.with_run_agent(db, pid, dict(BUILD_STEP), stored)
    assert as_run["captain"] == "backend_engineer" and as_run[step_agents.NAMED_ON_START_CARD]


def test_swaps_the_run_cannot_make_are_refused_with_the_reason(world, client, engine, project):
    with world.acting_as(world.ctx(world.owner)):
        card = _card(client, project)
        gate = next(s for s in card["steps"] if not s["swappable"])
        build = _row(card, "build")
        other_work = next(c for c in build["candidates"] if c["blocked_by"] == "skill")
        for picks, words in (({gate["id"]: "backend_engineer"}, "is fixed"),
                             ({"build": other_work["role_key"]}, "cannot run"),
                             ({"build": "nobody_here"}, "not an agent of this project")):
            shown = _card(client, project, step_agents=picks)
            assert shown["refused"] and words in shown["refused"][0]["reason"], shown["refused"]
            r = client.post(f"/v1/projects/{project}/work",
                            json={"kind": "feature", "text": UI, "step_agents": picks})
            assert r.status_code == 422, r.text
            detail = r.json()["detail"]
            assert detail["error"] == "step_agent_refused" and words in detail["message"]
    with engine.connect() as db:
        assert not db.execute(text(
            "SELECT count(*) FROM workflow_runs r JOIN projects p ON p.id = r.project_id "
            "WHERE p.slug = :s"), {"s": project}).scalar(), "a refused swap starts nothing"


def test_whoever_builds_never_checks_on_the_card_and_at_start(world, client, project,
                                                              monkeypatch):
    # Minor Feature has no check step its builders could also take, so Preview is counted as
    # one here (the side table is the only seam): every other rule runs as shipped.
    real = start_card_staffing._side  # noqa: SLF001

    def sides(step):
        return "check" if step_staffing._capability(step)[0] == "preview" else real(step)  # noqa: SLF001

    monkeypatch.setattr(start_card_staffing, "_side", sides)
    with world.acting_as(world.ctx(world.owner)):
        card = _card(client, project)
        preview = _row(card, "preview")
        assert preview["swappable"], preview
        fe = next(c for c in preview["candidates"] if c["role_key"] == "frontend_engineer")
        assert (fe["eligible"], fe["blocked_by"]) == (False, "sod"), "the builder never checks"
        assert "whoever builds never checks" in fe["blocked_why"]
        both = {"build": "backend_engineer", "preview": "backend_engineer"}
        shown = _card(client, project, step_agents=both)
        assert any("whoever builds never checks" in x["reason"] for x in shown["refused"]), shown
        r = client.post(f"/v1/projects/{project}/work",
                        json={"kind": "feature", "text": UI, "step_agents": both})
        assert r.status_code == 422, r.text
        assert "whoever builds never checks" in r.json()["detail"]["message"]


def test_a_viewer_sees_the_picks_never_asks_the_model_and_cannot_start(world, client, project):
    viewer = world.person("card-viewer")
    world.bind(viewer, "viewer")
    with world.acting_as(world.ctx(viewer)):
        card = _card(client, project)
        assert card["available"] and card["can_start"] is False and card["may_judge"] is False
        assert card["can_add_agents"] is False
        assert _row(card, "build")["agent"], "the picks are shown read-only"
        assert step_staffing.ask_model.calls == [], "a viewer never makes the model be asked"
        r = client.post(f"/v1/projects/{project}/work",
                        json={"kind": "feature", "text": UI,
                              "step_agents": {"build": "backend_engineer"}})
        assert r.status_code == 403, r.text


def test_the_switch_off_shows_no_card_and_refuses_a_swap(world, client, project, monkeypatch):
    monkeypatch.setattr(px._settings, "start_card_agents_enabled", False)
    with world.acting_as(world.ctx(world.owner)):
        card = _card(client, project)
        assert card["enabled"] is False and card["steps"] == []
        r = client.post(f"/v1/projects/{project}/work",
                        json={"kind": "feature", "text": UI,
                              "step_agents": {"build": "backend_engineer"}})
        assert r.status_code == 422 and "BOSS_START_CARD_AGENTS" in r.json()["detail"]["message"]


# ── The re-plan, pure ────────────────────────────────────────────────────────────────────────


def _spec():
    def step(sid, cap):
        return {"id": sid, "kind": "capability", "binding": {"capability": cap}}
    return {"steps": [step("build", "build"), step("preview", "preview"),
                      step("review", "review")]}


def test_apply_picks_follows_moves_and_refuses_across_sides():
    entries = {"build": {"agent": "fe", "how": "model"},
               "preview": {"agent": "fe", "how": "follows"},
               "review": {"agent": "be", "how": "default"}}
    ok = {"fe": ("", ""), "be": ("", ""), "qa": ("", "")}
    eligible = {sid: dict(ok) for sid in entries}
    ranked = {"build": ["fe", "be", "qa"], "preview": ["fe", "be"], "review": ["be", "qa", "fe"]}
    kw = dict(swappable_ids=set(entries), eligible=eligible, ranked=ranked, names={},
              labels={"build": "Build", "preview": "Preview", "review": "Review"})
    final, start, refused = start_card_staffing.apply_picks(_spec(), entries, {"build": "be"}, **kw)
    assert refused == []
    assert (final["build"]["how"], final["preview"]["agent"]) == ("picked", "be")
    assert (final["review"]["agent"], final["review"]["how"]) == ("qa", "moved")
    assert start == {"build": "be", "preview": "be", "review": "qa"}
    # Nobody else can review: the swap is refused and nothing moves.
    eligible["review"] = {"fe": ("skill", "x"), "be": ("", ""), "qa": ("paused", "Paused")}
    final, start, refused = start_card_staffing.apply_picks(_spec(), entries, {"build": "be"}, **kw)
    assert refused and "whoever builds never checks" in refused[0]["reason"]
    assert final["build"]["agent"] == "fe" and final["preview"]["agent"] == "fe" and start == {}
    # Preview swapped alone breaks the link and says so.
    eligible["review"] = dict(ok)
    final, _, _ = start_card_staffing.apply_picks(_spec(), entries, {"preview": "be"}, **kw)
    assert final["build"]["agent"] == "fe" and "no longer follows" in final["preview"]["why"]
