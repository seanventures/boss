"""THE REPO API (BOSSAPP-1576): a project's repository at any ref over HTTP — refs, tree, file,
file history, blame, compare and search — on a real local repository and a GitHub binding read
through its bare mirror (the "remote" is a file:// repository; no network).

Authz: `repository:read` on the project, and the repository must be bound to THAT project.
Safety: traversal and option-shaped refs are refused; binaries and large files are described;
content leaves masked. Off with BOSS_REPO_BROWSE_ENABLED=false.
"""
from __future__ import annotations

import subprocess
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from apps.api.app import main
from apps.api.tests.identity_fixtures import IdentityWorld
from boss_engine.config import get_settings
from boss_engine.services import local_projects, local_repo, repo_browse

FAKE_TOKEN = "ghp_" + "Ab1" * 12


@pytest.fixture(scope="module")
def world(engine) -> IdentityWorld:
    w = IdentityWorld.create(engine)
    w.viewer = w.person("rb-viewer")
    w.bind(w.viewer, "viewer")
    w.outsider = w.person("rb-outsider")
    w.bind(w.outsider, "operator", project=w.project_b)
    w.no_repo = w.person("rb-no-repo")
    w.bind(w.no_repo, w.custom_role("rb-project-only", ["project:read"]))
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


def _as(world, who):
    return world.acting_as(world.ctx(getattr(world, who)))


@pytest.fixture
def project(engine, world, repo_root):
    """A project in the world's workspace with a local repository: two commits on main, a
    branch, a binary, and a file holding a credential-shaped string."""
    pid = f"rb-{uuid.uuid4().hex[:8]}"
    with engine.begin() as db:
        ws = db.execute(text("SELECT workspace_id FROM projects WHERE id = :p"),
                        {"p": world.project_a}).scalar()
        db.execute(text("INSERT INTO projects (id, workspace_id, name, slug) VALUES "
                        "(:id, :ws, :n, :id)"), {"id": pid, "ws": ws, "n": f"Repo {pid[-4:]}"})
        bound = local_projects.create_for_project(db, get_settings(), pid, name="desk", actor="t")
    bare = local_repo.bare_path(bound["owner"], bound["repo"])
    one = local_repo.commit_files(bare, "main", {"src/app.py": "a\nb\nc\n",
                                                 "logo.png": b"\x89PNG\x00\x01"}, "first")
    two = local_repo.commit_files(bare, "main", {"src/app.py": "a\nB\nc\n",
                                                 "conf.txt": f"token={FAKE_TOKEN}\n"}, "second")
    local_repo.ensure_branch(bare, "feature/x")
    three = local_repo.commit_files(bare, "feature/x", {"src/app.py": "a\nB\nc\nd\n"}, "third")
    return {"pid": pid, "bound": bound, "bare": bare, "one": one, "two": two, "three": three,
            "base": f"/v1/projects/{pid}/repo"}


def test_refs_tree_file_history_blame_compare_and_search(client, world, project):
    p = project
    with _as(world, "viewer"):
        refs = client.get(f"{p['base']}/refs")
        tree = client.get(f"{p['base']}/tree", params={"path": "src"})
        old = client.get(f"{p['base']}/file", params={"path": "src/app.py", "ref": p["one"]})
        hist = client.get(f"{p['base']}/commits", params={"path": "src/app.py",
                                                          "ref": "feature/x"})
        blame = client.get(f"{p['base']}/blame", params={"path": "src/app.py",
                                                         "ref": "feature/x"})
        cmp_ = client.get(f"{p['base']}/compare", params={"base": "main", "head": "feature/x"})
        found = client.get(f"{p['base']}/search", params={"q": "^B$", "ref": "main"})
    assert refs.status_code == 200, refs.text
    body = refs.json()
    assert body["default_branch"] == "main" and body["branches"][0]["name"] == "main"
    assert {"main", "feature/x"} <= {b["name"] for b in body["branches"]}
    assert body["repositories"][0]["full_name"] == p["bound"]["full_name"]
    assert body["repository"]["host"] == "local" and body["stale"] is False
    assert [i["path"] for i in tree.json()["items"]] == ["src/app.py"]
    assert old.json()["text"] == "a\nb\nc\n" and old.json()["sha"] == p["one"]
    assert [c["sha"] for c in hist.json()["items"]] == [p["three"], p["two"], p["one"]]
    lines = blame.json()["lines"]
    assert [(ln["content"], ln["sha"]) for ln in lines] == [
        ("a", p["one"]), ("B", p["two"]), ("c", p["one"]), ("d", p["three"])]
    assert all(ln["author"] and ln["date"] for ln in lines)
    assert [c["sha"] for c in cmp_.json()["commits"]] == [p["three"]]
    assert [f["path"] for f in cmp_.json()["files"]] == ["src/app.py"]
    assert "+d" in cmp_.json()["diff"]
    assert found.json()["matches"] == [{"file": "src/app.py", "line": 2, "text": "B"}]


