"""WHERE A COMMIT OR BRANCH CAME FROM, AND HOW TO GET THE REPOSITORY (BOSSAPP-1577, T14).

The Repo tab's chips and Clone, read from what BOSS already records:

  links(...)   per commit sha and per branch: the change it belongs to (a change set by merged
               or head sha, or by branch) and the BOSS build that made it (the change's run, or
               the run a `boss/code/<run_id>` branch names)
  about(...)   how to clone the repository, and the project's own part of it (the "This app ·
               Whole repo" scope the Repo & knowledge tab already has, project_scope.of)

`links_from` is pure, so its rules are tested without a database; the readers only fetch rows.
Provider-neutral: a host without change sets simply has none to name.
"""
from __future__ import annotations

import re
import shlex
from typing import Any, Callable, Iterable, Mapping, Optional
from urllib.parse import urlsplit, urlunsplit

from sqlalchemy import text

_BUILD_BRANCH = re.compile(r"^boss/code/([A-Za-z0-9_-]+)$")
_SHA = re.compile(r"^[0-9a-f]{7,40}$")
MAX_KEYS = 100


def _change(project_id: str, row: Mapping[str, Any]) -> dict[str, Any]:
    n = int(row["number"])
    return {"source": "local", "number": n, "state": str(row.get("state") or "open"),
            "title": str(row.get("title") or ""), "href": f"/changes/{project_id}/{n}",
            "pr_url": row.get("github_pr_url") or None}


def _run(project_id: str, row: Mapping[str, Any]) -> dict[str, Any]:
    rid = str(row["id"])
    return {"id": rid, "title": str(row.get("title") or ""), "status": str(row.get("status") or ""),
            "href": f"/?project_id={project_id}&area=project&drawer=build:{rid}"}


# ── a BOSS build that opened a pull request (code_task_runs): its PR, branch, head and merge ──

_LOCAL_PR = re.compile(r"://boss-local/")


def _fctx(row: Mapping[str, Any]) -> dict[str, Any]:
    v = row.get("finalize_ctx")
    if isinstance(v, str):
        import json

        try:
            v = json.loads(v)
        except ValueError:
            v = None
    return dict(v) if isinstance(v, Mapping) else {}


def build_branch(row: Mapping[str, Any]) -> str:
    """The branch a build's code is on: its recorded work branch, else the lineage's one
    (`boss/code/<root run>`, code_task_service.work_branch_for)."""
    f = _fctx(row)
    return str(f.get("work_branch") or f"boss/code/{f.get('root_run_id') or row.get('id')}")


