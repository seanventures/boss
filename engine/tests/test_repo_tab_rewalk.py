"""The Repo tab's re-walk gaps (2026-12-08: N-1, R-8, R-14), held without a database.

N-1   /repo/pulls answers the list's ROWS itself (change sets and the PRs BOSS builds opened, with
      title, state, branch → base, href and when it opened), so the list never waits on a
      provider read per PR.
R-8   a commit that is a BOSS build's merge or the head it pushed, and its `boss/code/<run>`
      branch, carry the build's PR and its build chip even with no change set.
R-14  a PR's agents come from the build's whole lineage (turns and signed acts on any attempt,
      or on its workflow run), else the workflow run's step agents: never an empty list when
      BOSS recorded who worked on it.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any

from boss_engine.services import repo_provenance as rp

P = "p1"
REPO = "acme/helpdesk"
URL1 = f"https://github.com/{REPO}/pull/1"
AT = datetime(2026, 12, 5, 10, tzinfo=timezone.utc)
LATER = datetime(2026, 12, 6, 10, tzinfo=timezone.utc)


def _row(rid: str, **kw: Any) -> dict[str, Any]:
    base = {"id": rid, "title": "Route new tickets to a queue", "status": "completed", "created_at": AT,
            "pull_request_url": URL1, "pull_request_number": 1, "decision_id": None, "finalize_ctx": {},
            "base_branch": "main"}
    return {**base, **kw}


# ── pr_build: one build's PR facts, state only from a real merge ──────────────────────────────

def test_a_build_is_merged_only_on_a_recorded_merge():
    merged = rp.pr_build(_row("crun_b", finalize_ctx={"root_run_id": "crun_a", "final_head_sha": "AB" * 20,
                                                       "merge": {"sha": "fa64985" + "0" * 33}}))
    assert merged["state"] == "merged" and merged["merged_sha"].startswith("fa64985")
    assert merged["branch"] == "boss/code/crun_a" and merged["root"] == "crun_a"
    assert merged["head_sha"] == "ab" * 20 and merged["number"] == 1 and not merged["local"]
    # An approval is not a merge (pr_merge): still open. A rejected merge question: closed.
    assert rp.pr_build(_row("crun_c"), {"status": "approved"})["state"] == "open"
    assert rp.pr_build(_row("crun_c"), {"status": "rejected"})["state"] == "closed"
    # BOSS's merge job's sha on the decision is a merge too.
    assert rp.pr_build(_row("crun_c"), {"status": "approved", "merged_sha": "9" * 40})["state"] == "merged"
    # A recorded work branch wins over the lineage's name; a JSON-string finalize_ctx reads.
    assert rp.pr_build(_row("crun_d", finalize_ctx=json.dumps({"work_branch": "feat/x"})))["branch"] == "feat/x"


def test_a_prs_href_is_its_change_page():
    gh = rp.pr_build(_row("crun_a"))
    assert rp.pr_href(P, gh) == "/changes/github/acme/helpdesk/1"
    local = rp.pr_build(_row("crun_l", pull_request_url="http://boss-local/local_p1/helpdesk/pull/4",
                             pull_request_number=4))
    assert local["local"] and rp.pr_href(P, local) == "/changes/p1/4"


# ── R-8: a build's head or merge commit, and its branch, carry its PR and build ──────────────

MERGE = "fa64985" + "1" * 33
HEAD = "c0ffee0" + "2" * 33
BUILDS = [rp.pr_build(_row("crun_b", created_at=LATER,
                           finalize_ctx={"root_run_id": "crun_a", "final_head_sha": HEAD, "merge": {"sha": MERGE}})),
          rp.pr_build(_row("crun_a"))]


def test_a_builds_merge_and_head_commits_carry_its_pr_and_build():
    out = rp.links_from(P, [], [], ["fa64985", HEAD, "d" * 40], [], BUILDS)
    assert set(out["commits"]) == {"fa64985", HEAD}
    chip = out["commits"]["fa64985"]
    assert chip["change"] == {"source": "github", "number": 1, "state": "merged", "title": "Route new tickets to a queue",
                              "href": "/changes/github/acme/helpdesk/1", "pr_url": URL1}
    assert chip["run"]["id"] == "crun_b" and chip["run"]["href"].endswith("drawer=build:crun_b")
    assert out["commits"][HEAD]["change"]["number"] == 1


def test_a_build_branch_carries_its_lineages_pr():
    runs = [{"id": "crun_a", "title": "Route new tickets to a queue", "status": "completed"}]
    out = rp.links_from(P, [], runs, [], ["boss/code/crun_a", "feat/other"], BUILDS)
    assert list(out["branches"]) == ["boss/code/crun_a"]
    got = out["branches"]["boss/code/crun_a"]
    # The branch names the root run (its build chip); the PR is the lineage's.
    assert got["run"]["id"] == "crun_a" and got["change"]["number"] == 1 and got["change"]["state"] == "merged"


def test_a_change_set_still_wins_over_a_build():
    change = {"number": 7, "state": "open", "title": "Local", "branch": "boss/code/crun_a", "head_sha": HEAD,
              "merged_sha": None, "run_id": None, "github_pr_url": None}
    out = rp.links_from(P, [change], [], [HEAD], ["boss/code/crun_a"], BUILDS)
    assert out["commits"][HEAD]["change"]["number"] == 7
    assert out["branches"]["boss/code/crun_a"]["change"]["number"] == 7
    # No builds given: the old answer, unchanged.
    assert rp.links_from(P, [], [], ["fa64985"], []) == {"commits": {}, "branches": {}}


# ── N-1: the list's rows come from /repo/pulls itself ─────────────────────────────────────────

def test_pulls_answers_the_rows_themselves():
    changes = [{"number": 3, "title": "Rate limit", "state": "open", "branch": "feat/rate", "base_branch": "main",
                "head_sha": "e" * 40, "created_at": AT, "run_id": None, "github_pr_url": None}]
    builds = {"crun_b": {"id": "crun_b", "title": "Route", "status": "completed", "tests": "passed"}}
    local_build = rp.pr_build(_row("crun_l", pull_request_url="http://boss-local/local_p1/helpdesk/pull/3",
                                   pull_request_number=3))
    got = rp.pulls_from(P, REPO, changes, BUILDS, builds, {})
    assert [(i["source"], i["number"], i["state"]) for i in got["items"]] == [("local", 3, "open"), ("github", 1, "merged")]
    gh = got["items"][1]
    assert gh["href"] == "/changes/github/acme/helpdesk/1" and gh["branch"] == "boss/code/crun_a"
    assert gh["base_branch"] == "main" and gh["pr_url"] == URL1 and gh["run_id"] == "crun_b"
    # It opened when its OLDEST build did; its facts are its NEWEST build's.
    assert gh["created_at"].startswith("2026-12-05") and got["prs"]["1"]["created_at"].startswith("2026-12-05")
    assert got["prs"]["1"]["run"]["id"] == "crun_b" and got["prs"]["1"]["checks"]["state"] == "passing"
    assert got["items"][0]["href"] == "/changes/p1/3" and got["items"][0]["branch"] == "feat/rate"
    # A local repository's "PR" is its change set: one row, never two.
    local = rp.pulls_from(P, "local_p1/helpdesk", changes, [local_build], {}, {})
    assert [i["source"] for i in local["items"]] == ["local"] and "3" in local["prs"]


# ── R-14: the agents, by a fallback chain over the build's lineage ────────────────────────────

def _face(k: str) -> dict[str, Any]:
    return {"name": k.title(), "role_key": k}


def test_agents_come_from_the_whole_lineage_then_acts_then_steps():
    lineage = {"crun_b": {"crun_a", "crun_b"}, "crun_x": {"crun_x"}, "crun_y": {"crun_y"}, "crun_z": {"crun_z"}}
    workflow_of = {"crun_b": None, "crun_x": "wr_1", "crun_y": "wr_2", "crun_z": None}
    worked = [
        # The newest build (a finalize) took no turns; its root run did.
        {"run": "crun_a", "workflow": None, "role_key": "software_engineer", "first": "2026-12-05T10:00:00"},
        {"run": "crun_a", "workflow": None, "role_key": "adversarial_reviewer", "first": "2026-12-05T11:00:00"},
        {"run": "crun_b", "workflow": None, "role_key": "Software_Engineer", "first": "2026-12-05T12:00:00"},
        # A signed act on the build's workflow run.
        {"run": None, "workflow": "wr_1", "role_key": "engineering_captain", "first": None},
    ]
    steps = {"wr_2": [_face("qa_engineer"), _face("qa_engineer")], "wr_1": [_face("never_used")]}
    got = rp.faces_from(lineage, workflow_of, worked, steps, _face)
    assert [f["role_key"] for f in got["crun_b"]] == ["software_engineer", "adversarial_reviewer"]
    assert [f["role_key"] for f in got["crun_x"]] == ["engineering_captain"]
    assert [f["role_key"] for f in got["crun_y"]] == ["qa_engineer"]
    assert "crun_z" not in got


# ── the readers, against a fake connection: the chain is wired from real columns ─────────────

class _Result:
    def __init__(self, rows: list[dict[str, Any]]):
        self._rows = rows

    def mappings(self) -> "_Result":
        return self

    def all(self) -> list[dict[str, Any]]:
        return list(self._rows)

    def __iter__(self):
        return iter(self._rows)

    def scalar(self) -> Any:
        return next(iter(self._rows[0].values())) if self._rows else None


class _Nested:
    def __enter__(self) -> "_Nested":
        return self

    def __exit__(self, *exc: Any) -> bool:
        return False


class FakeConnection:
    """Answers each reader by the table it reads; records what it was asked."""

    def __init__(self, tables: dict[str, list[dict[str, Any]]]):
        self.tables, self.asked = tables, []

    def begin_nested(self) -> _Nested:
        return _Nested()

    def execute(self, sql: Any, params: dict[str, Any] | None = None) -> _Result:
        q = " ".join(str(sql).split())
        self.asked.append((q, params or {}))
        for key, rows in self.tables.items():
            if re.search(key, q):
                return _Result(rows)
        return _Result([])


def test_pulls_reads_agents_from_the_lineage_and_the_workflow_steps(monkeypatch):
    from boss_engine.services.project_experience import runs as px_runs

    fctx = {"root_run_id": "crun_a", "final_head_sha": HEAD, "merge": {"sha": MERGE}}
    conn = FakeConnection({
        r"FROM local_change_sets": [],
        r"FROM code_task_runs WHERE project_id = :p AND pull_request_url ILIKE": [
            _row("crun_b", created_at=LATER, finalize_ctx=fctx),
            _row("crun_w", pull_request_url=f"https://github.com/{REPO}/pull/2", pull_request_number=2,
                 finalize_ctx={"workflow_run_id": "wr_9"}, status="running")],
        r"AS ok, state->'old_tests' AS old": [
            {"id": "crun_b", "title": "Route", "status": "completed", "ok": True, "old": None, "root": "crun_a", "wf": None},
            {"id": "crun_w", "title": "Web", "status": "running", "ok": None, "old": None, "root": "crun_w", "wf": "wr_9"}],
        r"id = ANY\(:roots\) OR finalize_ctx->>'root_run_id' = ANY\(:roots\)": [
            {"id": "crun_a", "root": "crun_a"}, {"id": "crun_b", "root": "crun_a"}, {"id": "crun_w", "root": "crun_w"}],
        r"FROM agent_turns": [{"b": "crun_a", "role_key": "software_engineer", "first": AT}],
        r"FROM agent_acts": [],
        r"FROM roles": [{"role_key": "software_engineer", "display_name": "Software engineer",
                         "spec": {"persona": {"callsign": "Forge"}}, "agent_id": "ag_1", "lifecycle": "active"}],
    })
    monkeypatch.setattr(px_runs, "step_agents_of",
                        lambda c, p, w, roster=None: {"s1": {"agent": {"name": "Helm", "role_key": "engineering_captain"}}}
                        if w == "wr_9" else {})
    got = rp.pulls(conn, P, REPO)
    assert [(i["number"], i["state"]) for i in got["items"]] == [(2, "open"), (1, "merged")]
    assert [a["name"] for a in got["prs"]["1"]["agents"]] == ["Forge"]
    assert [a["name"] for a in got["prs"]["2"]["agents"]] == ["Helm"]
    assert got["prs"]["2"]["checks"]["state"] == "running"
    # The turns were read over the whole lineage (the root run and the attempt).
    turns = next(p for q, p in conn.asked if "FROM agent_turns" in q)
    assert set(turns["ids"]) >= {"crun_a", "crun_b"}
