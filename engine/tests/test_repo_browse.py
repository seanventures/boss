"""REPO BROWSE (BOSSAPP-1576): a repository at any ref, one implementation for the API and the
agents' source tools. Real git on a fixture repository with known authors, dates and lines.

  * blame is CORRECT: each line names the commit, author and date that last changed it;
  * refs are names: option-, range- and revision-shaped refs are refused before git sees them;
  * paths stay inside: `..`, absolute paths, `.git`, and a symlink out are refused or not read;
  * binaries and large files are described, never sent; blame refuses them;
  * history follows a rename; compare lists commits, files (renames, binaries) and the diff;
  * the MCP tools read through the same service (contract), and return the same commits.
"""
from __future__ import annotations

import os
import re
import subprocess
import time
from contextlib import contextmanager

import pytest

from boss_engine.services import repo_browse
from boss_engine.services.repo_browse import GitRepo, RepoBrowseError
from boss_engine.tools import build_default_registry, builtin


def _git(cwd, *args, env=None):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
                          env={**os.environ, **(env or {})}).stdout.strip()


def _commit(work, message, author, when):
    stamp = f"{when} +0000"
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", message, env={
        "GIT_AUTHOR_NAME": author, "GIT_AUTHOR_EMAIL": f"{author.lower()}@example.com",
        "GIT_COMMITTER_NAME": author, "GIT_COMMITTER_EMAIL": f"{author.lower()}@example.com",
        "GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp})
    return _git(work, "rev-parse", "HEAD")


@pytest.fixture()
def fixture_repo(tmp_path):
    """Three commits by two authors on main, a tag, a feature branch; a rename, a binary and
    a symlink that points out of the repository."""
    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    (work / "app.py").write_text("one\ntwo\nthree\n")
    (work / "lib").mkdir()
    (work / "lib" / "old.py").write_text("VALUE = 1\n")
    first = _commit(work, "first", "Ann", "2026-01-01T10:00:00")
    (work / "app.py").write_text("one\nTWO\nthree\nfour\n")
    _git(work, "mv", "lib/old.py", "lib/new.py")
    (work / "logo.png").write_bytes(b"\x89PNG\x00\x00\x01binary")
    os.symlink("/etc/passwd", work / "escape")
    second = _commit(work, "second", "Bob", "2026-02-02T11:30:00")
    _git(work, "tag", "v1")
    _git(work, "checkout", "-q", "-b", "feature")
    (work / "app.py").write_text("one\nTWO\nthree\nfour\nfive\n")
    third = _commit(work, "third", "Cid", "2026-03-03T12:00:00")
    _git(work, "checkout", "-q", "main")
    bare = tmp_path / "repo.git"
    _git(tmp_path, "clone", "-q", "--bare", str(work), str(bare))
    return {"work": work, "bare": bare, "first": first, "second": second, "third": third}


@pytest.fixture()
def repo(fixture_repo):
    return GitRepo(fixture_repo["bare"], label="acme/app")


# ── blame is correct ──────────────────────────────────────────────────────────────────────────

def test_blame_names_the_commit_author_and_date_of_every_line(repo, fixture_repo):
    out = repo.blame("main", "app.py")
    got = [(line["line"], line["content"], line["sha"], line["author"]) for line in out["lines"]]
    first, second = fixture_repo["first"], fixture_repo["second"]
    assert got == [(1, "one", first, "Ann"), (2, "TWO", second, "Bob"),
                   (3, "three", first, "Ann"), (4, "four", second, "Bob")]
    assert out["lines"][0]["date"].startswith("2026-01-01T10:00:00")
    assert out["lines"][1]["date"].startswith("2026-02-02T11:30:00")
    assert out["commits"][second]["message"] == "second"
    assert [(r["start"], r["end"], r["sha"]) for r in out["ranges"]] == [
        (1, 1, first), (2, 2, second), (3, 3, first), (4, 4, second)]


def test_blame_at_another_ref_reads_that_ref(repo, fixture_repo):
    at_tag = repo.blame("v1", "app.py")
    on_branch = repo.blame("feature", "app.py")
    at_first = repo.blame(fixture_repo["first"], "app.py")
    assert len(at_tag["lines"]) == 4
    assert on_branch["lines"][-1] == {**on_branch["lines"][-1], "content": "five",
                                      "sha": fixture_repo["third"], "author": "Cid"}
    assert {line["author"] for line in at_first["lines"]} == {"Ann"}


