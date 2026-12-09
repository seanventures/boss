"""A PROJECT'S REPOSITORY AT ANY REF over HTTP (BOSSAPP-1576; services/repo_browse.py).

GET /v1/projects/{id}/repo/refs                         its repositories, branches and tags
GET /v1/projects/{id}/repo/tree?ref=&path=&recursive=   one folder (or every file under it)
GET /v1/projects/{id}/repo/file?ref=&path=              one file at a ref (binary/large: described)
GET /v1/projects/{id}/repo/commits?ref=&path=&skip=     the commits touching a path (file history)
GET /v1/projects/{id}/repo/blame?ref=&path=             per line: commit, author, date
GET /v1/projects/{id}/repo/compare?base=&head=          commits, files and the unified diff
GET /v1/projects/{id}/repo/search?q=&ref=&path=&glob=   lines matching a regex at a ref
GET /v1/projects/{id}/repo/links?sha=&branch=           the change and build each came from
GET /v1/projects/{id}/repo/about                        clone, and the app's own part (scope)
GET /v1/projects/{id}/repo/pulls                        the PR list's rows, and per row: checks, agents, opened
POST /v1/projects/{id}/repo/pulls                       open a PR (a change set, locally) from head into base

Every read: `repository:read` on the project (the agents' source tools hold the same
permission), and `repo` (a binding id or owner/name; default the primary) must be a repository
bound to THAT project. `ref` defaults to the repository's default branch. File content, blame
lines and diffs leave masked (redaction.mask_content). Off with BOSS_REPO_BROWSE_ENABLED=false.
"""
from __future__ import annotations

from typing import Any, Callable, Optional

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from boss_engine.config import get_settings
from boss_engine.db import begin, get_engine
from boss_engine.identity import P, Scope, permit
from boss_engine.services.redaction import mask_content

from .local_projects import _require

router = APIRouter(tags=["projects"])
_settings = get_settings()
_engine = get_engine(_settings)

BASE = "/v1/projects/{project_id}/repo"


# ── the documented shapes (OpenAPI; the handlers return the service's dicts as they are) ──────

class _Open(BaseModel):
    model_config = ConfigDict(extra="allow")


class RepoBinding(_Open):
    id: Optional[str] = None
    full_name: str
    host: Optional[str] = None
    role: Optional[str] = None
    default_branch: Optional[str] = None


class RepoRead(_Open):
    repository: RepoBinding
    stale: bool = False


class RepoRef(_Open):
    name: str
    sha: str
    date: Optional[str] = None
    message: str = ""
    default: Optional[bool] = None


class RepoRefsResponse(RepoRead):
    default_branch: Optional[str] = None
    branches: list[RepoRef]
    tags: list[RepoRef]
    repositories: list[RepoBinding]


class RepoTreeEntry(_Open):
    name: str
    path: str
    type: str
    size: Optional[int] = None
    mode: str
    oid: str


class RepoTreeResponse(RepoRead):
    ref: str
    sha: str
    path: str
    items: list[RepoTreeEntry]
    truncated: bool


class RepoFileResponse(RepoRead):
    ref: str
    sha: str
    path: str
    mode: str
    blob_sha: str
    language: str
    size: Optional[int] = None
    binary: bool
    too_large: bool
    symlink: Optional[bool] = None
    submodule: Optional[bool] = None
    text: Optional[str] = None
    lines: Optional[int] = None
    message: Optional[str] = None


class RepoCommit(_Open):
    sha: str
    short: str
    parents: Optional[list[str]] = None
    author: str
    date: Optional[str] = None
    message: str


class RepoCommitsResponse(RepoRead):
    ref: str
    sha: str
    path: str
    items: list[RepoCommit]
    skip: int
    has_more: bool
    next_skip: Optional[int] = None


class RepoBlameLine(_Open):
    line: int
    sha: str
    orig_line: int
    author: str
    date: Optional[str] = None
    content: str


class RepoBlameCommit(_Open):
    author: str
    date: Optional[str] = None
    message: str
    boundary: bool
    #: The commit's parent and the file's path there ("the file before this commit", W3b ↺).
    previous_sha: Optional[str] = None
    previous_path: Optional[str] = None


