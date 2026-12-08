"""The start card shows the agent picked for every step, and a swap changes who runs it
(BOSSAPP-1568, T5).

Through the real routes, on real Postgres:
* POST /v1/projects/{id}/work/staffing — the card: who, why, what may be swapped, the candidates
  and why the others cannot; a read that writes nothing;
* POST /v1/projects/{id}/work/staffing/judge (workflow:run:start) — the ONE judgment T4 makes,
  kept, so Start reuses it;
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
    """As the console asks: the read (writes nothing), then — for a caller who may start work,
    once the words are settled — the judgment route, whose card it shows."""
    sent = {"kind": "feature", "text": UI, **body}
    r = client.post(f"/v1/projects/{project}/work/staffing", json=sent)
    assert r.status_code == 200, r.text
    card = r.json()
    if card.get("can_start") and sent.get("judge", True) and (sent.get("text") or "").strip():
        r = client.post(f"/v1/projects/{project}/work/staffing/judge", json=sent)
        assert r.status_code == 200, r.text
        card = r.json()
    return card


def _kept(engine, project) -> tuple:
    """What the start card may write: the model calls, the kept proposals and their used_at."""
    with engine.connect() as db:
        pid = db.execute(text("SELECT id FROM projects WHERE slug = :s OR id = :s"),
                         {"s": project}).scalar()
        calls = db.execute(text("SELECT count(*) FROM llm_calls WHERE project_id = :p"),
                           {"p": pid}).scalar()
        kept = db.execute(text(
            f"SELECT id, used_at, created_at FROM {step_staffing.TABLE} WHERE project_id = :p "
            "ORDER BY id"), {"p": pid}).all()
    return calls, [tuple(r) for r in kept]


def test_the_read_route_writes_nothing_even_for_a_start_holder(world, client, engine, project):
    """R5 for the read sent as a POST (readonly_post): for an owner, before and after a judgment
    is kept, the read asks no model and writes no model call, no proposal, no used_at."""
    path = f"/v1/projects/{project}/work/staffing"
    with world.acting_as(world.ctx(world.owner)):
        before = _kept(engine, project)
        r = client.post(path, json={"kind": "feature", "text": UI})
        assert r.status_code == 200, r.text
        assert r.json()["can_start"] is True and r.json()["may_judge"] is False
        assert step_staffing.ask_model.calls == [] and _kept(engine, project) == before
        judged = client.post(path + "/judge", json={"kind": "feature", "text": UI})
        assert judged.status_code == 200 and judged.json()["model"]["status"] == "decided"
        after_judgment = _kept(engine, project)
        assert len(after_judgment[1]) == len(before[1]) + 1, "the judge route keeps the proposal"
        for _ in range(2):
            again = client.post(path, json={"kind": "feature", "text": UI})
            assert again.status_code == 200 and again.json()["model"]["status"] == "decided"
        assert _kept(engine, project) == after_judgment, "the read touched nothing (used_at too)"
        assert len(step_staffing.ask_model.calls) == 1


def test_the_judge_route_needs_workflow_run_start(world, client, engine, project):
    viewer = world.person("card-judge-viewer")
    world.bind(viewer, "viewer")
    with world.acting_as(world.ctx(viewer)):
        before = _kept(engine, project)
        refused = client.post(f"/v1/projects/{project}/work/staffing/judge",
                              json={"kind": "feature", "text": UI})
        assert refused.status_code == 403, refused.text
        assert step_staffing.ask_model.calls == [] and _kept(engine, project) == before
    with world.acting_as(world.ctx(world.owner)):
        ok = client.post(f"/v1/projects/{project}/work/staffing/judge",
                         json={"kind": "feature", "text": UI})
        assert ok.status_code == 200, ok.text
        assert len(_kept(engine, project)[1]) == len(before[1]) + 1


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
        assert card["ask"], "G9: the card names whom to ask"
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


def test_no_other_door_writes_step_agents_unchecked(world, client, engine, project,
                                                    monkeypatch):
    """input.step_agents is server-only: the generic start door drops a caller's own, and a
    conversation's card goes through the same check (a pick the run cannot make is dropped)."""
    with world.acting_as(world.ctx(world.owner)):
        card = _card(client, project)
        other_work = next(c["role_key"] for c in _row(card, "build")["candidates"]
                          if c["blocked_by"] == "skill")
        raw = _start_door(client, project, {"directive": UI, "title": "Sales dashboard",
                                            "step_agents": {"build": other_work}})
    assert raw.status_code == 200, raw.text
    stored = _run_input(engine, raw.json()["run"]["id"])
    assert step_agents.RUN_STEP_AGENTS not in stored, "a caller's step_agents never reach the run"
    with world.acting_as(world.ctx(world.owner)):
        started = _converse_start(client, project,
                                  {"build": "backend_engineer", "preview": other_work}, monkeypatch)
    stored = _run_input(engine, started["run"]["id"])
    assert stored[step_agents.RUN_STEP_AGENTS]["build"] == "backend_engineer"
    assert other_work not in stored[step_agents.RUN_STEP_AGENTS].values()