def test_blame_refuses_binaries_large_files_and_folders(repo, monkeypatch):
    with pytest.raises(RepoBrowseError) as binary:
        repo.blame("main", "logo.png")
    assert binary.value.error == "binary"
    with pytest.raises(RepoBrowseError) as folder:
        repo.blame("main", "lib")
    assert folder.value.error == "not_a_file"
    monkeypatch.setattr(repo_browse, "FILE_CAP_BYTES", 5)
    with pytest.raises(RepoBrowseError) as big:
        repo.blame("main", "app.py")
    assert big.value.error == "too_large"


# ── refs are names ────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("ref", [
    "--output=/tmp/x", "-n", "main..feature", "main...feature", "HEAD~1", "main^", "main:app.py",
    "@{1}", "main@{yesterday}", "a b", "x\ny", "refs//heads", "main/", "main.lock", ".hidden",
    "x" * 300, "",
])
def test_a_ref_that_is_not_a_name_is_refused_before_git_sees_it(repo, ref):
    with pytest.raises(RepoBrowseError) as refused:
        repo.resolve(ref)
    assert refused.value.error == "bad_ref" and refused.value.status == 422


def test_a_branch_a_tag_and_a_sha_resolve_and_an_unknown_one_is_404(repo, fixture_repo):
    assert repo.resolve("main") == fixture_repo["second"]
    assert repo.resolve("v1") == fixture_repo["second"]
    assert repo.resolve("feature") == fixture_repo["third"]
    assert repo.resolve(fixture_repo["first"][:9]) == fixture_repo["first"]
    with pytest.raises(RepoBrowseError) as missing:
        repo.resolve("nope")
    assert missing.value.status == 404 and missing.value.error == "unknown_ref"


def test_refs_lists_branches_default_first_and_tags(repo, fixture_repo):
    refs = repo.refs()
    assert refs["default_branch"] == "main"
    assert refs["branches"][0]["name"] == "main" and refs["branches"][0]["default"] is True
    assert {b["name"] for b in refs["branches"]} == {"main", "feature"}
    assert refs["tags"] == [{**refs["tags"][0], "name": "v1", "sha": fixture_repo["second"]}]


# ── paths stay inside ─────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("path", ["../../etc/passwd", "/etc/passwd", ".git/config", ".git",
                                  "lib/../../x", "./app.py", "a\x00b", "lib\\new.py"])
def test_a_path_outside_the_repository_is_refused(repo, path):
    for read in (lambda: repo.file("main", path), lambda: repo.blame("main", path),
                 lambda: repo.history("main", path), lambda: repo.tree("main", path)):
        with pytest.raises(RepoBrowseError) as refused:
            read()
        assert refused.value.error == "bad_path", path


def test_a_committed_symlink_is_shown_as_its_target_never_followed(repo):
    view = repo.file("main", "escape")
    assert view["symlink"] is True and view["text"] == "/etc/passwd"
    tree = {i["name"]: i for i in repo.tree("main")["items"]}
    assert tree["escape"]["type"] == "symlink"


def test_a_pathspec_is_literal_never_a_glob(repo):
    assert repo.history("main", "*.py")["items"] == []
    with pytest.raises(RepoBrowseError):
        repo.file("main", "*.py")


def test_a_checkout_symlink_out_of_the_repository_is_never_read(fixture_repo):
    snap = repo_browse.WorkTreeSnapshot(str(fixture_repo["work"]))
    assert snap.read("escape") is None
    assert "escape" not in {f["file"] for f in repo_browse.list_files(snap)[0]}
    hits, _, _ = repo_browse.search(snap, re.compile("root"))
    assert hits == []


# ── large files and binaries ──────────────────────────────────────────────────────────────────

def test_a_binary_and_a_large_file_are_described_not_sent(repo, monkeypatch):
    png = repo.file("main", "logo.png")
    assert png["binary"] is True and png["text"] is None and png["size"] == 13
    monkeypatch.setattr(repo_browse, "FILE_CAP_BYTES", 10)
    big = repo.file("main", "app.py")
    assert big["too_large"] is True and big["text"] is None and big["size"] > 10


