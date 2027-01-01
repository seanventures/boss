"""A FRESH INSTALL GETS PAST ITS FIRST BUILD: first build -> its merge card -> the second build starts.

Cloud soak 2026-12-30 (PR #660's thread), run 3: on a fresh install with a local repository the
first build completed and opened change #1; every later build that named no app was refused by
the AR-54 guard (build_checkout: the checkout of main holds no app, but BOSS built one here) —
155 of 156. The guard is right (a build on the README-only main would write a second app from
scratch). What was wrong was the way on:
  - the refusal did not say which card to approve, in words or in a field a script could read;
  - approving that card answered 409 until someone found BOSS_ENABLE_SANDBOX_MERGE and
    restarted BOSS, although a local change has nowhere else to be merged.

This walks the real path on the real database and real git, GitHub off: a local repository,
the first build's commits and change set through the factory's own calls, the second build's
checkout refused WITH its merge card (decision id and console link), the owner approving that
card through the card's own route on a default install (no sandbox-merge flag), the governed
merge job, and the second build's checkout now holding the app, so the guard lets it start.

It also holds the repair-continuation field the soak driver reads (GET /v1/code-tasks/{id}
`continued_in`).
"""
from __future__ import annotations

import inspect
import json
import subprocess
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from apps.api.app import main
from apps.api.tests.identity_fixtures import IdentityWorld
from boss_engine.config import get_settings
from boss_engine.services import build_checkout, local_repo


@pytest.fixture(scope="module")
def world(engine) -> IdentityWorld:
    w = IdentityWorld.create(engine)
    w.owner = w.person("fi-owner")
    w.bind(w.owner, "owner")
    return w


@pytest.fixture
def client():
    return TestClient(main.app, raise_server_exceptions=False)


@pytest.fixture
def repo_root(tmp_path, monkeypatch):
    root = tmp_path / "repos"
    root.mkdir()
    monkeypatch.setattr(local_repo, "root", lambda settings=None: root)
    return root


def _owner(world):
    return world.acting_as(world.ctx(world.owner, mfa=True))


def _clone(bare: Path, branch: str, dest: Path) -> Path:
    subprocess.run(["git", "clone", "-q", "-b", branch, local_repo.file_url(bare), str(dest)],
                   check=True, capture_output=True)
    return dest