def test_traversal_and_option_shaped_refs_are_refused(client, world, project):
    p = project
    with _as(world, "viewer"):
        for path in ("../../etc/passwd", "/etc/passwd", ".git/config", "src/../../x"):
            for route in ("file", "blame", "tree", "commits"):
                r = client.get(f"{p['base']}/{route}", params={"path": path})
                assert r.status_code == 422 and r.json()["error"] == "bad_path", (route, path)
        for ref in ("--upload-pack=touch /tmp/x", "main..feature/x", "HEAD~1", "main:conf.txt"):
            r = client.get(f"{p['base']}/tree", params={"ref": ref})
            assert r.status_code == 422 and r.json()["error"] == "bad_ref", ref
        r = client.get(f"{p['base']}/compare", params={"base": "-x", "head": "main"})
        assert r.status_code == 422 and r.json()["error"] == "bad_ref"
        missing = client.get(f"{p['base']}/tree", params={"ref": "no-such-branch"})
        assert missing.status_code == 404 and missing.json()["error"] == "unknown_ref"


def test_binaries_and_large_files_are_described_and_content_is_masked(client, world, project,
                                                                      monkeypatch):
    p = project
    with _as(world, "viewer"):
        png = client.get(f"{p['base']}/file", params={"path": "logo.png"}).json()
        png_blame = client.get(f"{p['base']}/blame", params={"path": "logo.png"})
        conf = client.get(f"{p['base']}/file", params={"path": "conf.txt"}).json()
        diff = client.get(f"{p['base']}/compare", params={"base": p["one"], "head": "main"}).json()
        monkeypatch.setattr(repo_browse, "FILE_CAP_BYTES", 3)
        big = client.get(f"{p['base']}/file", params={"path": "src/app.py"}).json()
    assert png["binary"] is True and png["text"] is None
    assert png_blame.status_code == 422 and png_blame.json()["error"] == "binary"
    assert big["too_large"] is True and big["text"] is None and big["size"] == 6
    assert FAKE_TOKEN not in conf["text"] and FAKE_TOKEN not in diff["diff"]


def test_who_may_read(client, world, project):
    p = project
    with _as(world, "outsider"):
        outsider = client.get(f"{p['base']}/refs")
    with _as(world, "no_repo"):
        no_repo = client.get(f"{p['base']}/file", params={"path": "src/app.py"})
    with world.acting_as(None):
        anonymous = client.get(f"{p['base']}/refs")
    assert outsider.status_code in (403, 404), outsider.text
    assert no_repo.status_code == 403, no_repo.text
    assert anonymous.status_code in (401, 403), anonymous.text


def test_a_repository_not_bound_to_the_project_is_refused(client, world, project, engine):
    p = project
    other = f"rb-{uuid.uuid4().hex[:8]}"
    with engine.begin() as db:
        db.execute(text("INSERT INTO projects (id, workspace_id, name, slug) SELECT :id, "
                        "workspace_id, :id, :id FROM projects WHERE id = :p"),
                   {"id": other, "p": world.project_a})
        elsewhere = local_projects.create_for_project(db, get_settings(), other, name="other",
                                                      actor="t")
    with _as(world, "viewer"):
        by_name = client.get(f"{p['base']}/refs", params={"repo": elsewhere["full_name"]})
        by_id = client.get(f"{p['base']}/refs", params={"repo": elsewhere["binding_id"]})
    for r in (by_name, by_id):
        assert r.status_code == 404 and r.json()["error"] == "repository_not_bound", r.text


