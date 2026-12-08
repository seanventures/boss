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


def links_from(project_id: str, changes: Iterable[Mapping[str, Any]], runs: Iterable[Mapping[str, Any]],
               shas: Iterable[str], branches: Iterable[str]) -> dict[str, Any]:
    """{commits: {sha: {change, run}}, branches: {name: {change, run}}}; only keys with a link.

    A commit belongs to the change it was merged as, else the change whose head it is (a short
    sha matches as a prefix). A branch belongs to its newest change, an open one first. The build
    is the change's run, else the run a `boss/code/<run_id>` branch names."""
    by_run = {str(r["id"]): r for r in runs}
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
    out: dict[str, Any] = {}
    for name in branches:
        hit = next((r for r in order if r.get("branch") == name), None)
        run = run_for(hit, name)
        if hit is not None or run is not None:
            out[name] = {"change": _change(project_id, hit) if hit is not None else None, "run": run}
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
    return links_from(project_id, changes, runs, shas, branches)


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


def pulls_from(project_id: str, repository: str, changes: Iterable[Mapping[str, Any]],
               prs: Iterable[Mapping[str, Any]], builds: Mapping[str, Mapping[str, Any]],
               faces: Mapping[str, list[dict[str, Any]]]) -> dict[str, Any]:
    """{changes: {number: facts}, prs: {number: facts}}: a change set's facts by its number, a
    GitHub PR's by its PR number (its newest build); facts = {created_at, checks, agents, run}."""
    def facts(created: Any, rid: Optional[str]) -> dict[str, Any]:
        b = builds.get(str(rid)) if rid else None
        return {"created_at": _iso(created),
                "checks": checks_of(b.get("status"), b.get("tests")) if b
                else {"state": "none", "words": "No build recorded"},
                "agents": list(faces.get(str(rid), [])) if rid else [],
                "run": _run(project_id, b) if b else None}
    out_c = {str(int(ch["number"])): facts(ch.get("created_at"), ch.get("run_id")) for ch in changes}
    # KEYED BY (repository, number): a PR number is only unique inside its repository, so a
    # build whose PR is in another repository never lends its facts to this one's #3.
    by_key: dict[tuple[str, int], dict[str, Any]] = {}
    for p in prs:   # newest first: a PR's facts are its newest build's
        n, repo = p.get("number"), pr_repository(p.get("pull_request_url"))
        if not n or repo is None or repo != repository.lower():
            continue
        by_key.setdefault((repo, int(n)), facts(p.get("created_at"), p.get("id")))
    out_p = {str(n): f for (_repo, n), f in by_key.items()}
    return {"repository": repository, "changes": out_c, "prs": out_p}


_PR_URL = re.compile(r"/([^/\s]+/[^/\s]+)/pull/(\d+)/?(?:[?#].*)?$")


def pr_repository(url: Any) -> Optional[str]:
    """The `owner/name` a pull request URL is in, lowercased, or None."""
    m = _PR_URL.search(str(url or ""))
    return m.group(1).lower() if m else None


def like_escape(value: str) -> str:
    """`value` as a literal inside a LIKE/ILIKE pattern (ESCAPE '\\'): `_` and `%` match only
    themselves."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def pulls(c: Any, project_id: str, repository: str) -> dict[str, Any]:
    """The readers for pulls_from: change sets, the builds that opened GitHub PRs, each build's
    test outcome, and the agents that took turns on it (batched: four queries per page)."""
    import json

    from .project_experience.common import agents as roster_of, face, pr_number
    from .test_evidence import tests_state

    changes = [dict(r) for r in c.execute(text(
        "SELECT number, created_at, run_id FROM local_change_sets WHERE project_id = :p "
        "AND repository = :r ORDER BY created_at DESC LIMIT 200"),
        {"p": project_id, "r": repository}).mappings()]
    prs = [dict(r) for r in c.execute(text(
        "SELECT id, created_at, pull_request_url, pull_request_number FROM code_task_runs "
        "WHERE project_id = :p AND pull_request_url ILIKE :u ESCAPE '\\' "
        "ORDER BY created_at DESC LIMIT 200"),
        {"p": project_id, "u": f"%/{like_escape(repository)}/pull/%"}).mappings()]
    for p in prs:
        p["number"] = p.get("pull_request_number") or pr_number(p.get("pull_request_url"))
    ids = sorted({str(x["run_id"]) for x in changes if x.get("run_id")} | {str(p["id"]) for p in prs})
    builds: dict[str, dict[str, Any]] = {}
    faces: dict[str, list[dict[str, Any]]] = {}
    if ids:
        for r in c.execute(text(
                "SELECT id, title, status, state->'tests_passed' AS ok, state->'old_tests' AS old "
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
        roster = roster_of(c, project_id)
        for r in c.execute(text(
                "SELECT code_task_run_id AS b, role_key, min(created_at) AS first FROM agent_turns "
                "WHERE code_task_run_id = ANY(:ids) AND role_key IS NOT NULL AND role_key <> '' "
                "GROUP BY 1, 2 ORDER BY 1, 3"), {"ids": ids}).mappings():
            f = face(roster, r["role_key"])
            if f:
                faces.setdefault(str(r["b"]), []).append(f)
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