def test_a_file_at_an_older_ref_and_a_folder(repo, fixture_repo):
    old = repo.file(fixture_repo["first"], "app.py")
    assert old["text"] == "one\ntwo\nthree\n" and old["lines"] == 3 and old["language"] == "python"
    with pytest.raises(RepoBrowseError) as folder:
        repo.file("main", "lib")
    assert folder.value.error == "is_directory"
    with pytest.raises(RepoBrowseError) as gone:
        repo.file("main", "lib/old.py")
    assert gone.value.status == 404
    lib = repo.tree(fixture_repo["first"], "lib")
    assert [i["path"] for i in lib["items"]] == ["lib/old.py"]
    root = repo.tree("main")
    assert root["items"][0]["type"] == "tree"                          # folders first


# ── history and compare ──────────────────────────────────────────────────────────────────────

def test_file_history_follows_a_rename_and_pages(repo, fixture_repo):
    renamed = repo.history("main", "lib/new.py")
    assert [c["sha"] for c in renamed["items"]] == [fixture_repo["second"], fixture_repo["first"]]
    page = repo.history("feature", limit=1, skip=1)
    assert [c["message"] for c in page["items"]] == ["second"] and page["next_skip"] == 2
    found = repo.history("feature", search="five")
    assert [c["sha"] for c in found["items"]] == [fixture_repo["third"]]


def test_compare_lists_commits_files_and_the_diff(repo, fixture_repo):
    out = repo.compare(fixture_repo["first"], "feature")
    assert [c["message"] for c in out["commits"]] == ["third", "second"]
    assert out["ahead"] == 2 and out["behind"] == 0
    files = {f["path"]: f for f in out["files"]}
    assert files["lib/new.py"]["status"] == "renamed"
    assert files["lib/new.py"]["previous_path"] == "lib/old.py"
    assert files["logo.png"]["binary"] is True and files["logo.png"]["status"] == "added"
    assert files["app.py"]["additions"] == 3 and files["app.py"]["deletions"] == 1
    assert "+five" in out["diff"] and out["diff_truncated"] is False
    with pytest.raises(RepoBrowseError):
        repo.compare("main", "--exec=x")


def test_the_first_commit_compares_against_the_empty_tree(repo, fixture_repo):
    """Walk R-3: a root commit shows the files it added (GitHub's view), not "no parent"."""
    out = repo.compare(repo_browse.EMPTY_TREE, fixture_repo["first"])
    assert out["base_sha"] == repo_browse.EMPTY_TREE and out["merge_base"] is None
    assert [c["message"] for c in out["commits"]] == ["first"]
    assert out["ahead"] == 1 and out["behind"] == 0
    files = {f["path"]: f for f in out["files"]}
    assert set(files) == {"app.py", "lib/old.py"}
    assert all(f["status"] == "added" for f in files.values())
    assert files["app.py"]["additions"] == 3
    assert "+VALUE = 1" in out["diff"]


class _Nested:
    """A connection whose savepoints do nothing: the credential rules below need no database."""

    @contextmanager
    def begin_nested(self):
        yield self


def _credential_world(monkeypatch, *, own="", single=True, build=("ghp_" + "Bld" * 12, "https://api.github.com"),
                      ref="secret:gone"):
    from boss_engine.services import github_connections

    class Service:
        def __init__(self, settings):
            pass

        def get_connection(self, c, project_id, connection_id):
            return {"status": "active", "api_base_url": None, "credential_ref": ref}

        def token_for_connection(self, c, *, project_id, connection_id):
            return own

    asked = []
    monkeypatch.setattr(github_connections, "GitHubConnectionService", Service)
    monkeypatch.setattr(github_connections, "build_credential",
                        lambda c, s, pid, o, n: asked.append((pid, o, n)) or build)
    monkeypatch.setattr(repo_browse, "single_org_install", lambda c: single)
    return asked


_ROW = {"id": "ghb_1", "connection_id": "ghc_1", "owner": "acme", "name": "web", "full_name": "acme/web"}
_SETTINGS = type("S", (), {"github_token": ""})()