def _origin(tmp_path):
    work = tmp_path / "gh-work"
    work.mkdir()
    run = lambda *a: subprocess.run(["git", *a], cwd=work, check=True, capture_output=True)  # noqa: E731
    run("init", "-q", "-b", "trunk")
    (work / "README.md").write_text("hello from github\n")
    run("add", ".")
    run("-c", "user.name=Gee", "-c", "user.email=g@example.com", "commit", "-q", "-m", "init")
    run("tag", "v0.1")
    bare = tmp_path / "gh-origin.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(work), str(bare)], check=True,
                   capture_output=True)
    return bare


def _new_project(engine, world):
    pid = f"rb-{uuid.uuid4().hex[:8]}"
    with engine.begin() as db:
        db.execute(text("INSERT INTO projects (id, workspace_id, name, slug) SELECT :id, "
                        "workspace_id, :id, :id FROM projects WHERE id = :p"),
                   {"id": pid, "p": world.project_a})
    return pid


def _bind_github(engine, pid, full_name="acme/web", branch="trunk"):
    bid = f"ghb_{uuid.uuid4().hex[:10]}"
    owner, name = full_name.split("/")
    with engine.begin() as db:
        db.execute(text("INSERT INTO github_connections (id, project_id, connection_label, "
                        "auth_method, credential_ref, status, created_by) VALUES (:c, :p, 'token', "
                        "'personal_access_token', 'secret:none', 'active', 'test') "
                        "ON CONFLICT DO NOTHING"), {"c": f"ghc_{pid}", "p": pid})
        db.execute(text("INSERT INTO github_repository_bindings (id, project_id, connection_id, "
                        "owner, name, full_name, role, default_branch, created_by) VALUES "
                        "(:i, :p, :c, :o, :n, :f, 'source', :b, 'test')"),
                   {"i": bid, "p": pid, "c": f"ghc_{pid}", "o": owner, "n": name,
                    "f": full_name, "b": branch})
    return bid


@pytest.fixture
def fetches(monkeypatch):
    """Every real fetch of a binding's mirror, counted (the fetch itself still runs)."""
    seen = []
    real = repo_browse.fetch_mirror
    monkeypatch.setattr(repo_browse, "fetch_mirror",
                        lambda path, *a: seen.append(str(path)) or real(path, *a))
    return seen


def _access(monkeypatch, urls):
    """The binding credential's view of the remote: project id → clone URL."""
    monkeypatch.setattr(repo_browse, "github_mirror_access",
                        lambda c, s, pid, row: (urls[pid], {}, "https://api.github.com",
                                                "connection"))


def test_a_multi_repo_project_reads_a_github_binding_through_its_own_mirror(
        client, world, project, engine, tmp_path, monkeypatch, fetches):
    p = project
    origin = _origin(tmp_path)
    bid = _bind_github(engine, p["pid"])
    _access(monkeypatch, {p["pid"]: local_repo.file_url(origin)})
    with _as(world, "viewer"):
        refs = client.get(f"{p['base']}/refs", params={"repo": "acme/web"})
        readme = client.get(f"{p['base']}/file", params={"repo": bid, "path": "README.md"})
        primary = client.get(f"{p['base']}/file", params={"path": "src/app.py"})
    assert refs.status_code == 200, refs.text
    assert refs.json()["default_branch"] == "trunk"
    assert [t["name"] for t in refs.json()["tags"]] == ["v0.1"]
    assert {r["full_name"] for r in refs.json()["repositories"]} == {p["bound"]["full_name"],
                                                                     "acme/web"}
    assert readme.json()["text"] == "hello from github\n"
    assert readme.json()["repository"] == {"id": bid, "full_name": "acme/web", "host": "github",
                                           "role": "source"}
    assert primary.json()["repository"]["host"] == "local"
    assert len(fetches) == 1                                  # verified once, then fresh
    assert bid in fetches[0] and "_mirrors" not in fetches[0]   # its own mirror, not the builds'


