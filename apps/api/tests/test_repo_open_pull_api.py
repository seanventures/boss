"""OPEN A PR FROM REPO › COMPARE (W3d-1, wireframe parity 2026-12-08): POST /v1/projects/{id}/repo/pulls.

  * a person with `repository:push` opens one from head into base: on a local repository it is
    the change set the Pull requests list then shows; a second press returns the SAME one,
    unchanged (never a refresh of its title or body), and an open PR into another base is 409;
  * a binding row naming ANOTHER project's local repository is refused, as every read is;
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


def _change(engine, p, number):
    with engine.begin() as db:
        return dict(db.execute(text(
            "SELECT title, body, base_branch, head_sha FROM local_change_sets WHERE project_id = :p AND number = :n"),
            {"p": p["pid"], "n": number}).mappings().one())


def test_a_pusher_opens_the_change_and_a_second_press_returns_it_unchanged(client, world, project, engine):  # noqa: F811
    p = project
    with _as(world, "pusher"):
        made = client.post(f"{p['base']}/pulls", json={"base": "main", "head": "feature/x"})
    assert made.status_code == 200, made.text
    body = made.json()
    assert body["source"] == "local" and body["base"] == "main" and body["head"] == "feature/x"
    assert body["existing"] is False
    assert body["href"] == f"/changes/{p['pid']}/{body['number']}"
    before = _change(engine, p, body["number"])
    with _as(world, "pusher"):
        again = client.post(f"{p['base']}/pulls", json={"base": "main", "head": "feature/x",
                                                         "title": "Something else", "body": "Replace the summary"})
        pulls = client.get(f"{p['base']}/pulls")
    assert again.status_code == 200, again.text
    assert again.json()["number"] == body["number"] and again.json()["existing"] is True
    # NEVER A REFRESH (#503 review): the change set's own title and body stay as they were.
    assert _change(engine, p, body["number"]) == before
    rows = _changes(engine, p)
    assert [(r["branch"], r["base_branch"], r["state"]) for r in rows] == [("feature/x", "main", "open")]
    assert any(i["number"] == body["number"] and i["branch"] == "feature/x" for i in pulls.json()["items"])
    with engine.begin() as db:
        ev = db.execute(text("SELECT count(*) FROM events WHERE project_id = :p AND event_type = "
                             "'repository.pull_opened'"), {"p": p["pid"]}).scalar()
    assert ev == 1


def test_an_open_pr_into_another_base_is_refused_and_kept(client, world, project, engine):  # noqa: F811
    """A build's change `feature/x → main` is open; comparing `develop ← feature/x` and pressing
    Open a PR must not touch it: 409, naming the PR that is open, and nothing changes."""
    from boss_engine.services import local_repo

    p = project
    local_repo.ensure_branch(p["bare"], "develop")
    with _as(world, "pusher"):
        first = client.post(f"{p['base']}/pulls", json={"base": "main", "head": "feature/x", "body": "The build's summary"})
    before = _change(engine, p, first.json()["number"])
    with _as(world, "pusher"):
        other = client.post(f"{p['base']}/pulls", json={"base": "develop", "head": "feature/x"})
    assert other.status_code == 409, other.text
    assert other.json()["error"] == "pull_open_elsewhere" and other.json()["number"] == first.json()["number"]
    assert "main" in other.json()["message"]
    assert _change(engine, p, first.json()["number"]) == before
    assert len(_changes(engine, p)) == 1


def test_another_projects_local_repository_is_refused(client, world, project, engine):  # noqa: F811
    """A legacy binding row naming `local_<another project>` is never this project's repository:
    the write is refused as every read is (repo_browse.require_own_local), and nothing is opened."""
    p = project
    other = f"local_rb-{uuid.uuid4().hex[:8]}"
    with engine.begin() as db:
        db.execute(text(
            "INSERT INTO github_repository_bindings (id, project_id, full_name, owner, name, host, role, "
            "default_branch, status, created_by) VALUES (:id, :p, :f, :o, 'desk', 'local', 'source', 'main', "
            "'active', 't')"), {"id": f"rb-{uuid.uuid4().hex[:8]}", "p": p["pid"], "f": f"{other}/desk", "o": other})
    with _as(world, "pusher"):
        r = client.post(f"{p['base']}/pulls", json={"repo": f"{other}/desk", "base": "main", "head": "feature/x"})
    assert r.status_code == 404 and r.json()["error"] == "repository_not_bound", r.text
    with engine.begin() as db:
        n = db.execute(text("SELECT count(*) FROM local_change_sets WHERE repository = :r"),
                       {"r": f"{other}/desk"}).scalar()
    assert n == 0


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
        def open_pull_request_for(self, branch_name):
            return None

        def create_pull_request(self, branch_name, title, body, draft=None, base=None):
            asked.append((branch_name, base, title))
            return PullRequestResult(url="https://github.com/acme/web/pull/7", number=7)

    monkeypatch.setattr(change_review, "github_adapter_for", lambda c, s, pid, binding: Fake())
    with _as(world, "pusher"):
        r = client.post(f"{p['base']}/pulls", json={"repo": "acme/web", "base": "main", "head": "feat/x"})
    assert r.status_code == 200, r.text
    assert r.json() == {"source": "github", "number": 7, "url": "https://github.com/acme/web/pull/7",
                        "href": "/changes/github/acme/web/7", "base": "main", "head": "feat/x", "existing": False}
    assert asked == [("feat/x", "main", "feat/x into main")]


def test_an_open_github_pr_for_the_head_is_returned_never_refreshed(client, world, project, engine, monkeypatch):  # noqa: F811
    from boss_engine.services import change_review

    p = project
    conn, bid = f"ghc_{uuid.uuid4().hex[:10]}", f"rb-{uuid.uuid4().hex[:8]}"
    with engine.begin() as db:
        db.execute(text(
            "INSERT INTO github_connections (id, project_id, connection_label, auth_method, "
            "credential_ref, status, created_by) VALUES (:c, :p, 'seed', 'personal_access_token', "
            "'secret:none', 'active', 't')"), {"c": conn, "p": p["pid"]})
        db.execute(text(
            "INSERT INTO github_repository_bindings (id, project_id, connection_id, full_name, owner, name, "
            "role, default_branch, status, created_by) VALUES (:id, :p, :c, 'acme/web', 'acme', 'web', "
            "'source', 'main', 'active', 't')"), {"id": bid, "p": p["pid"], "c": conn})
    created: list = []

    class Fake:
        def open_pull_request_for(self, branch_name):
            return {"number": 12, "url": "https://github.com/acme/web/pull/12", "title": "Build", "base": "main"}

        def create_pull_request(self, *a, **k):
            created.append(a)
            raise AssertionError("an open PR is never refreshed from Compare")

    monkeypatch.setattr(change_review, "github_adapter_for", lambda c, s, pid, binding: Fake())
    with _as(world, "pusher"):
        same = client.post(f"{p['base']}/pulls", json={"repo": "acme/web", "base": "main", "head": "boss/code/crun_x"})
        other = client.post(f"{p['base']}/pulls", json={"repo": "acme/web", "base": "develop", "head": "boss/code/crun_x"})
    assert same.status_code == 200 and same.json()["number"] == 12 and same.json()["existing"] is True
    assert other.status_code == 409 and other.json()["error"] == "pull_open_elsewhere"
    assert created == []
