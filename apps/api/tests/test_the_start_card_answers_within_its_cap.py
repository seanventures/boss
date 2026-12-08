"""The start card's reads and Start answer within a few seconds while the model is slow
(re-walk 2, rows N-4 / M-6 / M-5, 2026-12-08).

Measured on the real routes, on real Postgres, with a decision model that takes far longer
than any cap (it blocks until the test ends):
* POST /v1/projects/{id}/work/staffing answers within READ_WAIT_SECONDS plus a small margin,
  `pending: true` — never the model's time (the walk measured 14.3 s and 7.3 s);
* a second read of the same prompt while that judgment still runs answers as fast;
* POST /v1/projects/{id}/work for a person with no covering grant answers 409
  consent_required BEFORE the start waits on the judgment (the walk measured 12.65 s).
"""
from __future__ import annotations

import threading
import time
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from apps.api.app import main
from apps.api.app.routers import project_experience as px
from apps.api.tests.identity_fixtures import IdentityWorld
from boss_engine.services import shipped_cast, start_card_staffing, step_staffing

UI = ("Sales dashboard: a React screen with responsive charts, accessible forms and a dark mode "
      "for phones")
#: Generous for a loaded CI machine, far below the model's time and the door's JUDGE_SECONDS.
MARGIN_S = 2.0


@pytest.fixture
def world(engine) -> IdentityWorld:
    w = IdentityWorld.create(engine)
    w.owner = w.person("fast-owner")
    w.bind(w.owner, "owner")
    return w


@pytest.fixture
def client():
    return TestClient(main.app, raise_server_exceptions=False)


@pytest.fixture
def slow_model(monkeypatch):
    """A decision model that answers only when the test is over."""
    release = threading.Event()
    calls: list = []

    def judge(connection, settings, project_id, brief, close, **_):
        calls.append(time.monotonic())
        release.wait(60)
        return {"status": "decided", "assignments": {"build": "frontend_engineer"},
                "reasons": {"build": "the screen is UI work"}}

    judge.calls = calls
    monkeypatch.setattr(step_staffing, "_model_ready", lambda *a, **k: True)
    monkeypatch.setattr(step_staffing, "ask_model", judge)
    monkeypatch.setattr(px, "_JUDGED_AT", {})
    yield judge
    release.set()
    deadline = time.monotonic() + 10
    while step_staffing.judgments_in_flight() and time.monotonic() < deadline:
        time.sleep(0.05)


@pytest.fixture
def project(world, client, engine, monkeypatch, slow_model) -> str:
    from boss_engine.identity import grants

    monkeypatch.setattr(grants, "repo_guard_active", lambda *a, **k: False)
    slug = f"fast-{uuid.uuid4().hex[:8]}"
    with world.acting_as(world.ctx(world.owner)):
        made = client.post("/v1/projects", json={"name": "Sales", "slug": slug})
    assert made.status_code == 201, made.text
    with engine.begin() as db:
        pid = db.execute(text("SELECT id FROM projects WHERE slug = :s"), {"s": slug}).scalar()
        shipped_cast.install_roles(db, pid, ["engineering_captain", "frontend_engineer",
                                             "backend_engineer"])
    return slug


def _timed(fn):
    started = time.monotonic()
    out = fn()
    return out, time.monotonic() - started


def test_a_card_read_answers_within_its_cap_while_the_model_is_slow(world, client, project,
                                                                    slow_model):
    cap = start_card_staffing.READ_WAIT_SECONDS + MARGIN_S
    # The judgment is asked on its own route (workflow:run:start); the plain read never asks.
    path = f"/v1/projects/{project}/work/staffing/judge"
    with world.acting_as(world.ctx(world.owner)):
        first, took = _timed(lambda: client.post(path, json={"kind": "feature", "text": UI}))
        assert first.status_code == 200, first.text
        assert took < cap, f"the card read took {took:.1f}s (cap {cap:.1f}s)"
        assert first.json()["pending"] is True and first.json()["steps"]
        assert len(slow_model.calls) == 1
        # The console reads again while the judgment still runs: joined, never waited on.
        px._JUDGED_AT.clear()  # noqa: SLF001 — past the per-person window
        again, took = _timed(lambda: client.post(path, json={"kind": "feature", "text": UI}))
        assert again.status_code == 200, again.text
        assert took < cap, f"the second read took {took:.1f}s (cap {cap:.1f}s)"
        assert again.json()["pending"] is True
        assert len(slow_model.calls) == 1, "the second read joined the one judgment"


def test_start_asks_for_consent_before_it_waits_on_the_judgment(world, client, project,
                                                                slow_model):
    """Every refusal comes in start_run's own order (readiness first here), each at once, and
    consent is answered without the judgment's wait."""
    path = f"/v1/projects/{project}/work"
    body: dict = {"kind": "feature", "text": UI}
    detail: dict = {}
    with world.acting_as(world.ctx(world.owner)):
        for _ in range(3):
            refused, took = _timed(lambda: client.post(path, json=body))
            assert refused.status_code == 409, refused.text
            assert took < MARGIN_S + 1.0, f"Start took {took:.1f}s to refuse"
            raw = refused.json()
            detail = raw.get("detail") if isinstance(raw.get("detail"), dict) else raw
            ready = detail.get("readiness") if isinstance(detail.get("readiness"), dict) else {}
            missing = [m["key"] for m in ready.get("missing") or []]
            if not missing:
                break
            body = {**body, "start_anyway": missing}
    assert detail.get("error") == "consent_required", detail
    assert detail.get("agents"), "the sheet names the agents the run would use"