class RepoBlameRange(_Open):
    sha: str
    start: int
    end: int


class RepoBlameResponse(RepoRead):
    ref: str
    sha: str
    path: str
    language: str
    lines: list[RepoBlameLine]
    commits: dict[str, RepoBlameCommit]
    ranges: list[RepoBlameRange]


class RepoCompareFile(_Open):
    path: str
    status: str
    previous_path: Optional[str] = None
    binary: bool
    additions: int
    deletions: int


class RepoCompareResponse(RepoRead):
    base: str
    head: str
    base_sha: str
    head_sha: str
    merge_base: Optional[str] = None
    ahead: int
    behind: int
    commits: list[RepoCommit]
    commits_truncated: bool
    files: list[RepoCompareFile]
    files_truncated: bool
    diff: str
    diff_truncated: bool


class RepoSearchMatch(_Open):
    file: str
    line: int
    text: str


class RepoSearchResponse(RepoRead):
    ref: str
    sha: str
    path: str
    matches: list[RepoSearchMatch]
    truncated: bool
    stopped: Optional[str] = None


class RepoRefusal(_Open):
    error: str
    message: str


def _doc(model: type) -> dict[Any, Any]:
    return {200: {"model": model},
            404: {"model": RepoRefusal, "description": "No such repository, ref or path"},
            403: {"model": RepoRefusal, "description": "The project's connection cannot read it"},
            422: {"model": RepoRefusal, "description": "A refused ref or path, or a binary"},
            503: {"model": RepoRefusal, "description": "Unreachable, with no recent verified copy"}}


def _read(project_id: str, repo: Optional[str], fn: Callable[[Any], dict[str, Any]],
          *, with_repositories: bool = False) -> Any:
    from boss_engine.services import repo_browse

    if not getattr(get_settings(), "repo_browse_enabled", True):
        return JSONResponse({"error": "repo_browse_off",
                             "message": "Repository browsing is turned off on this install."},
                            status_code=404)
    # Two phases: the transaction only looks things up (the binding, its credential); opening
    # the repository may fetch over the network, so it runs after the connection is returned.
    repositories: list[dict[str, Any]] = []
    with begin(_engine) as connection:
        _require(connection, project_id)
        try:
            opener = repo_browse.locate(connection, _settings, project_id, repo)
            if with_repositories:
                repositories = [
                    {"id": r["id"], "full_name": r["full_name"], "host": r["host"],
                     "role": r["role"], "default_branch": r["default_branch"]}
                    for r in repo_browse.browsable(repo_browse.bindings(connection, project_id),
                                                   project_id)]
        except repo_browse.RepoBrowseError as error:
            return JSONResponse(error.body(), status_code=error.status)
    try:
        found = opener()
        body = repo_browse.described(found, fn(found))
    except repo_browse.RepoBrowseError as error:
        return JSONResponse(error.body(), status_code=error.status)
    if with_repositories:
        body["repositories"] = repositories
    return mask_content(body)


_REPO = Query(default=None, max_length=300,
              description="A repository bound to the project: its binding id or owner/name. "
                          "Default: the project's primary repository.")
_REF = Query(default=None, max_length=250,
             description="A branch, tag or commit sha. Default: the default branch.")


@router.get(BASE + "/refs", responses=_doc(RepoRefsResponse))
@permit(P.REPOSITORY_READ, scope=Scope.project(path="project_id"))
def repo_refs(project_id: str, repo: Optional[str] = _REPO) -> Any:
    """The project's repositories, and the chosen one's branches (default first) and tags."""
    return _read(project_id, repo, lambda r: r.refs(), with_repositories=True)


@router.get(BASE + "/tree", responses=_doc(RepoTreeResponse))
@permit(P.REPOSITORY_READ, scope=Scope.project(path="project_id"))
def repo_tree(project_id: str, repo: Optional[str] = _REPO, ref: Optional[str] = _REF,
              path: str = Query(default="", max_length=1000),
              recursive: bool = Query(default=False,
                                      description="Every file under the folder (capped)")) -> Any:
    """One folder at a ref: folders first, then files, each with its type and size. With
    `recursive`, every file under it, by path (the Repo tab's tree and Go to file)."""
    return _read(project_id, repo, lambda r: r.tree(ref, path, recursive=recursive))