def test_a_read_falls_back_to_the_credential_its_builds_use(monkeypatch):
    """Walk P-2 (P0): builds on a GitHub project worked while its Repo tab said "its credential
    could not be read here" — the read stopped at the connection's own secret while a build asks
    the whole resolver (build_credential). On a single-organisation install the read asks it too."""
    asked = _credential_world(monkeypatch)
    token, base, kind = repo_browse.binding_credential(_Nested(), _SETTINGS, "p1", _ROW)
    assert token == "ghp_" + "Bld" * 12 and kind == "build" and "api.github.com" in base
    assert asked == [("p1", "acme", "web")]


def test_the_connections_own_credential_still_comes_first(monkeypatch):
    asked = _credential_world(monkeypatch, own="ghp_" + "Own" * 12)
    token, _, kind = repo_browse.binding_credential(_Nested(), _SETTINGS, "p1", _ROW)
    assert token == "ghp_" + "Own" * 12 and kind == "connection" and asked == []


def test_a_multi_org_install_never_falls_back_and_says_where_to_fix_it(monkeypatch):
    asked = _credential_world(monkeypatch, single=False)
    with pytest.raises(RepoBrowseError) as refused:
        repo_browse.binding_credential(_Nested(), _SETTINGS, "p1", _ROW)
    assert refused.value.status == 403 and refused.value.error == "repository_access_refused"
    assert "Settings › Repos" in str(refused.value)
    assert asked == []


def test_a_builds_credential_for_another_host_is_never_sent_here(monkeypatch):
    _credential_world(monkeypatch, build=("ghp_" + "Ghe" * 12, "https://ghe.example.test/api/v3"))
    with pytest.raises(RepoBrowseError) as refused:
        repo_browse.binding_credential(_Nested(), _SETTINGS, "p1", _ROW)
    assert refused.value.status == 403


def test_the_setup_app_that_cannot_mint_falls_back_on_a_single_org_install(monkeypatch):
    from boss_engine.identity import github_setup

    _credential_world(monkeypatch, ref="identity_github:app")
    monkeypatch.setattr(github_setup, "control_plane_token", lambda c, o, n: None)
    token, _, kind = repo_browse.binding_credential(_Nested(), _SETTINGS, "p1", _ROW)
    assert kind == "build" and token


# ── the MCP tools read through the same service ──────────────────────────────────────────────

class _Ctx:
    settings = type("S", (), {"boss_edition": "community", "target_github_owner": "",
                              "github_token": ""})()

    @contextmanager
    def begin(self):
        raise RuntimeError("no database in this test")
        yield  # pragma: no cover


def _tool(name, args):
    return build_default_registry().invoke(name, _Ctx(), project_id="p1", actor="member",
                                           args=dict(args))


@pytest.fixture()
def checkout(fixture_repo, monkeypatch):
    root = str(fixture_repo["work"])
    monkeypatch.setattr(builtin, "_repo_root", lambda *a, **k: (root, None))
    return root


def test_the_source_tools_call_the_shared_service(checkout, monkeypatch):
    """Contract: list_source, read_code, search_code and git_history are thin over repo_browse."""
    calls = []
    for name in ("list_files", "read_file", "search"):
        real = getattr(repo_browse, name)
        monkeypatch.setattr(repo_browse, name,
                            lambda *a, _r=real, _n=name, **k: calls.append(_n) or _r(*a, **k))
    real_history = GitRepo.history
    monkeypatch.setattr(GitRepo, "history",
                        lambda self, *a, **k: calls.append("history") or real_history(self, *a, **k))
    assert _tool("list_source", {"repo": "boss"})["files"]
    assert _tool("read_code", {"repo": "boss", "file": "app.py"})["content"] == "one\nTWO\nthree\nfour\n"
    assert _tool("search_code", {"repo": "boss", "pattern": "TWO"})["matches"]
    assert _tool("git_history", {"repo": "boss"})["commits"]
    assert calls == ["list_files", "read_file", "search", "history"]


