"""The Repo tab's walk gaps (2026-12-07, GAPS.md R-8, R-9, R-14), held without a database.

R-8   every commit has its size (git's shortstat), and a commit INSIDE a change (not its merge, not
      its head: an earlier commit a file's history lists) carries that change's chip too.
R-9   the repositories the tab offers are the ones it can open here, once each: never another
      project's local repository, never one repository twice.
R-14  a pull request's facts: its checks in a word, the agents that built it, when it opened.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from boss_engine.services import repo_browse
from boss_engine.services import repo_provenance as rp


def test_shortstat_reads_files_and_lines():
    assert repo_browse.shortstat(" 3 files changed, 31 insertions(+), 4 deletions(-)") == \
        {"files": 3, "additions": 31, "deletions": 4}
    assert repo_browse.shortstat(" 1 file changed, 2 insertions(+)") == {"files": 1, "additions": 2, "deletions": 0}
    assert repo_browse.shortstat(" 1 file changed, 1 deletion(-)") == {"files": 1, "additions": 0, "deletions": 1}
    assert repo_browse.shortstat("") == {"files": 0, "additions": 0, "deletions": 0}


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
                          env={"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t",
                               "GIT_COMMITTER_EMAIL": "t@x", "HOME": str(cwd), "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin"}).stdout


def test_history_carries_each_commits_size(tmp_path):
    work = tmp_path / "w"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    (work / "a.txt").write_text("one\ntwo\n")
    (work / "b.txt").write_text("x\n")
    _git(work, "add", ".")
    _git(work, "commit", "-q", "-m", "first")
    (work / "a.txt").write_text("one\nTWO\nthree\n")
    _git(work, "commit", "-qam", "second")
    repo = repo_browse.GitRepo(work / ".git", label="t")
    items = repo.history("main")["items"]
    assert [i["message"] for i in items] == ["second", "first"]
    assert {k: items[0][k] for k in ("files", "additions", "deletions")} == {"files": 1, "additions": 2, "deletions": 1}
    assert {k: items[1][k] for k in ("files", "additions", "deletions")} == {"files": 2, "additions": 3, "deletions": 0}
    # A file's history says that file's part of each commit.
    only_b = repo.history("main", "b.txt")["items"]
    assert len(only_b) == 1 and only_b[0]["additions"] == 1 and only_b[0]["files"] == 1


def test_only_bindings_the_tab_can_open_are_offered_once_each():
    rows = [{"id": "rb_1", "full_name": "local_p1/gateway", "owner": "local_p1"},
            {"id": "rb_2", "full_name": "local_other/app", "owner": "local_other"},
            {"id": "rb_3", "full_name": "LOCAL_P1/gateway", "owner": "local_p1"},
            {"id": "rb_4", "full_name": "acme/web", "owner": "acme"}]
    assert [r["id"] for r in repo_browse.browsable(rows, "p1")] == ["rb_1", "rb_4"]
    assert [r["id"] for r in repo_browse.browsable(rows[:3], "p1")] == ["rb_1"]


CHANGES = [
    {"number": 2, "state": "merged", "title": "Rate limit", "branch": "boss/code/crun_a", "base_sha": "a" * 40,
     "head_sha": "c" * 40, "merged_sha": "d" * 40, "run_id": "crun_a", "github_pr_url": None},
    {"number": 3, "state": "open", "title": "Retry", "branch": "feat/x", "base_sha": "", "head_sha": "e" * 40,
     "merged_sha": None, "run_id": None, "github_pr_url": None},
]
RUNS = [{"id": "crun_a", "title": "Rate limit", "status": "completed"}]


def test_a_commit_inside_a_change_carries_its_chip():
    asked = []

    def rev_list(base, head):
        asked.append((base, head))
        return ["c" * 40, "b" * 40]

    got = rp.range_links("p1", CHANGES, RUNS, ["bbbbbbb", "9" * 40], rev_list)
    assert list(got) == ["bbbbbbb"]
    assert got["bbbbbbb"]["change"]["number"] == 2 and got["bbbbbbb"]["run"]["id"] == "crun_a"
    # Change #3 has no base: never read. Nothing asked: nothing read.
    assert asked == [("a" * 40, "c" * 40)]
    assert rp.range_links("p1", CHANGES, RUNS, [], rev_list) == {}


def test_a_range_git_cannot_read_is_skipped():
    def broken(base, head):
        raise RuntimeError("bad object")

    assert rp.range_links("p1", CHANGES, RUNS, ["b" * 40], broken) == {}


@pytest.mark.parametrize("status,tests,state", [
    ("running", None, "running"), ("repairing", "failed", "running"),
    ("completed", "passed", "passing"), ("completed", "not_caused", "passing"),
    ("completed", "failed", "failing"), ("failed", None, "failing"), ("completed", "unknown", "none"),
])
def test_checks_in_a_word(status, tests, state):
    assert rp.checks_of(status, tests)["state"] == state


def test_pull_facts_by_change_number_and_pr_number():
    from datetime import datetime, timezone

    at = datetime(2026, 12, 5, 10, tzinfo=timezone.utc)
    builds = {"crun_a": {"id": "crun_a", "title": "Rate limit", "status": "completed", "tests": "passed"},
              "crun_g": {"id": "crun_g", "title": "Web", "status": "running", "tests": None}}
    faces = {"crun_a": [{"name": "Forge", "role_key": "software_engineer"}]}
    got = rp.pulls_from("p1", "acme/web",
                        [{"number": 2, "created_at": at, "run_id": "crun_a"}, {"number": 4, "created_at": at, "run_id": None}],
                        [{"id": "crun_g", "number": 9, "created_at": at, "pull_request_url": "https://github.com/acme/web/pull/9"},
                         {"id": "crun_old", "number": 9, "created_at": at, "pull_request_url": "https://github.com/acme/web/pull/9"}],
                        builds, faces)
    assert got["changes"]["2"]["checks"]["state"] == "passing"
    assert got["changes"]["2"]["agents"] == [{"name": "Forge", "role_key": "software_engineer"}]
    assert got["changes"]["2"]["created_at"].startswith("2026-12-05T10:00")
    assert got["changes"]["2"]["run"]["href"].endswith("drawer=build:crun_a")
    assert got["changes"]["4"]["checks"] == {"state": "none", "words": "No build recorded"}
    # A PR's facts are its NEWEST build's (the list is newest first).
    assert got["prs"]["9"]["checks"]["state"] == "running" and got["prs"]["9"]["run"]["id"] == "crun_g"


def test_pr_facts_are_keyed_by_repository_and_number():
    """Review of #489: #9 in acme/web-old never lends its facts to #9 in acme/web."""
    from datetime import datetime, timezone

    at = datetime(2026, 12, 5, 10, tzinfo=timezone.utc)
    builds = {"crun_other": {"id": "crun_other", "title": "Old", "status": "failed", "tests": "failed"},
              "crun_mine": {"id": "crun_mine", "title": "Web", "status": "completed", "tests": "passed"}}
    got = rp.pulls_from("p1", "acme/web", [], [
        {"id": "crun_other", "number": 9, "created_at": at, "pull_request_url": "https://github.com/acme/web-old/pull/9"},
        {"id": "crun_mine", "number": 9, "created_at": at, "pull_request_url": "https://github.com/ACME/web/pull/9"}],
        builds, {})
    assert got["prs"]["9"]["run"]["id"] == "crun_mine"
    assert rp.pr_repository("https://ghes.example.com/acme/web/pull/12?x=1") == "acme/web"
    assert rp.pr_repository("https://github.com/acme/web/issues/12") is None


def test_a_repository_name_is_literal_in_the_pull_url_pattern():
    assert rp.like_escape("acme/my_app%") == "acme/my\\_app\\%"
    assert rp.like_escape("a\\b") == "a\\\\b"


def test_the_same_name_on_two_hosts_is_two_repositories():
    rows = [{"id": "rb_1", "full_name": "acme/web", "owner": "acme", "host": "github"},
            {"id": "rb_2", "full_name": "acme/web", "owner": "acme", "host": "ghes.example.com"},
            {"id": "rb_3", "full_name": "ACME/web", "owner": "acme", "host": "github"}]
    assert [r["id"] for r in repo_browse.browsable(rows, "p1")] == ["rb_1", "rb_2"]
