"""The Repo tab's walk gaps over HTTP (2026-12-07, GAPS.md R-8, R-9, R-14), on a real local repository.

R-8   /repo/commits carries each commit's size; /repo/links gives a commit INSIDE a change (its
      base..head range, neither its merge nor its head) that change's chip.
R-9   /repo/refs lists only the repositories the tab can open here.
R-14  /repo/pulls: per change its checks, the agents that built it, and when it opened.
"""
from __future__ import annotations

import json
import uuid

from sqlalchemy import text

from apps.api.tests.test_repo_browse_api import _as, client, project, repo_root, world  # noqa: F401 — fixtures


def test_commits_carry_their_size_and_a_commit_inside_a_change_its_chip(client, world, project, engine):  # noqa: F811
    p = project
    run_id = f"crun_{uuid.uuid4().hex[:10]}"
    with engine.begin() as db:
        db.execute(text(
            "INSERT INTO code_task_runs (id, project_id, title, status, phase, state) VALUES "
            "(:id, :p, 'Add d', 'completed', 'done', CAST(:st AS JSONB))"),
            {"id": run_id, "p": p["pid"], "st": json.dumps({"tests_passed": True})})
        db.execute(text(
            "INSERT INTO agent_turns (id, project_id, code_task_run_id, stage, role_key, direction) VALUES "
            "(:id, :p, :r, 'implement', 'software_engineer', 'completion')"),
            {"id": f"at_{uuid.uuid4().hex[:10]}", "p": p["pid"], "r": run_id})
        db.execute(text(
            "INSERT INTO local_change_sets (id, project_id, repository, number, branch, base_branch, "
            "title, state, base_sha, head_sha, run_id) VALUES (:id, :p, :r, 5, 'feature/x', 'main', "
            "'Add d', 'open', :b, :h, :run)"),
            {"id": f"lcs-{uuid.uuid4().hex[:8]}", "p": p["pid"], "r": p["bound"]["full_name"],
             "b": p["one"], "h": p["three"], "run": run_id})
    with _as(world, "viewer"):
        history = client.get(f"{p['base']}/commits", params={"ref": "feature/x"})
        links = client.get(f"{p['base']}/links", params={"sha": [p["two"], p["one"]]})
        pulls = client.get(f"{p['base']}/pulls")
        refs = client.get(f"{p['base']}/refs")
    assert history.status_code == 200, history.text
    top = history.json()["items"][0]
    assert top["message"] == "third"
    assert (top["files"], top["additions"], top["deletions"]) == (1, 1, 0)
    # `two` is neither the change's head nor a merge: it is inside one..three, so it has the chip.
    assert links.status_code == 200, links.text
    body = links.json()
    assert body["commits"][p["two"]]["change"]["number"] == 5
    assert body["commits"][p["two"]]["run"]["id"] == run_id
    assert p["one"] not in body["commits"]
    assert pulls.status_code == 200, pulls.text
    facts = pulls.json()["changes"]["5"]
    assert facts["checks"]["state"] == "passing"
    assert [a["role_key"] for a in facts["agents"]] == ["software_engineer"]
    assert facts["created_at"] and facts["run"]["id"] == run_id
    assert [r["full_name"] for r in refs.json()["repositories"]] == [p["bound"]["full_name"]]


def test_a_repository_boss_cannot_locate_keeps_the_database_chips(client, world, project, engine, monkeypatch):  # noqa: F811
    """Review of #489: /links locates the repository in its own try; a failure there keeps the
    chips the database named (here the change's head) instead of refusing the whole answer."""
    from boss_engine.services import repo_browse

    p = project
    with engine.begin() as db:
        db.execute(text(
            "INSERT INTO local_change_sets (id, project_id, repository, number, branch, base_branch, "
            "title, state, base_sha, head_sha) VALUES (:id, :p, :r, 6, 'feature/y', 'main', "
            "'Add e', 'open', :b, :h)"),
            {"id": f"lcs-{uuid.uuid4().hex[:8]}", "p": p["pid"], "r": p["bound"]["full_name"],
             "b": p["one"], "h": p["three"]})

    def refuse(*_a, **_k):
        raise repo_browse.RepoBrowseError("Cannot open it here.", 403, "repo_unreadable")

    monkeypatch.setattr(repo_browse, "locate", refuse)
    with _as(world, "viewer"):
        links = client.get(f"{p['base']}/links", params={"sha": [p["three"], p["two"]]})
    assert links.status_code == 200, links.text
    assert links.json()["commits"][p["three"]]["change"]["number"] == 6


def test_pulls_need_repository_read(client, world, project):  # noqa: F811
    with _as(world, "no_repo"):
        assert client.get(f"{project['base']}/pulls").status_code == 403