def test_the_tools_and_the_api_service_return_the_same_data(checkout, repo, fixture_repo):
    tool = _tool("git_history", {"repo": "boss", "file": "lib/new.py"})
    api = repo.history("main", "lib/new.py")
    assert [c["sha"] for c in tool["commits"]] == [c["short"] for c in api["items"]]
    assert [c["subject"] for c in tool["commits"]] == [c["message"] for c in api["items"]]
    read = _tool("read_code", {"repo": "boss", "file": "app.py", "start": 2, "end": 3})
    assert read["content"] == "TWO\nthree\n" and read["total_lines"] == 4
    assert read["content"] in repo.file("main", "app.py")["text"]
    found = _tool("search_code", {"repo": "boss", "pattern": "^four$"})["matches"]
    assert found == repo.search("main", "^four$")["matches"]


def test_the_tools_never_read_through_a_symlink_or_outside_the_checkout(checkout):
    assert _tool("read_code", {"repo": "boss", "file": "escape"})["ok"] is False
    assert _tool("read_code", {"repo": "boss", "file": "../../etc/passwd"})["ok"] is False
    assert _tool("git_history", {"repo": "boss", "file": "../x"})["ok"] is False
    assert _tool("read_code", {"repo": "boss", "file": "logo.png"})["binary"] is True


def test_an_image_without_git_is_refused_in_words(tmp_path, monkeypatch):
    (tmp_path / "a.py").write_text("x = 1\n")
    monkeypatch.setattr(builtin, "_repo_root", lambda *a, **k: (str(tmp_path), None))
    out = _tool("git_history", {"repo": "boss"})
    assert out["ok"] is False and "no git history in this install" in out["error"]
    assert _tool("read_code", {"repo": "boss", "file": "a.py"})["content"] == "x = 1\n"


class _Bindings:
    """github_repository_bindings for one project: a primary local repo, a Bitbucket one."""

    rows = [{"id": "b-local", "full_name": "local-p1/app", "owner": "local-p1", "name": "app",
             "host": "local", "role": "primary", "default_branch": "main"},
            {"id": "b-bb", "full_name": "acme/api", "owner": "acme", "name": "api",
             "host": "bitbucket", "role": "source", "default_branch": "main"}]

    def execute(self, statement, params=None):
        assert params == {"p": "p1"}
        return type("R", (), {"mappings": lambda _self: list(self.rows)})()


def test_a_repository_is_picked_by_id_or_name_and_an_unbound_one_is_refused():
    c = _Bindings()
    assert repo_browse.binding_for(c, "p1")["id"] == "b-local"                 # the primary
    assert repo_browse.binding_for(c, "p1", "b-bb")["full_name"] == "acme/api"
    assert repo_browse.binding_for(c, "p1", "ACME/API")["id"] == "b-bb"
    with pytest.raises(RepoBrowseError) as refused:
        repo_browse.binding_for(c, "p1", "other/repo")
    assert refused.value.status == 404 and refused.value.error == "repository_not_bound"


def test_a_host_without_a_provider_is_refused_in_words_and_one_registers_like_the_others(
        monkeypatch, repo):
    c = _Bindings()
    with pytest.raises(RepoBrowseError) as refused:
        repo_browse.open_repo(c, None, "p1", "acme/api")
    assert refused.value.status == 501 and refused.value.error == "host_not_supported"
    monkeypatch.setitem(repo_browse.PROVIDERS, "bitbucket", lambda c, s, p, row: lambda: repo)
    opened = repo_browse.open_repo(c, None, "p1", "acme/api")
    assert opened.binding["host"] == "bitbucket" and opened.refs()["default_branch"] == "main"


# ── review fixes (PR #455): tenancy, revoked access, DB-free fetches, DoS budgets, masking ─────

def test_a_local_owner_naming_another_project_never_opens_its_repository(monkeypatch):
    """Blocker 1: a binding row in p1 naming `local_p2/app` must not read p2's directory."""
    class Rows(_Bindings):
        rows = [{"id": "b-x", "full_name": "local_p2/app", "owner": "local_p2", "name": "app",
                 "host": "local", "role": "primary", "default_branch": "main"}]
    with pytest.raises(RepoBrowseError) as refused:
        repo_browse.locate(Rows(), None, "p1")
    assert refused.value.status == 404 and refused.value.error == "repository_not_bound"