@router.get(BASE + "/file", responses=_doc(RepoFileResponse))
@permit(P.REPOSITORY_READ, scope=Scope.project(path="project_id"))
def repo_file(project_id: str, path: str = Query(..., max_length=1000),
              repo: Optional[str] = _REPO, ref: Optional[str] = _REF) -> Any:
    """One file at a ref. A binary or a file over 1 MB comes back described (`binary`,
    `too_large`, `size`) with `text` null."""
    return _read(project_id, repo, lambda r: r.file(ref, path))


@router.get(BASE + "/commits", responses=_doc(RepoCommitsResponse))
@permit(P.REPOSITORY_READ, scope=Scope.project(path="project_id"))
def repo_commits(project_id: str, repo: Optional[str] = _REPO, ref: Optional[str] = _REF,
                 path: str = Query(default="", max_length=1000),
                 limit: int = Query(default=30, ge=1, le=100),
                 skip: int = Query(default=0, ge=0, le=100_000),
                 search: Optional[str] = Query(default=None, max_length=200)) -> Any:
    """The commits reachable from `ref` that touch `path` (a file follows its renames), newest
    first, a page at a time (`next_skip`)."""
    return _read(project_id, repo, lambda r: r.history(ref, path, limit=limit, skip=skip,
                                                       search=search))


@router.get(BASE + "/blame", responses=_doc(RepoBlameResponse))
@permit(P.REPOSITORY_READ, scope=Scope.project(path="project_id"))
def repo_blame(project_id: str, path: str = Query(..., max_length=1000),
               repo: Optional[str] = _REPO, ref: Optional[str] = _REF) -> Any:
    """Per line of a file at a ref: the commit that last changed it, its author and date
    (`lines`), the same commit's lines grouped (`ranges`), and each commit once (`commits`)."""
    return _read(project_id, repo, lambda r: r.blame(ref, path))


@router.get(BASE + "/compare", responses=_doc(RepoCompareResponse))
@permit(P.REPOSITORY_READ, scope=Scope.project(path="project_id"))
def repo_compare(project_id: str, base: str = Query(..., max_length=250),
                 head: str = Query(..., max_length=250), repo: Optional[str] = _REPO) -> Any:
    """What `head` has that `base` does not: commits, changed files and the unified diff since
    their merge base, and how far each is ahead."""
    return _read(project_id, repo, lambda r: r.compare(base, head))


@router.get(BASE + "/search", responses=_doc(RepoSearchResponse))
@permit(P.REPOSITORY_READ, scope=Scope.project(path="project_id"))
def repo_search(project_id: str, q: str = Query(..., min_length=1, max_length=300),
                repo: Optional[str] = _REPO, ref: Optional[str] = _REF,
                path: str = Query(default="", max_length=1000),
                glob: Optional[str] = Query(default=None, max_length=100),
                limit: int = Query(default=40, ge=1, le=200)) -> Any:
    """Lines matching the regex `q` at a ref (binaries and files over 400 KB are skipped)."""
    return _read(project_id, repo, lambda r: r.search(ref, q, path, glob, limit))


# ── where commits and branches came from, and how to clone (BOSSAPP-1577, T14) ───────────────

def _recorded(project_id: str, repo: Optional[str], fn: Callable[[Any, dict[str, Any]], dict[str, Any]]) -> Any:
    """A read of what BOSS records about a bound repository: the database only, never git."""
    from boss_engine.services import repo_browse

    if not getattr(get_settings(), "repo_browse_enabled", True):
        return JSONResponse({"error": "repo_browse_off",
                             "message": "Repository browsing is turned off on this install."},
                            status_code=404)
    with begin(_engine) as connection:
        _require(connection, project_id)
        try:
            binding = repo_browse.binding_for(connection, project_id, repo)
            return fn(connection, binding)
        except repo_browse.RepoBrowseError as error:
            return JSONResponse(error.body(), status_code=error.status)