def pr_build(row: Mapping[str, Any], decision: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    """One code_task_runs row (+ its merge decision) as the facts a PR row and a commit chip
    need: number, its root run, branch and base, the head it pushed, the merge on record and the
    PR's state (pr_merge.state: merged only on a real merge; an approval alone is still open)."""
    from . import pr_merge
    from .project_experience.common import pr_number

    f = _fctx(row)
    merge = f.get(pr_merge.RECORD_KEY) if isinstance(f.get(pr_merge.RECORD_KEY), Mapping) else {}
    spec = row.get("spec") if isinstance(row.get("spec"), Mapping) else {}
    state = pr_merge.state({**dict(row), "finalize_ctx": f}, decision) or pr_merge.OPEN
    url = str(row.get("pull_request_url") or "")
    return {
        "id": str(row["id"]), "title": str(row.get("title") or ""), "status": str(row.get("status") or ""),
        "created_at": row.get("created_at"), "pull_request_url": url or None,
        "number": row.get("pull_request_number") or pr_number(url),
        "root": str(f.get("root_run_id") or row["id"]), "workflow_run_id": f.get("workflow_run_id") or None,
        "branch": build_branch({**dict(row), "finalize_ctx": f}),
        "base_branch": str(row.get("base_branch") or spec.get("base_branch") or "") or None,
        "head_sha": str(f.get("final_head_sha") or "").lower() or None,
        "merged_sha": (pr_merge.recorded_sha({"finalize_ctx": f}, decision) or "").lower() or None,
        "merged_head_sha": str(merge.get("merged_head_sha") or "").lower() or None,
        "state": "closed" if state == pr_merge.CLOSED else "merged" if state == pr_merge.MERGED else "open",
        "local": bool(_LOCAL_PR.search(url)),
    }


def pr_href(project_id: str, build: Mapping[str, Any]) -> str:
    """Where a build's PR opens in the console: a local change set's page, or the GitHub PR's
    change page (/changes/github/<owner>/<name>/<n>, as lib/change-review githubChangePath)."""
    from urllib.parse import quote

    n = int(build["number"])
    m = _PR_URL.search(str(build.get("pull_request_url") or ""))
    if build.get("local") or not m:
        return f"/changes/{project_id}/{n}"
    owner, _, name = m.group(1).partition("/")
    return f"/changes/github/{quote(owner, safe='')}/{quote(name, safe='')}/{n}"


def _pr_change(project_id: str, build: Mapping[str, Any]) -> dict[str, Any]:
    local = bool(build.get("local"))
    return {"source": "local" if local else "github", "number": int(build["number"]),
            "state": str(build.get("state") or "open"), "title": str(build.get("title") or ""),
            "href": pr_href(project_id, build), "pr_url": None if local else build.get("pull_request_url")}


def links_from(project_id: str, changes: Iterable[Mapping[str, Any]], runs: Iterable[Mapping[str, Any]],
               shas: Iterable[str], branches: Iterable[str],
               builds: Iterable[Mapping[str, Any]] = ()) -> dict[str, Any]:
    """{commits: {sha: {change, run}}, branches: {name: {change, run}}}; only keys with a link.

    A commit belongs to the change it was merged as, else the change whose head it is (a short
    sha matches as a prefix). A branch belongs to its newest change, an open one first. The build
    is the change's run, else the run a `boss/code/<run_id>` branch names.

    A BOSS BUILD'S PULL REQUEST TOO (walk R-8): a commit with no change set that is a build's
    merge or the head it pushed carries that PR and that build; a `boss/code/<run>` branch with
    no change set carries the PR its lineage opened (`builds`: pr_build rows, newest first)."""
    by_run = {str(r["id"]): r for r in runs}
    prs = [b for b in builds if b.get("number")]
    order = sorted(changes, key=lambda r: (str(r.get("state")) != "open", -int(r["number"])))

    def run_for(change: Optional[Mapping[str, Any]], branch: Optional[str]) -> Optional[dict[str, Any]]:
        rid = (change or {}).get("run_id")
        if not rid and branch:
            m = _BUILD_BRANCH.match(branch)
            rid = m.group(1) if m else None
        row = by_run.get(str(rid)) if rid else None
        return _run(project_id, row) if row else None

    commits: dict[str, Any] = {}
    for sha in shas:
        s = str(sha).lower()
        hit = (next((r for r in order if str(r.get("merged_sha") or "").lower().startswith(s)), None)
               or next((r for r in order if str(r.get("head_sha") or "").lower().startswith(s)), None))
        if hit is not None:
            commits[sha] = {"change": _change(project_id, hit), "run": run_for(hit, str(hit.get("branch") or ""))}
            continue
        b = (next((b for b in prs if any(str(b.get(k) or "").startswith(s) for k in ("merged_sha", "merged_head_sha"))), None)
             or next((b for b in prs if str(b.get("head_sha") or "").startswith(s)), None))
        if b is not None:
            commits[sha] = {"change": _pr_change(project_id, b), "run": _run(project_id, b)}
    out: dict[str, Any] = {}
    for name in branches:
        hit = next((r for r in order if r.get("branch") == name), None)
        run = run_for(hit, name)
        change = _change(project_id, hit) if hit is not None else None
        if change is None:
            b = next((b for b in prs if b.get("branch") == name), None)
            if b is not None:
                change, run = _pr_change(project_id, b), run or _run(project_id, b)
        if change is not None or run is not None:
            out[name] = {"change": change, "run": run}
    return {"commits": commits, "branches": out}


def clean_keys(values: Iterable[Any], kind: str) -> list[str]:
    """At most MAX_KEYS shas or branch names, each one a name (never an expression)."""
    from .repo_browse import RepoBrowseError, check_ref

    out: list[str] = []
    for v in values:
        s = str(v or "").strip()
        if not s:
            continue
        if kind == "sha":
            if not _SHA.match(s.lower()):
                raise RepoBrowseError(f"{s[:60]!r} is not a commit sha.", 422, "bad_sha")
            out.append(s.lower())
        else:
            out.append(check_ref(s))
    if len(out) > MAX_KEYS:
        raise RepoBrowseError(f"Ask about at most {MAX_KEYS} at a time.", 422, "too_many")
    return out


def pr_builds(c: Any, project_id: str, repository: str, limit: int = 200) -> list[dict[str, Any]]:
    """The builds that opened a pull request in THIS repository, newest first, as pr_build rows
    (each with its merge decision's status and the merge BOSS's merge job recorded on it).
    Three queries, none of them over the network."""
    from . import pr_merge

    raw = [dict(r) for r in c.execute(text(
        "SELECT id, title, status, created_at, pull_request_url, pull_request_number, decision_id, "
        "finalize_ctx, spec->>'base_branch' AS base_branch FROM code_task_runs "
        "WHERE project_id = :p AND pull_request_url ILIKE :u ESCAPE '\\' "
        "ORDER BY created_at DESC LIMIT :n"),
        {"p": project_id, "u": f"%/{like_escape(repository)}/pull/%", "n": int(limit)}).mappings()]
    raw = [r for r in raw if pr_repository(r.get("pull_request_url")) == repository.lower()]
    ids = sorted({str(r["decision_id"]) for r in raw if r.get("decision_id")})
    decisions: dict[str, dict[str, Any]] = {}
    if ids:
        try:
            with c.begin_nested():
                decisions = {str(d["id"]): {"status": d["status"]} for d in c.execute(text(
                    "SELECT id, status FROM decisions WHERE project_id = :p AND id = ANY(:ids)"),
                    {"p": project_id, "ids": ids}).mappings()}
        except Exception:  # noqa: BLE001 — unread: no build is called closed or merged by it
            decisions = {}
        for d, sha in pr_merge.merged_shas(c, project_id, ids).items():
            decisions.setdefault(d, {})["merged_sha"] = sha
    return [pr_build(r, decisions.get(str(r.get("decision_id") or ""))) for r in raw]


def rows(c: Any, project_id: str, repository: str, branches: Iterable[str] = ()
         ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The readers: the project's change sets on this repository, and the builds they name."""
    changes = [dict(r) for r in c.execute(text(
        "SELECT number, state, title, branch, base_sha, head_sha, merged_sha, run_id, github_pr_url "
        "FROM local_change_sets WHERE project_id = :p AND repository = :r "
        "ORDER BY created_at DESC LIMIT 500"), {"p": project_id, "r": repository}).mappings()]
    ids = {str(r["run_id"]) for r in changes if r.get("run_id")}
    ids |= {m.group(1) for m in (_BUILD_BRANCH.match(b) for b in branches) if m}
    runs = [dict(r) for r in c.execute(text(
        "SELECT id, title, status FROM code_task_runs WHERE project_id = :p AND id = ANY(:ids)"),
        {"p": project_id, "ids": sorted(ids)}).mappings()] if ids else []
    return changes, runs


def links(c: Any, project_id: str, repository: str, shas: list[str], branches: list[str]) -> dict[str, Any]:
    changes, runs = rows(c, project_id, repository, branches)
    return links_from(project_id, changes, runs, shas, branches, pr_builds(c, project_id, repository))


#: How many of the newest change sets a commit is looked for inside (one rev-list each).
RANGE_CHANGES = 40


def range_links(project_id: str, changes: Iterable[Mapping[str, Any]], runs: Iterable[Mapping[str, Any]],
                shas: Iterable[str], rev_list: Callable[[str, str], list[str]]) -> dict[str, Any]:
    """EVERY COMMIT OF A CHANGE CARRIES ITS CHIP (walk R-8): a commit that is neither the change's
    merge nor its head (an earlier commit of the change, as a file's history lists it) belongs
    to the change whose base..head range holds it. `rev_list(base, head)` names the commits of
    one range; a range it cannot read is skipped. Only commits found come back."""
    want = [str(s).lower() for s in shas]
    if not want:
        return {}
    by_run = {str(r["id"]): r for r in runs}
    order = sorted(changes, key=lambda r: (str(r.get("state")) != "open", -int(r["number"])))
    out: dict[str, Any] = {}
    for ch in order[:RANGE_CHANGES]:
        base, head = str(ch.get("base_sha") or "").lower(), str(ch.get("head_sha") or "").lower()
        if not (_SHA.match(base) and _SHA.match(head)) or base == head:
            continue
        try:
            inside = [x.lower() for x in rev_list(base, head)]
        except Exception:  # noqa: BLE001 — a range it cannot read (gone, never fetched)
            continue
        for s in want:
            if s not in out and any(x.startswith(s) for x in inside):
                rid = ch.get("run_id")
                run = by_run.get(str(rid)) if rid else None
                out[s] = {"change": _change(project_id, ch), "run": _run(project_id, run) if run else None}
        if len(out) == len(want):
            break
    return out


# ── the Pull requests list's facts (walk R-14, W3d ②): checks, agents, age ───────────────────

_RUNNING = ("running", "repairing", "queued", "waiting_for_github", "waiting_on_environment")


def checks_of(status: Any, tests: Optional[str]) -> dict[str, str]:
    """One PR's checks, in a word (running · passing · failing · none) and a sentence, by the one
    test outcome every surface shows (test_evidence.tests_state)."""
    st = str(status or "")
    if st in _RUNNING:
        return {"state": "running", "words": "Checks running"}
    if tests == "passed":
        return {"state": "passing", "words": "Checks pass"}
    if tests == "not_caused":
        return {"state": "passing", "words": "Checks pass · the failures were there before"}
    if tests == "failed":
        return {"state": "failing", "words": "Checks failing"}
    if st in ("failed", "blocked"):
        return {"state": "failing", "words": "Its build failed"}
    return {"state": "none", "words": "No checks recorded"}


def _iso(v: Any) -> Optional[str]:
    return v.isoformat() if hasattr(v, "isoformat") else (str(v) if v else None)


def faces_from(lineage: Mapping[str, Iterable[str]], workflow_of: Mapping[str, Optional[str]],
               worked: Iterable[Mapping[str, Any]], steps: Mapping[str, list[dict[str, Any]]],
               face_of: Callable[[str], Optional[dict[str, Any]]]) -> dict[str, list[dict[str, Any]]]:
    """THE AGENTS THAT BUILT IT (walk R-14), per build id, by one fallback chain over what BOSS
    records — never a guess:

      1. who worked on the build's LINEAGE (a PR's newest build is often a retry or a finalize;
         the coding was signed on the root run or an earlier attempt): agent turns and signed
         acts (`worked` rows: {run, workflow, role_key, first}) on any run of the lineage, or on
         its workflow run; oldest first, each agent once;
      2. else the agents on its workflow run's steps (`steps`: runs.step_agents_of, by workflow);
      3. else none."""
    rows = list(worked)
    out: dict[str, list[dict[str, Any]]] = {}
    for bid, members in lineage.items():
        runs = {str(m) for m in members} | {str(bid)}
        wf = workflow_of.get(bid)
        mine = [r for r in rows if (r.get("run") and str(r["run"]) in runs) or (wf and r.get("workflow") == wf)]
        mine.sort(key=lambda r: (r.get("first") is None, str(r.get("first") or "")))
        seen: set[str] = set()
        faces: list[dict[str, Any]] = []
        for r in mine:
            key = str(r.get("role_key") or "").strip().lower()
            if key and key not in seen:
                f = face_of(key)
                if f:
                    seen.add(key)
                    faces.append(f)
        if not faces and wf:
            for f in steps.get(wf, []):
                key = str((f or {}).get("role_key") or "").strip().lower()
                if key and key not in seen:
                    seen.add(key)
                    faces.append(f)
        if faces:
            out[str(bid)] = faces
    return out


def pulls_from(project_id: str, repository: str, changes: Iterable[Mapping[str, Any]],
               prs: Iterable[Mapping[str, Any]], builds: Mapping[str, Mapping[str, Any]],
               faces: Mapping[str, list[dict[str, Any]]]) -> dict[str, Any]:
    """THE PULL REQUESTS LIST, ONE FAST READ (walk N-1): `items`, the rows themselves (change sets
    and the PRs BOSS builds opened: number, title, state, branch → base, href, opened), and the
    facts per row — {changes: {number: facts}, prs: {number: facts}}, a change set's by its number,
    a GitHub PR's by its PR number; facts = {created_at, checks, agents, run}. Everything comes
    from BOSS's own records; a provider's live view only enriches it, never gates it.

    A PR's facts are its NEWEST build's (checks, run); it opened when its OLDEST build did; it is
    merged when any of its builds' merges is on record (pr_merge), else its newest build's state."""
    from urllib.parse import quote

    def facts(created: Any, rid: Optional[str]) -> dict[str, Any]:
        b = builds.get(str(rid)) if rid else None
        return {"created_at": _iso(created),
                "checks": checks_of(b.get("status"), b.get("tests")) if b
                else {"state": "none", "words": "No build recorded"},
                "agents": list(faces.get(str(rid), [])) if rid else [],
                "run": _run(project_id, b) if b else None}

    def s(v: Any) -> Optional[str]:
        return str(v) if v else None

    changes = list(changes)
    out_c = {str(int(ch["number"])): facts(ch.get("created_at"), ch.get("run_id")) for ch in changes}
    items: list[dict[str, Any]] = [{
        "source": "local", "number": int(ch["number"]), "title": str(ch.get("title") or "") or f"#{int(ch['number'])}",
        "state": str(ch.get("state") or "open"), "branch": s(ch.get("branch")), "base_branch": s(ch.get("base_branch")),
        "head_sha": s(ch.get("head_sha")), "href": f"/changes/{quote(project_id, safe='')}/{int(ch['number'])}",
        "created_at": _iso(ch.get("created_at")), "pr_url": s(ch.get("github_pr_url")),
        "run_id": s(ch.get("run_id")),
    } for ch in changes]
    # KEYED BY (repository, number): a PR number is only unique inside its repository, so a
    # build whose PR is in another repository never lends its facts to this one's #3.
    groups: dict[tuple[str, int], list[Mapping[str, Any]]] = {}
    for p in prs:   # newest first
        n, repo = p.get("number"), pr_repository(p.get("pull_request_url"))
        if not n or repo is None or repo != repository.lower():
            continue
        groups.setdefault((repo, int(n)), []).append(p)
    out_p: dict[str, Any] = {}
    for (_repo, n), group in groups.items():
        newest = group[0]
        opened = min((g.get("created_at") for g in group if g.get("created_at")), default=None)
        out_p[str(n)] = facts(opened, newest.get("id"))
        # A local repository's "PR" is its change set, already a row above.
        if _LOCAL_PR.search(str(newest.get("pull_request_url") or "")):
            continue
        state = "merged" if any(g.get("state") == "merged" for g in group) else str(newest.get("state") or "open")
        items.append({
            "source": "github", "number": n, "title": str(newest.get("title") or "") or f"#{n}", "state": state,
            "branch": s(newest.get("branch")), "base_branch": s(newest.get("base_branch")),
            "head_sha": s(newest.get("head_sha")), "href": pr_href(project_id, {**dict(newest), "number": n}),
            "created_at": _iso(opened), "pr_url": s(newest.get("pull_request_url")), "run_id": s(newest.get("id")),
        })
    items.sort(key=lambda i: (-int(i["number"]), i["source"]))
    return {"repository": repository, "items": items, "changes": out_c, "prs": out_p}


_PR_URL = re.compile(r"/([^/\s]+/[^/\s]+)/pull/(\d+)/?(?:[?#].*)?$")


def pr_repository(url: Any) -> Optional[str]:
    """The `owner/name` a pull request URL is in, lowercased, or None."""
    m = _PR_URL.search(str(url or ""))
    return m.group(1).lower() if m else None


def like_escape(value: str) -> str:
    """`value` as a literal inside a LIKE/ILIKE pattern (ESCAPE '\\'): `_` and `%` match only
    themselves."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


#: How many faceless builds read their workflow run's step agents (two queries each).
STEP_FACES_MAX = 20


def _quiet(c: Any, read: Callable[[], Any], default: Any) -> Any:
    """One optional read in its own savepoint: a table an install lacks costs that fact only."""
    try:
        with c.begin_nested():
            return read()
    except Exception:  # noqa: BLE001
        return default


def pulls(c: Any, project_id: str, repository: str) -> dict[str, Any]:
    """The readers for pulls_from: change sets, the builds that opened PRs in this repository
    (pr_builds), each build's test outcome, and the agents that built it (faces_from's chain:
    the lineage's turns and signed acts, else its workflow run's step agents). Batched: a fixed
    number of queries per page, plus at most STEP_FACES_MAX step reads."""
    import json

    from .project_experience.common import agents as roster_of, face
    from .test_evidence import tests_state

    changes = [dict(r) for r in c.execute(text(
        "SELECT number, title, state, branch, base_branch, head_sha, created_at, run_id, github_pr_url "
        "FROM local_change_sets WHERE project_id = :p AND repository = :r "
        "ORDER BY created_at DESC LIMIT 200"),
        {"p": project_id, "r": repository}).mappings()]
    prs = pr_builds(c, project_id, repository)
    ids = sorted({str(x["run_id"]) for x in changes if x.get("run_id")} | {str(p["id"]) for p in prs})
    builds: dict[str, dict[str, Any]] = {}
    faces: dict[str, list[dict[str, Any]]] = {}
    if ids:
        roots: dict[str, str] = {}
        workflow_of: dict[str, Optional[str]] = {}
        for r in c.execute(text(
                "SELECT id, title, status, state->'tests_passed' AS ok, state->'old_tests' AS old, "
                "COALESCE(finalize_ctx->>'root_run_id', id) AS root, finalize_ctx->>'workflow_run_id' AS wf "
                "FROM code_task_runs WHERE project_id = :p AND id = ANY(:ids)"),
                {"p": project_id, "ids": ids}).mappings():
            old = r["old"]
            if isinstance(old, str):
                try:
                    old = json.loads(old)
                except ValueError:
                    old = None
            tests = None
            if r["ok"] is not None:
                tests, _why = tests_state({"tests_passed": r["ok"], "old_tests": old or {}})
            builds[str(r["id"])] = {"id": r["id"], "title": r["title"], "status": r["status"],
                                    "tests": tests}
            roots[str(r["id"])] = str(r["root"] or r["id"])
            workflow_of[str(r["id"])] = r["wf"] or None
        # Every attempt of each build's lineage (they share its branch and its PR).
        members: dict[str, set[str]] = {}
        for r in _quiet(c, lambda: c.execute(text(
                "SELECT id, COALESCE(finalize_ctx->>'root_run_id', id) AS root FROM code_task_runs "
                "WHERE project_id = :p AND (id = ANY(:roots) OR finalize_ctx->>'root_run_id' = ANY(:roots)) "
                "LIMIT 2000"), {"p": project_id, "roots": sorted(set(roots.values())) or [""]}).mappings().all(), []):
            members.setdefault(str(r["root"]), set()).add(str(r["id"]))
        lineage = {b: members.get(roots.get(b, b), set()) | {b} for b in builds}
        # Never an empty array parameter (its type is unknown to the server): "" matches nothing.
        runs = sorted(set().union(*lineage.values())) if lineage else [""]
        wfs = sorted({w for w in workflow_of.values() if w}) or [""]
        worked: list[dict[str, Any]] = []
        worked += [{"run": r["b"], "workflow": None, "role_key": r["role_key"], "first": _iso(r["first"])}
                   for r in _quiet(c, lambda: c.execute(text(
                       "SELECT code_task_run_id AS b, role_key, min(created_at) AS first FROM agent_turns "
                       "WHERE code_task_run_id = ANY(:ids) AND role_key IS NOT NULL AND role_key <> '' "
                       "GROUP BY 1, 2"), {"ids": runs}).mappings().all(), [])]
        worked += [{"run": r["b"], "workflow": r["w"], "role_key": r["role_key"], "first": _iso(r["first"])}
                   for r in _quiet(c, lambda: c.execute(text(
                       "SELECT code_task_run_id AS b, workflow_run_id AS w, role_key, min(started_at) AS first "
                       "FROM agent_acts WHERE project_id = :p AND (code_task_run_id = ANY(:ids) "
                       "OR workflow_run_id = ANY(:wfs)) AND role_key IS NOT NULL AND role_key <> '' "
                       "GROUP BY 1, 2, 3"), {"p": project_id, "ids": runs, "wfs": wfs}).mappings().all(), [])]
        roster = roster_of(c, project_id)
        face_of = lambda k: face(roster, k)  # noqa: E731
        faces = faces_from(lineage, workflow_of, worked, {}, face_of)
        # The last link of the chain: the workflow run's step agents, for builds still faceless.
        need = sorted({w for b, w in workflow_of.items() if w and b not in faces})[:STEP_FACES_MAX]
        if need:
            from .project_experience.runs import step_agents_of

            steps: dict[str, list[dict[str, Any]]] = {}
            for w in need:
                who = _quiet(c, lambda w=w: step_agents_of(c, project_id, w, roster), {})
                steps[w] = [v["agent"] for v in who.values() if isinstance(v, Mapping) and v.get("agent")]
            faces.update(faces_from({b: lineage[b] for b in builds if b not in faces}, workflow_of, [], steps, face_of))
    return pulls_from(project_id, repository, changes, prs, builds, faces)


def scope_words(scope: Mapping[str, Any], full_name: str) -> dict[str, Any]:
    """The project's own part of THIS repository: roots only when the scope is for it."""
    same = str(scope.get("repository") or "").lower() == full_name.lower()
    roots = [str(r) for r in (scope.get("roots") or [])] if same and scope.get("scoped") else []
    return {"scoped": bool(roots), "roots": roots, "label": ", ".join(f"{r}/" for r in roots) or None}


def no_credentials(url: str) -> str:
    """The URL without any `user:secret@` part: a clone URL a person copies never carries one
    (an `x-access-token@` remote, or a connection base someone stored with userinfo)."""
    parts = urlsplit(url)
    if "@" not in parts.netloc:
        return url
    return urlunsplit(parts._replace(netloc=parts.netloc.rsplit("@", 1)[1]))


def clone_words(url: str, branch: Optional[str]) -> dict[str, Any]:
    """The URL and the command a person pastes into a shell: each part quoted when it needs it
    (a branch is any git ref name, and `;`, `$` and `|` are legal in one)."""
    url = no_credentials(url)
    command = f"git clone {shlex.quote(url)}" + (f" --branch {shlex.quote(branch)}" if branch else "")
    return {"url": url, "branch": branch, "command": command}


def about(c: Any, project_id: str, binding: Mapping[str, Any]) -> dict[str, Any]:
    """Clone (URL, default branch, the command) and the app scope for one bound repository."""
    from . import local_repo, project_scope
    from ..identity import github_urls

    full = str(binding["full_name"])
    branch = binding.get("default_branch") or None
    if local_repo.is_local_owner(binding.get("owner")):
        from ..identity.authn_support import console_origin
        from .local_review import remote_path

        url = console_origin(c).rstrip("/") + remote_path(project_id, full, binding.get("role") in (None, "primary"))
        web = None
    else:
        # The host the binding's own connection names (a GHES connection is not github.com):
        # the base the change page's Clone uses (change_review), never the install's default.
        from .github_connections import api_base_for_repository

        owner, _, name = full.partition("/")
        api = api_base_for_repository(c, project_id, owner, name)
        url, web = github_urls.clone_url(full, api), no_credentials(github_urls.repo(full, api))
    try:
        scope = project_scope.of(c, project_id)
    except Exception:  # noqa: BLE001 — nothing recorded about the app: the whole repository
        scope = {}
    return {"clone": {**clone_words(url, branch), "web_url": web}, "scope": scope_words(scope, full)}