def test_first_build_then_its_merge_card_then_the_second_build_starts(
        client, world, engine, repo_root, tmp_path, monkeypatch):
    from boss_engine.services.software_factory import FileChange, SoftwareFactoryService

    settings = get_settings()
    # A DEFAULT INSTALL: BOSS does not merge on external hosts; local merging is on by default.
    monkeypatch.setattr(main.decisions.settings, "enable_sandbox_merge", False)
    assert getattr(settings, "enable_local_merge") is True, "local merging is on by default"
    monkeypatch.setattr(main.decisions.settings, "enable_local_merge", True, raising=False)

    pid = world.project_a
    with _owner(world):
        made = client.post(f"/v1/projects/{pid}/local-repo", json={"name": "Lumen Market"})
    assert made.status_code == 200, made.text
    owner, repo = made.json()["owner"], made.json()["repo"]
    bare = repo_root / pid / f"{repo}.git"
    assert build_checkout.app_files(_clone(bare, "main", tmp_path / "main0")) == []

    # ── 1. THE FIRST BUILD: its commits and its change set, through the factory's own calls ──
    sf = SoftwareFactoryService(settings)
    with engine.begin() as db:
        sf.bind_project_github(db, pid)
    first = f"crun_fi{uuid.uuid4().hex[:10]}"
    branch = f"boss/code/{first}"
    files = [FileChange(path="package.json", content='{"name": "lumen-market"}\n'),
             FileChange(path="apps/web/index.js", content="console.log('storefront');\n")]
    sf.github.ensure_branch(branch, "main")
    for f in files:
        sf.github.upsert_file(branch, f.path, f.content, "governed: implement")
    with engine.begin() as db:
        db.execute(text(
            "INSERT INTO code_task_runs (id, project_id, title, status, phase, spec, state, "
            "finalize_ctx) VALUES (:id, :p, 'Lumen Market store', 'running', 'open_pr', "
            "CAST(:s AS JSONB), CAST(:st AS JSONB), CAST(:f AS JSONB))"),
            {"id": first, "p": pid, "s": json.dumps({"owner": owner, "repo": repo}),
             "st": json.dumps({"impl_files": [f.path for f in files]}),
             "f": json.dumps({"work_branch": branch})})
        reservation = sf.budget.reserve(db, pid, category="code_task", amount_usd_micros=1000,
                                        reason="fresh-install test", expires_in_minutes=30)
    with engine.begin() as db:
        proposal = sf.propose_pull_request(
            db, pid, None, reservation_id=reservation["reservation_id"],
            dedupe_key=f"code:task:{first}", title="Lumen Market store", branch_name=branch,
            summary="The store.", files=files, run_id=first, pr_base="main")
    assert proposal["status"] in ("created", "succeeded"), proposal
    url = proposal["pull_request_url"]
    with engine.begin() as db:
        db.execute(text("UPDATE code_task_runs SET pull_request_url = :u, pull_request_number = 1, "
                        "status = 'completed', phase = 'done' WHERE id = :r"),
                   {"u": url, "r": first})
        card_id = db.execute(text(
            "SELECT id FROM decisions WHERE status = 'pending' AND "
            "recommendation->>'pull_request_url' = :u AND "
            "recommendation->>'action' = 'review_pull_request'"), {"u": url}).scalar()
    assert card_id, "the first build's change has its merge card"

    # ── 2. THE SECOND BUILD (names no app) on the README-only main: refused, WITH the card ──
    second = f"crun_fi{uuid.uuid4().hex[:10]}"
    tree = _clone(bare, "main", tmp_path / "second")
    way: dict = {}
    with engine.begin() as db:
        why = build_checkout.problem(db, tree, owner=owner, repo=repo, run_id=second,
                                     root_run=second, base_branch="main",
                                     branch_exists=sf.github.branch_exists, into=way)
    assert why and f"boss/code/{first}" in why, "AR-54 still refuses: the gate is not weakened"
    card = way.get("merge_card") or {}
    assert card.get("decision_id") == card_id, way
    assert card["run_id"] == first and card["pull_request_url"] == url
    assert card["project_id"] == pid
    assert f"decision={card_id}" in card["href"] and f"project_id={pid}" in card["href"]
    assert card_id in why and card["href"] in why, "the words name and link the card"
    assert "change #1" in why.lower()

    # ── 3. THE OWNER APPROVES THAT CARD, through the card's own route, on a default install ──
    with _owner(world):
        approved = client.post(f"/v1/decisions/{card_id}/approve",
                               json={"actor": world.owner.id, "note": "merge the first app"})
    assert approved.status_code in (200, 202), approved.text
    with engine.connect() as db:
        job = db.execute(text(
            "SELECT payload FROM jobs WHERE project_id = :p AND kind = "
            "'github.pull_request.merge' ORDER BY created_at DESC LIMIT 1"), {"p": pid}).scalar()
    assert job, "approving the card queued the governed merge, with no env flag"
    payload = job if isinstance(job, dict) else json.loads(job)
    merger = SoftwareFactoryService(settings)
    with engine.begin() as db:
        merger.bind_project_github(db, pid)
        done = merger.merge_pull_request(
            db, pid, None, payload["decision_id"], payload["dedupe_key"],
            payload["pull_request_number"], payload["pull_request_url"], payload["title"],
            payload.get("branch_name"))
    assert done["status"] in ("created", "reused"), done
    assert set(local_repo.list_paths(bare, "main")) >= {"package.json", "apps/web/index.js"}

    # ── 4. THE SECOND BUILD STARTS: its checkout of main holds the app; the guard lets it by ──
    tree = _clone(bare, "main", tmp_path / "second-again")
    assert "apps/web/index.js" in (build_checkout.app_files(tree) or [])
    with engine.begin() as db:
        assert build_checkout.problem(db, tree, owner=owner, repo=repo, run_id=second,
                                      root_run=second, base_branch="main",
                                      branch_exists=sf.github.branch_exists) is None


def test_a_refused_build_keeps_its_merge_card_on_the_run():
    """The pipeline records the way on where every reader finds it: the run's
    finalize_ctx.waits_on_merge (GET /v1/code-tasks/{id}), and the wrong_tree event."""
    from boss_engine.services import governed_code_task_service as governed

    source = inspect.getsource(governed._run_governed_code_task)
    guard = source.index("_build_checkout.problem(")
    assert "into=_way_on" in source[guard:guard + 800]
    assert "'waits_on_merge'" in source[guard:guard + 2500]


def test_the_build_api_names_where_a_blocked_attempts_repair_went(client, world, engine):
    pid = world.project_a
    a, b = (f"crun_ct{uuid.uuid4().hex[:10]}" for _ in range(2))
    with engine.begin() as db:
        for rid, status, fctx in (
                (a, "blocked", {"review_repair_next_run": b, "failure_class": "recoverable"}),
                (b, "completed", {"attempt": 2, "root_run_id": a})):
            db.execute(text(
                "INSERT INTO code_task_runs (id, project_id, title, status, phase, error, "
                "finalize_ctx) VALUES (:i, :p, 'store', :s, 'done', :e, CAST(:f AS JSONB))"),
                {"i": rid, "p": pid, "s": status, "f": json.dumps(fctx),
                 "e": f"Blocked: this attempt failed its checks; the repair continued in {b}."
                 if rid == a else None})
    with _owner(world):
        got_a = client.get(f"/v1/code-tasks/{a}")
        got_b = client.get(f"/v1/code-tasks/{b}")
    assert got_a.status_code == 200, got_a.text
    cont = got_a.json()["continued_in"]
    assert cont["run_id"] == b and cont["last_run_id"] == b
    assert cont["last_status"] == "completed" and cont["attempt"] == 2
    assert got_b.status_code == 200 and got_b.json()["continued_in"] is None