@router.get(BASE + "/links")
@permit(P.REPOSITORY_READ, scope=Scope.project(path="project_id"))
def repo_links(project_id: str, repo: Optional[str] = _REPO,
               sha: list[str] = Query(default=[]),
               branch: list[str] = Query(default=[])) -> Any:
    """Per commit sha and per branch: the change it belongs to and the BOSS build that made it
    (the Repo tab's PR and build chips). Only keys with a link come back."""
    from boss_engine.services import repo_browse
    from boss_engine.services import repo_provenance as rp

    if not getattr(get_settings(), "repo_browse_enabled", True):
        return JSONResponse({"error": "repo_browse_off",
                             "message": "Repository browsing is turned off on this install."},
                            status_code=404)
    # Phase 1, the database: the change sets and their builds, and what they name directly.
    opener = None
    with begin(_engine) as connection:
        _require(connection, project_id)
        try:
            binding = repo_browse.binding_for(connection, project_id, repo)
            shas, branches = rp.clean_keys(sha, "sha"), rp.clean_keys(branch, "branch")
            changes, runs = rp.rows(connection, project_id, binding["full_name"], branches)
            # The builds that opened PRs here: a commit that is one's head or merge, and its
            # `boss/code/<run>` branch, carry that PR and build (walk R-8).
            builds = rp.pr_builds(connection, project_id, binding["full_name"]) if shas or branches else []
            body = {"repository": binding["full_name"],
                    **rp.links_from(project_id, changes, runs, shas, branches, builds)}
            rest = [s for s in shas if s not in body["commits"]]
        except repo_browse.RepoBrowseError as error:
            return JSONResponse(error.body(), status_code=error.status)
        # Its own try: a repository BOSS cannot locate keeps the chips the database named,
        # never turns the whole answer into a refusal.
        if rest and any(c.get("base_sha") and c.get("head_sha") for c in changes):
            try:
                opener = repo_browse.locate(connection, _settings, project_id, repo)
            except repo_browse.RepoBrowseError:
                opener = None
    # Phase 2, git (outside the transaction): a commit inside a change's base..head range
    # carries that change's chip too (walk R-8). A repository it cannot open leaves the chips
    # the database named.
    if opener is not None:
        try:
            found = opener()

            def rev_list(b: str, h: str) -> list[str]:
                return str(found.git(["rev-list", "--max-count=300", f"{b}..{h}"])).split()

            body["commits"].update(rp.range_links(project_id, changes, runs, rest, rev_list))
        except repo_browse.RepoBrowseError:
            pass
    return body


@router.get(BASE + "/pulls")
@permit(P.REPOSITORY_READ, scope=Scope.project(path="project_id"))
def repo_pulls(project_id: str, repo: Optional[str] = _REPO) -> Any:
    """The Pull requests list in one fast read (walk N-1): `items`, the change sets and the PRs
    BOSS builds opened here (number, title, state, branch → base, where it opens, when it
    opened), and per change / PR its checks (its build's test outcome), the agents that built it
    and the build (W3d ②). Only what BOSS records: never a call to the provider."""
    from boss_engine.services import repo_provenance as rp

    return _recorded(project_id, repo, lambda c, b: rp.pulls(c, project_id, b["full_name"]))


@router.get(BASE + "/about")
@permit(P.REPOSITORY_READ, scope=Scope.project(path="project_id"))
def repo_about(project_id: str, repo: Optional[str] = _REPO) -> Any:
    """How to clone the repository, and the project's own part of it (This app · Whole repo)."""
    from boss_engine.services import repo_provenance as rp

    return _recorded(project_id, repo, lambda c, b: {"repository": b["full_name"], **rp.about(c, project_id, b)})


# ── open a PR from Compare (W3d-1: "Without a PR the button reads Open a PR") ─────────────────