def _hold_org_audit_lock(engine, org: str):
    """Another transaction holding the org's audit-chain lock (as a request that wrote an
    audit event and then waited does) until the returned release is called."""
    from boss_engine.identity import audit

    held, done = threading.Event(), threading.Event()

    def hold():
        with engine.begin() as db:
            db.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": audit._lock_key(org)})
            held.set()
            done.wait(30)

    thread = threading.Thread(target=hold, daemon=True)
    thread.start()
    assert held.wait(10)

    def release():
        done.set()
        thread.join(10)

    return release


def test_a_card_read_never_waits_on_the_orgs_audit_lock(world, client, engine, project,
                                                       slow_model):
    """The walk's 14.3 s: the card's display-only `can_add_agents` question audited its deny
    (agent:publish needs a fresh step-up) and so queued on the org's audit lock behind a Helm
    turn. A question is never audited."""
    release = _hold_org_audit_lock(engine, world.org)
    try:
        cap = start_card_staffing.READ_WAIT_SECONDS + MARGIN_S
        with world.acting_as(world.ctx(world.owner)):
            r, took = _timed(lambda: client.post(f"/v1/projects/{project}/work/staffing",
                                                 json={"kind": "feature", "text": UI}))
        assert r.status_code == 200, r.text
        assert took < cap, f"the card read waited {took:.1f}s on the org's audit lock"
        assert r.json()["can_add_agents"] is True, "an Admin may add one (step-up later)"
    finally:
        release()


def test_a_helm_turn_holds_no_lock_while_the_model_thinks(world, client, engine, project,
                                                         monkeypatch):
    """/work/understand commits what it wrote before every governed model call
    (chat_turns.checkpoint, which model_routing's governed adapter calls): an audit event
    written before the model is asked no longer holds the org's audit lock for the turn."""
    from boss_engine.identity import audit
    from boss_engine.services import agent_service, chat_turns
    from boss_engine.services.project_experience import understanding

    seen: dict = {}

    def turn(connection, settings, project_id, **_):
        connection.execute(text("SELECT pg_advisory_xact_lock(:k)"),
                           {"k": audit._lock_key(world.org)})
        chat_turns.checkpoint()                  # the governed adapter, before the model
        with engine.connect() as other:
            seen["free"] = other.execute(text("SELECT pg_try_advisory_xact_lock(:k)"),
                                         {"k": audit._lock_key(world.org)}).scalar()
            other.rollback()

        class NoModel:
            status, action, arguments, refused, error, by = (agent_service.NO_MODEL, None, {},
                                                             "", "", {})
        return NoModel()

    monkeypatch.setattr(understanding, "turn", turn)
    with world.acting_as(world.ctx(world.owner)):
        r = client.post(f"/v1/projects/{project}/work/understand",
                        json={"kind": "feature", "text": UI})
    assert r.status_code == 200, r.text
    assert seen.get("free") is True, "the org's audit lock was held while the model thought"


# ── a question is never a gate (review of #495) ──────────────────────────────────────────────

#: The ONLY places that may ask `authz.check(..., question=True)`: helpers whose answer only
#: shows or greys a control or fills a picker. A new caller is a review, never a quiet addition:
#: a gate that asks a question decides without auditing its deny.
QUESTION_CALLERS = {("apps/api/app/routers/project_experience.py", "_may_show"),
                    ("apps/api/app/main.py", "_library_projects")}


def _question_callers() -> set[tuple[str, str]]:
    import ast
    from pathlib import Path

    root = Path(__file__).resolve().parents[3]
    found: set[tuple[str, str]] = set()
    for base in ("apps/api/app", "engine/boss_engine"):
        for path in sorted((root / base).rglob("*.py")):
            source = path.read_text(encoding="utf-8")
            if "question" not in source:
                continue
            tree = ast.parse(source)

            def visit(node: ast.AST, owner: str) -> None:
                for child in ast.iter_child_nodes(node):
                    name = owner
                    if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        name = child.name
                    if isinstance(child, ast.Call):
                        fn = child.func
                        callee = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", "")
                        asks = [k for k in child.keywords if k.arg == "question"
                                and not (isinstance(k.value, ast.Constant) and k.value.value is False)]
                        if callee in ("check", "_check") and asks:
                            found.add((path.relative_to(root).as_posix(), owner))
                    visit(child, name)

            visit(tree, "<module>")
    return found


def test_only_display_helpers_ask_a_question():
    """`question=True` skips the audit: no route, gate or write may pass it (a source scan)."""
    assert _question_callers() <= QUESTION_CALLERS, (
        f"authz.check(question=True) from a new caller: {_question_callers() - QUESTION_CALLERS}")


def test_a_question_is_not_audited_but_the_same_deny_is(monkeypatch):
    from types import SimpleNamespace

    from boss_engine.identity import authz
    from boss_engine.identity.scope import ResolvedScope

    audited: list[str] = []
    monkeypatch.setattr(authz, "_audit", lambda ctx, decision, event: audited.append(event))
    ctx = SimpleNamespace(principal=SimpleNamespace(org_id="org_q", id="usr_q"))
    scope = ResolvedScope.in_project("org_q", "prj_q")
    asked = authz.check(ctx, "no:such:permission", scope, question=True)
    assert not asked.allowed and audited == []
    gated = authz.check(ctx, "no:such:permission", scope)
    assert not gated.allowed and audited == ["authz.denied"], "a gate's deny is still audited"
    assert authz._QUESTION.get() is False, "a question never leaks into the next check"