def test_the_source_tools_refuse_another_projects_local_repository():
    """Blocker 1 for the MCP tools: even with a binding row, local_<other> is not bound here."""
    class Conn:
        def execute(self, *a, **k):
            return type("R", (), {"first": lambda self: ("b1",)})()

    class Ctx:
        @contextmanager
        def begin(self):
            yield Conn()
    assert builtin._project_repository_bound(Ctx(), "p1", "local_p2/app") is False
    assert builtin._project_repository_bound(Ctx(), "p1", "local_p1/app") is True


def test_a_read_says_which_kind_of_credential_fetched_it_never_the_credential(
        monkeypatch, tmp_path, fixture_repo):
    """Review of #476: the builds' fallback is visible — every read names the credential KIND."""
    from boss_engine.services import local_repo

    monkeypatch.setattr(local_repo, "root", lambda settings=None: tmp_path)
    monkeypatch.setattr(repo_browse, "github_mirror_access",
                        lambda *a: ("file:///nowhere.git", {"GIT_SECRET": "x"}, "https://api.github.com",
                                    "build"))
    monkeypatch.setattr(repo_browse, "_open_mirror",
                        lambda path, row, url, env: GitRepo(fixture_repo["bare"], label="acme/web"))

    class Rows(_Bindings):
        rows = [{"id": "b-gh", "full_name": "acme/web", "owner": "acme", "name": "web",
                 "host": "github", "role": "primary", "default_branch": "main",
                 "connection_id": "ghc_1"}]
    repo = repo_browse.locate(Rows(), None, "p1")()
    body = repo_browse.described(repo, {"x": 1})
    assert body["credential_kind"] == "build"
    assert "GIT_SECRET" not in str(body) and "nowhere" not in str(body)
    local = repo_browse.described(GitRepo(fixture_repo["bare"], label="local"), {})
    assert "credential_kind" not in local


def test_locating_a_github_repository_fetches_nothing_until_it_is_opened(monkeypatch, tmp_path):
    """Major 2: the transaction phase (locate) never touches the network."""
    from boss_engine.services import local_repo

    monkeypatch.setattr(local_repo, "root", lambda settings=None: tmp_path)
    fetches = []
    monkeypatch.setattr(repo_browse, "github_mirror_access",
                        lambda *a: ("file:///nowhere.git", {}, "https://api.github.com",
                                    "connection"))
    monkeypatch.setattr(repo_browse, "fetch_mirror",
                        lambda *a: fetches.append(a) or (False, "network", "Could not resolve"))

    class Rows(_Bindings):
        rows = [{"id": "b-gh", "full_name": "acme/web", "owner": "acme", "name": "web",
                 "host": "github", "role": "primary", "default_branch": "main",
                 "connection_id": "ghc_1"}]
    opener = repo_browse.locate(Rows(), None, "p1")
    assert fetches == []
    with pytest.raises(RepoBrowseError) as never_verified:
        opener()
    assert len(fetches) == 1
    assert never_verified.value.status == 503            # a network failure, no verified copy
    with pytest.raises(RepoBrowseError):
        repo_browse.locate(Rows(), None, "p1")()         # within the backoff: no second fetch
    assert len(fetches) == 1


def test_each_binding_has_its_own_mirror_keyed_by_host_and_connection(tmp_path, monkeypatch):
    from boss_engine.services import local_repo

    monkeypatch.setattr(local_repo, "root", lambda settings=None: tmp_path)
    a = repo_browse.browse_mirror_path(None, "https://api.github.com", "ghc_a", "b1")
    b = repo_browse.browse_mirror_path(None, "https://api.github.com", "ghc_b", "b2")
    ghes = repo_browse.browse_mirror_path(None, "https://ghes.example.com/api/v3", "ghc_a", "b1")
    assert len({a, b, ghes, local_repo.mirror_path("acme", "web")}) == 4
    assert "ghes.example.com" in str(ghes)


@pytest.mark.parametrize("said,kind", [
    ("fatal: Authentication failed for 'https://github.com/a/b/'", "auth"),
    ("The requested URL returned error: 403", "auth"),
    ("remote: Repository not found.", "not_found"),
    ("fatal: '/x.git' does not appear to be a git repository", "not_found"),
    ("Could not resolve host: github.com", "network"),
    ("git fetch took longer than 45s", "network"),
    ("something nobody has seen", "unknown"),
])
def test_a_fetch_failure_is_classified_and_only_the_network_may_serve_stale(said, kind):
    assert repo_browse.classify_fetch_error(said) == kind