class OpenPullBody(BaseModel):
    repo: Optional[str] = Field(default=None, max_length=300)
    base: str = Field(..., min_length=1, max_length=250)
    head: str = Field(..., min_length=1, max_length=250)
    title: Optional[str] = Field(default=None, max_length=300)
    body: Optional[str] = Field(default=None, max_length=20000)


class OpenPullResponse(_Open):
    source: str
    number: int
    url: str
    href: str
    base: str
    head: str
    existing: bool = False


@router.post(BASE + "/pulls", responses=_doc(OpenPullResponse))
@permit(P.REPOSITORY_PUSH, scope=Scope.project(path="project_id"))
def repo_open_pull(project_id: str, payload: OpenPullBody, request: Request) -> Any:
    """Open a pull request from `head` into `base` on a repository bound to THIS project, through
    the binding's own host adapter (repo_browse.pull_host: the same binding rule and local-owner
    guard as every read). A local repository's "PR" is its change set. Needs `repository:push`.

    NEVER A REFRESH (#503 review): an open PR or change set for that head is returned UNCHANGED
    when it has the same base (`existing: true`), and refused (409 `pull_open_elsewhere`) when its
    base differs — a build's PR keeps its own title and body. Only a head with no open PR is
    created."""
    from boss_engine.services import repo_browse
    from boss_engine.services.core import emit_event
    from boss_engine.services.repo_provenance import pr_href

    from .local_projects import _actor

    try:
        base = repo_browse.check_ref(payload.base)
        head = repo_browse.check_ref(payload.head)
    except repo_browse.RepoBrowseError as error:
        return JSONResponse(error.body(), status_code=error.status)
    if base == head:
        return JSONResponse({"error": "same_ref", "message": "Base and compare are the same branch."},
                            status_code=422)
    actor = _actor(request)
    title = (payload.title or "").strip() or f"{head} into {base}"
    body = (payload.body or "").strip() or f"Opened from the project's Repo › Compare ({base} ← {head})."
    with begin(_engine) as connection:
        _require(connection, project_id)
        try:
            adapter, row, local = repo_browse.pull_host(connection, _settings, project_id,
                                                        payload.repo, engine=_engine)
        except repo_browse.RepoBrowseError as error:
            return JSONResponse(error.body(), status_code=error.status)
        except Exception as error:  # noqa: BLE001 — no usable connection to that host
            return JSONResponse({"error": "no_connection", "message": str(error)[:300]
                                 or "BOSS has no connection that can open a PR there."}, status_code=409)
    source = "local" if local else "github"

    def href_of(number: int, url: str) -> str:
        return (f"/changes/{project_id}/{number}" if local
                else pr_href(project_id, {"number": number, "pull_request_url": url}))

    try:
        found = adapter.open_pull_request_for(head)
    except Exception as error:  # noqa: BLE001 — the host could not say
        return JSONResponse({"error": "pull_refused", "message": str(getattr(error, "message", "") or error)[:300]
                             or "The repository host did not answer."}, status_code=422)
    if found:
        number, url, at = int(found["number"]), str(found.get("url") or ""), found.get("base")
        if at and at != base:
            return JSONResponse({"error": "pull_open_elsewhere", "number": number, "href": href_of(number, url),
                                 "message": f"{head} already has an open PR #{number} into {at}. "
                                            f"Review it there, or compare against {at}."}, status_code=409)
        return {"source": source, "number": number, "url": url, "href": href_of(number, url),
                "base": at or base, "head": head, "existing": True}
    try:
        made = adapter.create_pull_request(head, title, body, base=base)
    except Exception as error:  # noqa: BLE001 — the host's refusal, in its words
        words = str(getattr(error, "message", "") or error)[:300] or "The repository host refused it."
        return JSONResponse({"error": "pull_refused", "message": words}, status_code=422)
    number = int(made.number)
    with begin(_engine) as connection:
        emit_event(connection, project_id, "repository.pull_opened", actor, "repository",
                   str(row["full_name"]), {"number": number, "base": base, "head": head,
                                           "url": made.url, "source": source})
    return {"source": source, "number": number, "url": made.url, "href": href_of(number, made.url),
            "base": base, "head": head, "existing": False}