def test_another_tenants_mirror_is_never_served_to_a_binding_that_cannot_read_it(
        client, world, project, engine, tmp_path, monkeypatch, fetches):
    """Blocker 2: B binds the same repository A just fetched, with a credential that cannot
    read it: B is refused, never handed A's copy (fresh or stale)."""
    p = project
    origin = _origin(tmp_path)
    other = _new_project(engine, world)
    a, b = _bind_github(engine, p["pid"]), _bind_github(engine, other)
    _access(monkeypatch, {p["pid"]: local_repo.file_url(origin),
                          other: local_repo.file_url(tmp_path / "no-access.git")})
    with _as(world, "viewer"):
        ok = client.get(f"{p['base']}/file", params={"repo": a, "path": "README.md"})
        refused = client.get(f"/v1/projects/{other}/repo/file",
                             params={"repo": b, "path": "README.md"})
        again = client.get(f"/v1/projects/{other}/repo/refs", params={"repo": "acme/web"})
    assert ok.status_code == 200 and ok.json()["text"] == "hello from github\n"
    assert refused.status_code == 403, refused.text
    assert refused.json()["error"] == "repository_access_refused"
    assert "hello" not in refused.text and again.status_code == 403


def test_revoked_access_refuses_and_only_a_network_failure_serves_a_capped_stale_copy(
        client, world, project, engine, tmp_path, monkeypatch):
    """Major 1: 401/403/404 refuse even with a copy; a network failure serves it, marked stale,
    only within STALE_MAX_SECONDS of the binding last proving access."""
    p = project
    origin = _origin(tmp_path)
    bid = _bind_github(engine, p["pid"])
    _access(monkeypatch, {p["pid"]: local_repo.file_url(origin)})
    read = lambda: client.get(f"{p['base']}/file", params={"repo": bid, "path": "README.md"})  # noqa: E731
    with _as(world, "viewer"):
        assert read().status_code == 200
        monkeypatch.setattr(repo_browse, "MIRROR_TTL_SECONDS", 0)
        monkeypatch.setattr(repo_browse, "_backoff", lambda failures: 0.0)
        monkeypatch.setattr(repo_browse, "fetch_mirror",
                            lambda *a: (False, "network", "Could not resolve host: github.com"))
        stale = read()
        monkeypatch.setattr(repo_browse, "STALE_MAX_SECONDS", 0)
        too_old = read()
        monkeypatch.setattr(repo_browse, "STALE_MAX_SECONDS", 3600)
        monkeypatch.setattr(repo_browse, "fetch_mirror",
                            lambda *a: (False, "auth", "The requested URL returned error: 403"))
        revoked = read()
    assert stale.status_code == 200 and stale.json()["stale"] is True
    assert too_old.status_code == 503 and too_old.json()["error"] == "repository_unreachable"
    assert revoked.status_code == 403 and "hello" not in revoked.text


def test_a_failed_fetch_backs_off_instead_of_retrying_every_read(
        client, world, project, engine, tmp_path, monkeypatch):
    """Major 2: attempted_at and failures are recorded; reads inside the backoff do not fetch."""
    p = project
    bid = _bind_github(engine, p["pid"])
    _access(monkeypatch, {p["pid"]: "file:///unused.git"})
    calls = []
    monkeypatch.setattr(repo_browse, "fetch_mirror",
                        lambda *a: calls.append(1) or (False, "network", "Could not resolve"))
    with _as(world, "viewer"):
        first = client.get(f"{p['base']}/refs", params={"repo": bid})
        second = client.get(f"{p['base']}/refs", params={"repo": bid})
    assert first.status_code == 503 and second.status_code == 503       # never verified: no copy
    assert calls == [1]


def test_a_local_repository_of_another_project_can_be_neither_bound_nor_read(
        client, world, project, engine):
    """Blocker 1: project A naming `local_<B>/app` — the bind is refused, and a row that names
    it anyway (written before this fix) is not read."""
    from boss_engine.services.github_connections import GitHubConnectionService

    p = project
    victim = _new_project(engine, world)
    with engine.begin() as db:
        theirs = local_projects.create_for_project(db, get_settings(), victim, name="secret",
                                                   actor="t")
    local_repo.commit_files(local_repo.bare_path(theirs["owner"], theirs["repo"]), "main",
                            {"key.txt": "theirs\n"}, "theirs")
    _bind_github(engine, p["pid"], "acme/placeholder")             # A has a GitHub connection
    with engine.begin() as db, pytest.raises(ValueError, match="local repository"):
        GitHubConnectionService(get_settings()).create_repository_binding(
            db, project_id=p["pid"], connection_id=f"ghc_{p['pid']}",
            repository=theirs["full_name"], role="source", default_branch=None, metadata={},
            actor="t")
    with engine.begin() as db:                                      # an old row, written anyway
        db.execute(text("INSERT INTO github_repository_bindings (id, project_id, connection_id, "
                        "owner, name, full_name, role, default_branch, created_by) VALUES "
                        "(:i, :p, :c, :o, :n, :f, 'source', 'main', 'test')"),
                   {"i": f"ghb_{uuid.uuid4().hex[:10]}", "p": p["pid"], "c": f"ghc_{p['pid']}",
                    "o": theirs["owner"], "n": theirs["repo"], "f": theirs["full_name"]})
    with _as(world, "viewer"):
        r = client.get(f"{p['base']}/file", params={"repo": theirs["full_name"],
                                                     "path": "key.txt"})
    assert r.status_code == 404 and r.json()["error"] == "repository_not_bound", r.text
    assert "theirs" not in r.text