def test_a_replayed_failure_checks_its_swaps_again(world, client, engine, project):
    """failure_replay copies a failed run's input; its start-card swaps are checked again, so a
    swap whose agent was paused since is dropped and the step goes back to BOSS's proposal."""
    from boss_engine.services.failure_replay import replay

    with world.acting_as(world.ctx(world.owner)):
        r = _start(client, project, {"kind": "feature", "text": UI,
                                     "step_agents": {"build": "backend_engineer"}})
    assert r.status_code == 200, r.text
    run_id = r.json()["run_id"]
    with engine.begin() as db:
        pid = db.execute(text("SELECT id FROM projects WHERE slug = :s"),
                         {"s": project}).scalar()
        db.execute(text("UPDATE workflow_runs SET status = 'failed' WHERE id = :r"), {"r": run_id})
        kept = replay(db, project_id=pid, run_id=run_id, actor="ceo", click_id="c1")
    copy = _run_input(engine, kept["run_id"])
    assert copy[step_agents.RUN_STEP_AGENTS]["build"] == "backend_engineer", "still valid: kept"
    with engine.begin() as db:
        db.execute(text("UPDATE roles SET lifecycle = 'paused' WHERE project_id = :p "
                        "AND role_key = 'backend_engineer'"), {"p": pid})
        dropped = replay(db, project_id=pid, run_id=run_id, actor="ceo", click_id="c2")
    copy = _run_input(engine, dropped["run_id"])
    assert "backend_engineer" not in (copy.get(step_agents.RUN_STEP_AGENTS) or {}).values(), \
        "a swap whose agent was paused since is never copied"


def _start_door(client, project, run_input):
    body = {"project_id": project, "workflow_key": "minor_feature", "input": run_input}
    r = client.post("/v1/delivery-workflows/start", json=body)
    for _ in range(4):
        if r.status_code != 409:
            return r
        if not _consent(client, r):
            body = {**body, "start_anyway": sorted(set(body.get("start_anyway") or [])
                                                   | set(_missing(r)))}
        r = client.post("/v1/delivery-workflows/start", json=body)
    return r


