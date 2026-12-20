"""The e2e and benchmark GitHub fake deletes a file through the contents API, as GitHub does.

BOSS commits a build's removals file by file (software_factory.commit_change →
GitHubAdapter.delete_file: GET the blob sha, then DELETE /contents/<path>). The fake answered
GET and PUT only, so every build that removed a file (a stale package-lock.json) failed on a 404
from the fake: the T16 template A/B (BOSSAPP-1579) lost 2 of its 5 real builds to it, one in each
arm. Driven through the real adapter, so the fake keeps the real request shape.
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "e2e" / "gate"))
sys.path.insert(0, str(ROOT / "tests" / "e2e" / "stubs"))


def test_a_build_can_delete_a_file_and_the_branch_no_longer_has_it(tmp_path):
    from boss_engine.services import github_adapter
    from remote import LocalGitHub

    hub = LocalGitHub(tmp_path / "github").start()
    try:
        undo = hub.point_boss_at_me()
        try:
            hub.remotes.ensure("bench", "app")
            gh = github_adapter.GitHubAdapter(SimpleNamespace(), owner="bench", repo="app")
            gh.upsert_file("main", "package-lock.json", "{}", "add a lockfile")
            gh.upsert_file("main", "src/list.js", "export {}", "add code")
            assert gh.read_text_file("main", "package-lock.json") == "{}"

            sha = gh.delete_file("main", "package-lock.json", "remove the stale lockfile")
            assert sha, "the removal is a commit on the branch"
            assert gh.read_text_file("main", "package-lock.json") is None
            assert gh.read_text_file("main", "src/list.js") == "export {}"
            # A path the branch does not have is already deleted: no commit, no error.
            assert gh.delete_file("main", "package-lock.json", "again") is None
        finally:
            undo()
    finally:
        hub.stop()
