"""OPEN A PR FROM REPO › COMPARE (W3d-1, wireframe parity 2026-12-08): POST /v1/projects/{id}/repo/pulls.

  * a person with `repository:push` opens one from head into base: on a local repository it is
    the change set the Pull requests list then shows, and a second press returns the same one;
  * a viewer (no `repository:push`) is refused, and nothing is opened;
  * the base and head are ref names (option- and range-shaped refs refused) and never the same;
  * a GitHub binding goes through the binding's own adapter (create_pull_request with base).
"""
from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text

from apps.api.tests.identity_fixtures import IdentityWorld
from apps.api.tests.test_repo_browse_api import _as, client, project, repo_root  # noqa: F401 — fixtures


@pytest.fixture(scope="module")
def world(engine) -> IdentityWorld:
    w = IdentityWorld.create(engine)
    w.viewer = w.person("op-viewer")
    w.bind(w.viewer, "viewer")
    w.pusher = w.person("op-pusher")
    w.bind(w.pusher, "operator")
    return w


def _changes(engine, p):
    with engine.begin() as db:
        return [dict(r) for r in db.execute(text(
            "SELECT number, branch, base_branch, state FROM local_change_sets WHERE project_id = :p"),
            {"p": p["pid"]}).mappings()]


def test_a_pusher_opens_the_change_and_a_second_press_returns_it(client, world, project, engine):  # noqa: F811
    p = project
    with _as(world, "pusher"):
        made = client.post(f"{p['base']}/pulls", json={"base": "main", "head": "feature/x"})
        again = client.post(f"{p['base']}/pulls", json={"base": "main", "head": "feature/x", "title": "Add d"})
        pulls = client.get(f"{p['base']}/pulls")
    assert made.status_code == 200, made.text
    body = made.json()
    assert body["source"] == "local" and body["base"] == "main" and body["head"] == "feature/x"
    assert body["href"] == f"/changes/{p['pid']}/{body['number']}"
    assert again.json()["number"] == body["number"]
    rows = _changes(engine, p)
    assert [(r["branch"], r["base_branch"], r["state"]) for r in rows] == [("feature/x", "main", "open")]
    assert any(i["number"] == body["number"] and i["branch"] == "feature/x" for i in pulls.json()["items"])
    with engine.begin() as db:
        ev = db.execute(text("SELECT count(*) FROM events WHERE project_id = :p AND event_type = "
                             "'repository.pull_opened'"), {"p": p["pid"]}).scalar()
    assert ev == 2


def test_a_viewer_cannot_open_one(client, world, project, engine):  # noqa: F811
    with _as(world, "viewer"):
        r = client.post(f"{project['base']}/pulls", json={"base": "main", "head": "feature/x"})
    assert r.status_code == 403
    assert _changes(engine, project) == []


def test_refs_are_names_and_never_the_same(client, world, project):  # noqa: F811
    with _as(world, "pusher"):
        same = client.post(f"{project['base']}/pulls", json={"base": "main", "head": "main"})
        option = client.post(f"{project['base']}/pulls", json={"base": "main", "head": "--upload-pack=x"})
        ranged = client.post(f"{project['base']}/pulls", json={"base": "main..x", "head": "feature/x"})
        missing = client.post(f"{project['base']}/pulls", json={"base": "main", "head": "no-such-branch"})
    assert same.status_code == 422 and same.json()["error"] == "same_ref"
    assert option.status_code == 422 and option.json()["error"] == "bad_ref"
    assert ranged.status_code == 422 and ranged.json()["error"] == "bad_ref"
    assert missing.status_code == 422 and missing.json()["error"] == "pull_refused"


def test_a_github_binding_opens_through_its_adapter(client, world, project, engine, monkeypatch):  # noqa: F811
    from boss_engine.services import change_review
    from boss_engine.services.github_adapter import PullRequestResult

    p = project
    bid = f"rb-{uuid.uuid4().hex[:8]}"
    with engine.begin() as db:
        # Beside the local primary, on a connection of its own (the fake adapter never uses it).
        conn = f"ghc_{uuid.uuid4().hex[:10]}"
        db.execute(text(
            "INSERT INTO github_connections (id, project_id, connection_label, auth_method, "
            "credential_ref, status, created_by) VALUES (:c, :p, 'seed', 'personal_access_token', "
            "'secret:none', 'active', 't')"), {"c": conn, "p": p["pid"]})
        db.execute(text(
            "INSERT INTO github_repository_bindings (id, project_id, connection_id, full_name, owner, name, "
            "role, default_branch, status, created_by) VALUES (:id, :p, :c, 'acme/web', 'acme', 'web', "
            "'source', 'main', 'active', 't')"), {"id": bid, "p": p["pid"], "c": conn})
    asked: list[tuple] = []

    class Fake:
        def create_pull_request(self, branch_name, title, body, draft=None, base=None):
            asked.append((branch_name, base, title))
            return PullRequestResult(url="https://github.com/acme/web/pull/7", number=7)

    monkeypatch.setattr(change_review, "github_adapter_for", lambda c, s, pid, binding: Fake())
    with _as(world, "pusher"):
        r = client.post(f"{p['base']}/pulls", json={"repo": "acme/web", "base": "main", "head": "feat/x"})
    assert r.status_code == 200, r.text
    assert r.json() == {"source": "github", "number": 7, "url": "https://github.com/acme/web/pull/7",
                        "href": "/changes/github/acme/web/7", "base": "main", "head": "feat/x"}
    assert asked == [("feat/x", "main", "feat/x into main")]