@pytest.mark.parametrize("credential_ref", ["secret:none", "env:BOSS_GITHUB_TOKEN"])
def test_the_install_token_is_never_used_to_read_a_bound_repository(
        client, world, project, engine, tmp_path, monkeypatch, fetches, credential_ref):
    """Re-review blocker: with BOSS_GITHUB_TOKEN set, a binding whose own connection cannot read
    the repository (no resolvable secret, or a reference to the install's token itself) is
    refused on this multi-organisation install — never fetched with the install's token."""
    p = project
    install_token = "ghp_" + "Zz9" * 12
    monkeypatch.setattr(get_settings(), "github_token", install_token)
    monkeypatch.setenv("BOSS_GITHUB_TOKEN", install_token)
    bid = _bind_github(engine, p["pid"], "victim-org/private-repo")
    with engine.begin() as db:
        db.execute(text("UPDATE github_connections SET credential_ref = :r WHERE id = :c"),
                   {"r": credential_ref, "c": f"ghc_{p['pid']}"})
        orgs = db.execute(text("SELECT count(*) FROM orgs")).scalar()
    assert orgs > 1
    with _as(world, "viewer"):
        r = client.get(f"{p['base']}/file", params={"repo": bid, "path": "README.md"})
        refs = client.get(f"{p['base']}/refs", params={"repo": "victim-org/private-repo"})
    assert r.status_code == 403 and r.json()["error"] == "repository_access_refused", r.text
    assert refs.status_code == 403
    assert fetches == []                                          # nothing was even fetched
    assert install_token not in r.text


def test_the_bindings_own_connection_credential_is_what_a_read_fetches_with(
        world, project, engine, monkeypatch):
    p = project
    own_token = "ghp_" + "Own" * 12
    monkeypatch.setenv("RB_TEST_OWN_GITHUB_TOKEN", own_token)
    monkeypatch.setattr(get_settings(), "github_token", "ghp_" + "Zz9" * 12)
    _bind_github(engine, p["pid"], "acme/web")
    with engine.begin() as db:
        db.execute(text("UPDATE github_connections SET credential_ref = :r WHERE id = :c"),
                   {"r": "env:RB_TEST_OWN_GITHUB_TOKEN", "c": f"ghc_{p['pid']}"})
        row = repo_browse.binding_for(db, p["pid"], "acme/web")
        token, api_base, kind = repo_browse.binding_credential(db, get_settings(), p["pid"], row)
    assert token == own_token and kind == "connection" and "api.github.com" in api_base


@pytest.mark.parametrize("credential_ref", ["secret:none", "identity_github:app"])
def test_a_read_uses_the_credential_builds_use_when_its_own_cannot_be_read(
        world, project, engine, monkeypatch, credential_ref):
    """Walk P-2 (P0): builds on a GitHub project worked while its Repo tab said "its credential
    could not be read here". On a single-organisation install the read asks the builds' own
    resolver (github_connections.build_credential) instead of stopping at the first source."""
    from boss_engine.services import github_connections

    p = project
    build_token = "ghp_" + "Bld" * 12
    asked: list[tuple[str, str, str]] = []

    def build_credential(c, settings, project_id, owner, repo):
        asked.append((project_id, owner, repo))
        return build_token, "https://api.github.com"

    monkeypatch.setattr(github_connections, "build_credential", build_credential)
    monkeypatch.setattr(repo_browse, "single_org_install", lambda c: True)
    from boss_engine.identity import github_setup
    monkeypatch.setattr(github_setup, "control_plane_token", lambda c, o, n: None)
    _bind_github(engine, p["pid"], "acme/built")
    with engine.begin() as db:
        db.execute(text("UPDATE github_connections SET credential_ref = :r WHERE id = :c"),
                   {"r": credential_ref, "c": f"ghc_{p['pid']}"})
        row = repo_browse.binding_for(db, p["pid"], "acme/built")
        token, api_base, kind = repo_browse.binding_credential(db, get_settings(), p["pid"], row)
    assert token == build_token and kind == "build" and "api.github.com" in api_base
    assert asked == [(p["pid"], "acme", "built")]