def test_a_held_mirror_lock_is_shared_with_builds(tmp_path):
    """Major 2: the read path and a build's refresh (ensure_mirror) take the same lock."""
    from boss_engine.services import local_repo

    path = tmp_path / "m.git"
    with local_repo.mirror_lock(path, wait=0) as held:
        assert held
        with local_repo.mirror_lock(path, wait=0.2) as again:
            assert again is False
        with pytest.raises(local_repo.LocalRepoError):
            local_repo.ensure_mirror("acme", "web", "file:///nowhere.git", path=path, timeout=1)
    with local_repo.mirror_lock(path, wait=0) as free:
        assert free


def test_a_backtracking_pattern_spends_the_time_budget_not_the_worker(tmp_path):
    """Major 3: `(x+x+)+y` against a long line stops at the budget."""
    (tmp_path / "a.txt").write_text("x" * 5000 + "\n")
    snap = repo_browse.WorkTreeSnapshot(str(tmp_path))
    started = time.monotonic()
    hits, truncated, stopped = repo_browse.search(
        snap, repo_browse.compile_pattern(r"(x+x+)+y"), time_budget=0.5)
    assert time.monotonic() - started < 6
    assert hits == [] and truncated is True and stopped == "time_budget"
    with pytest.raises(RepoBrowseError) as bad:
        repo_browse.compile_pattern("(")
    assert bad.value.error == "bad_pattern"
    with pytest.raises(RepoBrowseError):
        repo_browse.compile_pattern("x" * 301)


def test_a_search_reads_at_most_its_byte_budget(tmp_path):
    for i in range(5):
        (tmp_path / f"f{i}.txt").write_text("needle\n" * 10)
    snap = repo_browse.WorkTreeSnapshot(str(tmp_path))
    hits, truncated, stopped = repo_browse.search(snap, repo_browse.compile_pattern("needle"),
                                                  limit=1000, byte_budget=150)
    assert truncated is True and stopped == "byte_budget" and len(hits) == 20


def test_compare_streams_the_diff_and_stops_git_at_the_cap(repo, fixture_repo, monkeypatch):
    out, cut = repo.capped(["log", "-p", "--all"], 40)
    assert cut is True and len(out) <= 40
    monkeypatch.setattr(repo_browse, "DIFF_CAP", 60)
    small = repo.compare(fixture_repo["first"], "feature")
    assert small["diff_truncated"] is True and len(small["diff"]) <= 60
    assert small["diff"] == "" or small["diff"].endswith("\n")       # whole lines only


def test_a_secret_is_masked_before_it_is_cut(tmp_path, monkeypatch):
    """Minor: a cut through a credential never shows the prefix the masker could not read."""
    token = "ghp_" + "Ab1" * 12
    (tmp_path / "a.txt").write_text("x" * 289 + " " + token + "\n")
    snap = repo_browse.WorkTreeSnapshot(str(tmp_path))
    hits, _, _ = repo_browse.search(snap, repo_browse.compile_pattern("x"))
    assert "ghp_" not in hits[0]["text"]
    body = "line one\n" + "y" * 20 + token + "\n"
    cut, was_cut = repo_browse._masked_head(body, 40)
    assert was_cut and "ghp_" not in cut and cut == "line one\n"


def test_the_tools_refuse_gits_own_directory(checkout):
    """Minor: read_code / list_source / search_code / git_history hold check_path's rule."""
    assert _tool("read_code", {"repo": "boss", "file": ".git/config"})["ok"] is False
    assert _tool("read_code", {"repo": "boss", "file": "lib/../.git/HEAD"})["ok"] is False
    assert _tool("list_source", {"repo": "boss", "path": ".git"})["ok"] is False
    assert _tool("search_code", {"repo": "boss", "pattern": "x", "path": ".git"})["ok"] is False
    assert _tool("git_history", {"repo": "boss", "file": ".git/config"})["ok"] is False
    assert _tool("read_code", {"repo": "boss", "file": "/app.py"})["content"].startswith("one")
    assert _tool("read_code", {"repo": "boss", "file": "./app.py"})["content"].startswith("one")


