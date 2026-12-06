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
from typing import Any, Iterable, Mapping, Optional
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


def links(c: Any, project_id: str, repository: str, shas: list[str], branches: list[str]) -> dict[str, Any]:
    """The readers: the project's change sets on this repository, and the builds they name."""
    changes = [dict(r) for r in c.execute(text(
        "SELECT number, state, title, branch, head_sha, merged_sha, run_id, github_pr_url "
        "FROM local_change_sets WHERE project_id = :p AND repository = :r "
        "ORDER BY created_at DESC LIMIT 500"), {"p": project_id, "r": repository}).mappings()]
    ids = {str(r["run_id"]) for r in changes if r.get("run_id")}
    ids |= {m.group(1) for m in (_BUILD_BRANCH.match(b) for b in branches) if m}
    runs = [dict(r) for r in c.execute(text(
        "SELECT id, title, status FROM code_task_runs WHERE project_id = :p AND id = ANY(:ids)"),
        {"p": project_id, "ids": sorted(ids)}).mappings()] if ids else []
    return links_from(project_id, changes, runs, shas, branches)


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