def test_a_builds_credential_for_another_host_is_never_used_for_a_read(
        world, project, engine, monkeypatch):
    from boss_engine.services import github_connections

    p = project
    monkeypatch.setattr(github_connections, "build_credential",
                        lambda *a: ("ghp_" + "Ghe" * 12, "https://ghe.example.test/api/v3"))
    monkeypatch.setattr(repo_browse, "single_org_install", lambda c: True)
    _bind_github(engine, p["pid"], "acme/elsewhere")
    with engine.begin() as db:
        db.execute(text("UPDATE github_connections SET credential_ref = 'secret:none' "
                        "WHERE id = :c"), {"c": f"ghc_{p['pid']}"})
        row = repo_browse.binding_for(db, p["pid"], "acme/elsewhere")
        with pytest.raises(repo_browse.RepoBrowseError) as refused:
            repo_browse.binding_credential(db, get_settings(), p["pid"], row)
    assert refused.value.status == 403 and "Settings › Repos" in str(refused.value)


def test_the_boot_audit_names_bindings_of_another_projects_local_repository(engine, world,
                                                                            project):
    from boss_engine.services.repo_browse import foreign_local_bindings

    p = project
    bid = f"ghb_{uuid.uuid4().hex[:10]}"
    _bind_github(engine, p["pid"], "acme/placeholder")            # its GitHub connection
    with engine.begin() as db:
        db.execute(text("INSERT INTO github_repository_bindings (id, project_id, connection_id, "
                        "owner, name, full_name, role, default_branch, created_by) VALUES "
                        "(:i, :p, :c, 'local_someone-else', 'app', 'local_someone-else/app', "
                        "'source', 'main', 'test')"),
                   {"i": bid, "p": p["pid"], "c": f"ghc_{p['pid']}"})
        found = {r["id"] for r in foreign_local_bindings(db)}
    assert bid in found
    assert not any(r == p["bound"].get("binding_id") for r in found)   # its own local repo is fine


def test_the_switch_turns_the_routes_off(client, world, project, monkeypatch):
    monkeypatch.setattr(get_settings(), "repo_browse_enabled", False)
    with _as(world, "viewer"):
        r = client.get(f"{project['base']}/refs")
    assert r.status_code == 404 and r.json()["error"] == "repo_browse_off"


def test_links_name_the_change_and_build_and_about_says_how_to_clone(client, world, project, engine):
    """BOSSAPP-1577 (T14): the Repo tab's chips and Clone, from what BOSS records."""
    p = project
    with engine.begin() as db:
        db.execute(text(
            "INSERT INTO local_change_sets (id, project_id, repository, number, branch, base_branch, "
            "title, state, head_sha) VALUES (:id, :p, :r, 4, 'feature/x', 'main', 'Add d', 'open', :h)"),
            {"id": f"lcs-{uuid.uuid4().hex[:8]}", "p": p["pid"], "r": p["bound"]["full_name"], "h": p["three"]})
    with _as(world, "viewer"):
        links = client.get(f"{p['base']}/links", params={"sha": [p["three"], p["one"]], "branch": ["feature/x", "main"]})
        about = client.get(f"{p['base']}/about")
        bad = client.get(f"{p['base']}/links", params={"branch": ["--all"]})
    assert links.status_code == 200, links.text
    body = links.json()
    assert body["commits"][p["three"]]["change"]["href"] == f"/changes/{p['pid']}/4"
    assert p["one"] not in body["commits"]
    assert body["branches"]["feature/x"]["change"]["number"] == 4 and "main" not in body["branches"]
    assert bad.status_code == 422
    assert about.status_code == 200, about.text
    assert about.json()["clone"]["url"].endswith(".git")
    assert about.json()["clone"]["command"].startswith("git clone ")
    assert about.json()["scope"]["scoped"] is False