def test_a_committed_symlink_into_git_is_never_read_or_listed(tmp_path):
    """Re-review minor: `foo -> .git/config` resolves into git's directory; refused like `.git`."""
    work = tmp_path / "w"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    (work / "a.txt").write_text("plain\n")
    os.symlink(".git/config", work / "foo")
    os.symlink(".git", work / "gitdir")
    snap = repo_browse.WorkTreeSnapshot(str(work))
    assert snap.read("foo") is None and snap.size("foo") is None
    assert snap.read("gitdir/config") is None and not snap.is_dir("gitdir")
    assert [f["file"] for f in repo_browse.list_files(snap)[0]] == ["a.txt"]
    hits, _, _ = repo_browse.search(snap, repo_browse.compile_pattern("bare|core"))
    assert hits == []


def test_the_mirror_key_names_the_credential_that_fetched_it(tmp_path, monkeypatch):
    from boss_engine.services import local_repo

    monkeypatch.setattr(local_repo, "root", lambda settings=None: tmp_path)
    own = repo_browse.browse_mirror_path(None, "https://api.github.com", "ghc_a", "b1")
    install = repo_browse.browse_mirror_path(None, "https://api.github.com", "ghc_a", "b1",
                                             "install")
    assert own != install and "connection" in str(own) and "install" in str(install)


class _Orgs:
    def __init__(self, n):
        self.n = n

    @contextmanager
    def begin_nested(self):
        yield

    def execute(self, *a, **k):
        return type("R", (), {"scalar": lambda _s: self.n})()


def test_only_a_single_organisation_install_counts_as_single_tenant():
    assert repo_browse.single_org_install(_Orgs(1)) is True
    assert repo_browse.single_org_install(_Orgs(2)) is False
    assert repo_browse.single_org_install(_Orgs(0)) is False


def test_a_recursive_tree_lists_every_file_by_path_and_no_folders(repo, fixture_repo):
    """The Repo tab's file tree and Go to file read the whole tree in one call (BOSSAPP-1577)."""
    out = repo.tree("main", recursive=True)
    paths = [i["path"] for i in out["items"]]
    assert paths == sorted(paths)
    assert "lib/new.py" in paths and "app.py" in paths and "lib" not in paths
    assert all(i["type"] != "tree" for i in out["items"])
    under = repo.tree(fixture_repo["first"], "lib", recursive=True)
    assert [i["path"] for i in under["items"]] == ["lib/old.py"]
    # Without it, still one folder: the folder row, not its files.
    assert "lib" in [i["path"] for i in repo.tree("main")["items"]]


def test_a_recursive_tree_of_a_huge_repository_stops_at_its_byte_bound(repo, monkeypatch):
    """A monorepo's `ls-tree -r` is read up to TREE_BYTES and no further (git is stopped);
    the entry the bound split is dropped and the listing says it is cut (BOSSAPP-1577)."""
    whole = [i["path"] for i in repo.tree("main", recursive=True)["items"]]
    assert len(whole) >= 2
    monkeypatch.setattr(repo_browse, "TREE_BYTES", 70)
    out = repo.tree("main", recursive=True)
    assert out["truncated"] is True
    got = [i["path"] for i in out["items"]]
    assert got and len(got) < len(whole) and set(got) <= set(whole)


def test_blame_names_each_commits_parent_and_the_files_path_there(repo, fixture_repo):
    """W3b ↺: "the file before this commit" is the commit's parent at the file's path there —
    never the commit itself (which only repeats the same blame). A rename keeps the old name;
    the first commit has no parent."""
    first, second = fixture_repo["first"], fixture_repo["second"]
    out = repo.blame("main", "app.py")
    assert out["commits"][second]["previous_sha"] == first
    assert out["commits"][second]["previous_path"] == "app.py"
    assert out["commits"][first]["previous_sha"] is None
    renamed = repo.blame("main", "lib/new.py")
    # lib/new.py's one line was written in the first commit as lib/old.py (blame follows it).
    assert {ln["sha"] for ln in renamed["lines"]} == {first}
    before = repo.blame(first, "app.py")
    assert before["commits"][first].get("previous_sha") is None