def _converse_start(client, project, picks, monkeypatch):
    """POST /v1/conversations/{id}/start, the real route and its real starter (the start door
    with the card's agents checked); only the conversation's own rows are stood in for: the
    proposal hands the starter what agent_converse.start_from_proposal hands it."""
    def from_proposal(connection, *, project_id, actor, starter, start_anyway=None, **_):
        return starter({"project_id": project_id, "actor": actor, "workflow_key": "minor_feature",
                        "input": {"directive": UI, "title": "Sales dashboard"},
                        "start_anyway": list(start_anyway or []),
                        "dedupe_key": f"converse:{uuid.uuid4().hex[:8]}", "step_agents": picks})

    monkeypatch.setattr(main._converse, "start_from_proposal", from_proposal)
    body = {"project_id": project, "proposal_id": "prp_x"}
    r = client.post("/v1/conversations/cnv_x/start", json=body)
    for _ in range(4):
        if r.status_code != 409:
            break
        if not _consent(client, r):
            body = {**body, "start_anyway": sorted(set(body.get("start_anyway") or [])
                                                   | set(_missing(r)))}
        r = client.post("/v1/conversations/cnv_x/start", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def test_a_refused_swap_files_no_tracker_issue(world, client, project, monkeypatch):
    from boss_engine.services.project_experience import new_work

    filed = []
    monkeypatch.setattr(new_work, "create_issue", lambda *a, **k: filed.append(k) or {})
    with world.acting_as(world.ctx(world.owner)):
        r = client.post(f"/v1/projects/{project}/work",
                        json={"kind": "feature", "text": UI, "issue": {"mode": "create"},
                              "step_agents": {"build": "nobody_here"}})
    assert r.status_code == 422, r.text
    assert filed == [], "the swap is checked before anything is written"


def test_typing_never_asks_the_model_and_a_burst_is_throttled(world, client, project):
    with world.acting_as(world.ctx(world.owner)):
        typing = _card(client, project, judge=False)
        assert typing["model"]["status"] != "decided" and step_staffing.ask_model.calls == []
        first = _card(client, project, text=UI + " Weekly.")
        assert first["model"]["status"] == "decided" and len(step_staffing.ask_model.calls) == 1
        burst = _card(client, project, text=UI + " Weekly, by team.")
        assert len(step_staffing.ask_model.calls) == 1, "one judgment per person per window"
        assert burst["pending"] is True, "the console reads it again shortly"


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


def test_a_build_left_on_auto_counts_its_default_builder_and_a_run_time_check_is_pinned():
    spec = {"steps": [{"id": "build", "kind": "capability", "binding": {"capability": "build"}},
                      {"id": "review", "kind": "capability",
                       "binding": {"capability": "review", "agent_work": True}}]}
    entries = {"build": {"agent": None, "how": "default", "default": "ec"},
               "review": {"agent": None, "how": "at_run_time"}}
    ok = {"ec": ("", ""), "qa": ("", ""), "be": ("", "")}
    kw = dict(swappable_ids={"build", "review"}, eligible={"build": dict(ok), "review": dict(ok)},
              ranked={"build": ["ec", "be"], "review": ["ec", "qa"]}, names={},
              labels={"build": "Build", "review": "Review"})
    # Nobody swapped: the default builder still never reviews (it is the build side's agent).
    sides = {"build": "build", "review": "check"}
    assert start_card_staffing._crosses("ec", "review", sides, entries)  # noqa: SLF001
    # Swapping the build to be pins the run-time review to someone who is not be.
    final, start, refused = start_card_staffing.apply_picks(spec, entries, {"build": "be"}, **kw)
    assert refused == [] and final["review"]["agent"] in ("ec", "qa") and start["review"] != "be"


# ── The UI walk of 2026-12-07 (A-1, A-2) ─────────────────────────────────────────────────────


def test_no_step_shows_its_own_agent_as_unable_to_run_it(world, client, engine, project):
    """A-1: More tests was staffed with Vera while its picker listed Vera under "Can't run More
    tests · Passport lacks code_task:retry". Through the real route, with real Passports: on every
    swappable row the step's agent and its default are among those who CAN run it."""
    with engine.begin() as db:
        pid = db.execute(text("SELECT id FROM projects WHERE slug = :s"), {"s": project}).scalar()
        shipped_cast.install_roles(db, pid, ["qa", "release_manager", "adversarial_reviewer"])
    with world.acting_as(world.ctx(world.owner)):
        card = _card(client, project)
    rows = [s for s in card["steps"] if s["swappable"]]
    assert rows, card
    checked = 0
    for row in rows:
        cands = {c["role_key"]: c for c in row["candidates"]}
        for who in {(row["agent"] or {}).get("role_key"), row.get("default")} - {None, ""}:
            if who in cands:
                checked += 1
                assert cands[who]["eligible"], (row["id"], who, cands[who]["blocked_why"])
    assert checked, "the card named an agent on at least one swappable step"
    tests = next((s for s in card["steps"] if s["id"].endswith("more_tests")), None)
    if tests is not None and tests["swappable"]:
        vera = next(c for c in tests["candidates"] if c["role_key"] == "qa")
        assert vera["eligible"] and vera["blocked_by"] is None, vera


def test_an_admin_may_add_an_agent_from_the_card_without_a_fresh_step_up(world, client, project):
    """A-2: Create from template sat disabled ("Owners and admins can add agents") for an Admin.
    agent:publish is step_up: held, and the passkey is asked when the agent is made — so the
    card says the Admin may add agents. A viewer still may not."""
    admin = world.person("card-admin")
    world.bind(admin, "admin")
    with world.acting_as(world.ctx(admin, mfa=False)):
        assert _card(client, project)["can_add_agents"] is True
    # A personal access token scoped to agent:publish can never step up: not shown as able.
    pat = world.key_ctx(admin, ("project:read", "agent:publish", "workflow_run:start"))
    with world.acting_as(pat):
        assert _card(client, project)["can_add_agents"] is False
    viewer = world.person("card-viewer-2")
    world.bind(viewer, "viewer")
    with world.acting_as(world.ctx(viewer, mfa=False)):
        assert _card(client, project)["can_add_agents"] is False
