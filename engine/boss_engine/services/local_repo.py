"""LOCAL-FIRST PROJECTS (BOSSAPP-915): a project's code in a git repository BOSS owns, on this
machine, with no GitHub at all — until a person chooses to publish it.

The operator: "I really wanted to build things locally before taking to git later.. if people
want to use git from beginning it is great, but we should provide option to build locally and
also offline use cases."

This module is the git half (no database): one BARE repository per local project under the
install's repo root (`BOSS_LOCAL_REPO_ROOT`, a named volume in the compose mounted in the API and
the worker), plus bare MIRRORS of GitHub repositories that a build falls back to while GitHub is
down (BOSSAPP-922). Everything is real git — `git init --bare`, real commits, real merges, real
pushes — so the same history publishes to GitHub later unchanged.

    <root>/<project_id>/<name>.git          a local project's repository (BOSSAPP-918)
    <root>/_mirrors/<owner>/<repo>.git      a GitHub repository's local mirror (BOSSAPP-922)

A local repository is named `local_<project_id>/<name>` wherever BOSS names repositories
(bindings, specs, change sets). GitHub owner names cannot contain "_", so a local name can never
be mistaken for a GitHub repository, and the owner alone says where the bare repository is.

The pipeline never calls this module for a stage's commit directly: `local_repo_host.LocalGitAdapter`
puts it behind the same interface as `GitHubAdapter`, so a build has ONE code path whichever host
holds its code.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional, Union

OWNER_PREFIX = "local_"
MIRRORS = "_mirrors"
DEFAULT_BRANCH = "main"
MARKER = "boss-local.json"
AUTHOR_NAME = "BOSS"
AUTHOR_EMAIL = "boss-agent@users.noreply.github.com"
_NAME = re.compile(r"[^a-z0-9._-]+")
_ZERO = "0" * 40

#: What an import of a folder without history never copies: dependencies, build output, and a
#: local `.env` (a secret file is not code; `.env.example` is kept).
IMPORT_EXCLUDES = ("node_modules/", ".venv/", "venv/", "__pycache__/", ".pytest_cache/",
                   "dist/", "build/", ".next/", "target/", ".DS_Store", ".env", ".env.local",
                   "*.pyc")

#: A new local project's first commit.
#: A new local project's .gitignore: secrets, dependencies, and build output that is never source
#: in any stack (Go test binaries *.test, Windows *.exe, Gradle/Compose .gradle/, *.apk, *.aab,
#: JVM target/ and *.class, Next.js .next/, Godot .godot/ and *.pck). Not `bin/`: in a Node or a
#: Python project bin/ holds source (bin/cli.js). A compiled program anywhere else is caught by
#: the sandbox (EphemeralSandbox.diff), and the Go templates write theirs to /bin/ and ignore it.
GITIGNORE = (
    "node_modules/\n.venv/\n__pycache__/\ndist/\nbuild/\n.env\n.env.local\n*.pyc\n.DS_Store\n"
    "# build output\n"
    "*.exe\n*.test\ntarget/\n.gradle/\n*.class\n*.apk\n*.aab\n.next/\n.godot/\n*.pck\n"
)


class LocalRepoError(RuntimeError):
    """A refusal or failure, in words a person can act on."""


class LocalMergeConflict(LocalRepoError):
    """The branch does not merge cleanly into the default branch."""


# ── where things are ───────────────────────────────────────────────────────────────────────────

def root(settings: Any = None) -> Path:
    """The BOSS-owned directory that holds every local repository and mirror."""
    if settings is None:
        from ..config import get_settings

        settings = get_settings()
    configured = str(getattr(settings, "local_repo_root", "") or "").strip()
    if configured:
        return Path(configured)
    return Path(settings.artifact_root) / "repos"


def owner_for(project_id: str) -> str:
    return f"{OWNER_PREFIX}{project_id}"


def is_local_owner(owner: Any) -> bool:
    return str(owner or "").startswith(OWNER_PREFIX)


def is_local(full_name_or_owner: Any) -> bool:
    return is_local_owner(str(full_name_or_owner or "").split("/", 1)[0])


def project_of(owner: str) -> str:
    if not is_local_owner(owner):
        raise LocalRepoError(f"{owner!r} is not a local repository owner.")
    return str(owner)[len(OWNER_PREFIX):]


def clean_name(name: Any) -> str:
    """A repository name from a person's words: lower case, letters, digits, '.', '_', '-'."""
    slug = _NAME.sub("-", str(name or "").strip().lower()).strip("-._")
    return slug[:80] or "app"


def _safe_part(value: str, what: str) -> str:
    value = str(value or "")
    if not value or value in (".", "..") or "/" in value or "\\" in value or "\x00" in value:
        raise LocalRepoError(f"That is not a usable {what}: {value!r}.")
    return value


def bare_path(owner: str, repo: str, settings: Any = None) -> Path:
    """Where `owner/repo` lives on disk: a local project's repository, or a GitHub mirror."""
    repo = _safe_part(repo, "repository name")
    if is_local_owner(owner):
        return root(settings) / _safe_part(project_of(owner), "project") / f"{repo}.git"
    return mirror_path(owner, repo, settings)


def project_dir(project_id: str, settings: Any = None) -> Path:
    return root(settings) / _safe_part(project_id, "project")


def mirror_path(owner: str, repo: str, settings: Any = None) -> Path:
    return root(settings) / MIRRORS / _safe_part(owner, "owner") / f"{_safe_part(repo, 'repository name')}.git"


def file_url(path: Union[str, Path]) -> str:
    return "file://" + str(Path(path).resolve())


def exists(owner: str, repo: str, settings: Any = None) -> bool:
    try:
        return (bare_path(owner, repo, settings) / "HEAD").is_file()
    except LocalRepoError:
        return False


# ── git, with nothing of the machine's own configuration ─────────────────────────────────────

def _env(extra: Optional[Mapping[str, str]] = None) -> dict[str, str]:
    env = {"PATH": os.environ.get("PATH") or os.defpath, "HOME": tempfile.gettempdir(),
           "LANG": "C.UTF-8", "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_ATTR_NOSYSTEM": "1",
           "GIT_AUTHOR_NAME": AUTHOR_NAME, "GIT_AUTHOR_EMAIL": AUTHOR_EMAIL,
           "GIT_COMMITTER_NAME": AUTHOR_NAME, "GIT_COMMITTER_EMAIL": AUTHOR_EMAIL}
    env.update(extra or {})
    return env


def git(args: list[str], *, git_dir: Optional[Path] = None, cwd: Optional[Path] = None,
        input: Optional[bytes] = None, env: Optional[Mapping[str, str]] = None,
        check: bool = True, timeout: int = 300, raw: bool = False) -> Any:
    """One git command. Returns stdout (text, stripped of its last newline; bytes when `raw`)."""
    argv = ["git"]
    if git_dir is not None:
        argv += ["--git-dir", str(git_dir)]
    argv += list(args)
    try:
        done = subprocess.run(argv, cwd=str(cwd) if cwd else None, input=input,
                              capture_output=True, env=_env(env), timeout=timeout)
    except FileNotFoundError as error:
        raise LocalRepoError("git is not installed on this machine.") from error
    except subprocess.TimeoutExpired as error:
        raise LocalRepoError(f"git {args[0]} took longer than {timeout}s.") from error
    if check and done.returncode != 0:
        said = (done.stderr or b"").decode("utf-8", "replace").strip()[-400:]
        raise LocalRepoError(f"git {args[0]} failed: {said or f'exit {done.returncode}'}")
    if raw:
        return done.stdout
    out = (done.stdout or b"").decode("utf-8", "replace")
    return out[:-1] if out.endswith("\n") else out


def git_available() -> Optional[str]:
    """git's version, or None when git is not on this machine."""
    try:
        return git(["--version"], timeout=15)
    except LocalRepoError:
        return None


def rev_parse(git_dir: Path, ref: str) -> Optional[str]:
    out = git(["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], git_dir=git_dir, check=False)
    return out.strip() or None


def branch_sha(git_dir: Path, branch: str) -> Optional[str]:
    return rev_parse(git_dir, f"refs/heads/{branch}")


def branch_exists(git_dir: Path, branch: str) -> bool:
    return branch_sha(git_dir, branch) is not None


def branches(git_dir: Path) -> list[str]:
    out = git(["for-each-ref", "--format=%(refname:short)", "refs/heads/"], git_dir=git_dir)
    return [line for line in out.splitlines() if line.strip()]


def default_branch(git_dir: Path) -> str:
    out = git(["symbolic-ref", "--quiet", "HEAD"], git_dir=git_dir, check=False).strip()
    return out[len("refs/heads/"):] if out.startswith("refs/heads/") else DEFAULT_BRANCH


def init_bare(path: Path, *, default: str = DEFAULT_BRANCH, marker: Optional[dict] = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not (path / "HEAD").is_file():
        git(["init", "--bare", "--quiet", str(path)])
        git(["symbolic-ref", "HEAD", f"refs/heads/{default}"], git_dir=path)
    if marker is not None:
        (path / MARKER).write_text(json.dumps(marker, indent=2) + "\n", encoding="utf-8")
    return path


def marker_of(path: Path) -> dict[str, Any]:
    try:
        return json.loads((path / MARKER).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def update_marker(path: Path, **fields: Any) -> dict[str, Any]:
    data = marker_of(path)
    data.update(fields)
    (path / MARKER).write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return data


def is_ancestor(git_dir: Path, older_sha: str, newer_sha: str) -> bool:
    """True when `older_sha` is an ancestor of (or equal to) `newer_sha` in `git_dir`."""
    from . import owned_process

    if not older_sha or not newer_sha:
        return False
    if not rev_parse(git_dir, older_sha) or not rev_parse(git_dir, newer_sha):
        return False
    done = owned_process.run(
        ["git", "--git-dir", str(git_dir), "merge-base", "--is-ancestor", older_sha, newer_sha],
        capture_output=True, env=_env(), timeout=30,
    )
    if done.returncode == 0:
        return True
    if done.returncode == 1:
        return False
    said = (done.stderr or b"").decode("utf-8", "replace").strip()[-300:]
    raise LocalRepoError(f"git merge-base --is-ancestor failed: {said or f'exit {done.returncode}'}")


def recorded_default_sha(git_dir: Path) -> Optional[str]:
    """The default branch SHA last recorded by BOSS in boss-local.json, or None."""
    sha = marker_of(git_dir).get("default_branch_sha")
    return str(sha).strip() if sha else None


def record_default_sha(git_dir: Path, sha: str, *, clear_anomaly: bool = False) -> dict[str, Any]:
    """Persist `default_branch_sha` in boss-local.json (optionally clearing any prior anomaly)."""
    data = marker_of(git_dir)
    data["default_branch_sha"] = sha
    if clear_anomaly:
        data.pop("default_branch_anomaly", None)
    (git_dir / MARKER).write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return data


# ── commits, without a checkout ──────────────────────────────────────────────────────────────

Content = Union[str, bytes, None]


def commit_files(git_dir: Path, branch: str, files: Mapping[str, Content], message: str, *,
                 parent: Optional[str] = None) -> str:
    """ONE real commit on `branch` that writes (or, for None, deletes) each path, made straight in
    the bare repository with a private index. Returns the branch's new head; a commit that would
    change nothing is not made (the head is returned unchanged)."""
    tip = branch_sha(git_dir, branch) or (rev_parse(git_dir, parent) if parent else None)
    with tempfile.TemporaryDirectory(prefix="boss-index-") as tmp:
        env = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
        if tip:
            git(["read-tree", tip], git_dir=git_dir, env=env)
        else:
            git(["read-tree", "--empty"], git_dir=git_dir, env=env)
        for path, content in files.items():
            rel = str(path).lstrip("/")
            if not rel or ".." in Path(rel).parts:
                raise LocalRepoError(f"Refusing a path outside the repository: {path!r}.")
            if content is None:
                # `--force-remove` needs a work tree and this is a BARE repository ("this
                # operation must be run in a work tree"): every deletion failed the commit.
                # Mode 0 through --index-info removes the entry with no work tree.
                git(["update-index", "--index-info"], git_dir=git_dir, env=env,
                    input=f"0 {_ZERO}\t{rel}\n".encode("utf-8"))
                continue
            data = content.encode("utf-8") if isinstance(content, str) else bytes(content)
            blob = git(["hash-object", "-w", "--stdin"], git_dir=git_dir, input=data).strip()
            staged = git(["ls-files", "-s", "--", rel], git_dir=git_dir, env=env).split()
            mode = staged[0] if staged and staged[0] in ("100644", "100755") else "100644"
            git(["update-index", "--add", "--cacheinfo", f"{mode},{blob},{rel}"],
                git_dir=git_dir, env=env)
        tree = git(["write-tree"], git_dir=git_dir, env=env).strip()
    if tip and git(["rev-parse", f"{tip}^{{tree}}"], git_dir=git_dir).strip() == tree:
        if not branch_sha(git_dir, branch):
            git(["update-ref", f"refs/heads/{branch}", tip, _ZERO], git_dir=git_dir)
        if branch == default_branch(git_dir) and not recorded_default_sha(git_dir):
            record_default_sha(git_dir, tip)
        return tip
    args = ["commit-tree", tree, "-m", message or "BOSS: update"]
    if tip:
        args += ["-p", tip]
    sha = git(args, git_dir=git_dir).strip()
    old = branch_sha(git_dir, branch) or _ZERO
    git(["update-ref", f"refs/heads/{branch}", sha, old], git_dir=git_dir)
    if branch == default_branch(git_dir):
        record_default_sha(git_dir, sha, clear_anomaly=True)
    return sha


def ensure_branch(git_dir: Path, branch: str, base: Optional[str] = None) -> str:
    """The branch's head, cutting it from `base` (else the default branch) when it is new."""
    sha = branch_sha(git_dir, branch)
    if sha:
        return sha
    source = base or default_branch(git_dir)
    base_sha = branch_sha(git_dir, source) or rev_parse(git_dir, source)
    if not base_sha:
        raise LocalRepoError(f"There is no branch {source!r} to start {branch!r} from.")
    git(["update-ref", f"refs/heads/{branch}", base_sha, _ZERO], git_dir=git_dir)
    return base_sha


def read_file(git_dir: Path, ref: str, path: str) -> Optional[str]:
    out = subprocess.run(["git", "--git-dir", str(git_dir), "cat-file", "-p", f"{ref}:{path.lstrip('/')}"],
                         capture_output=True, env=_env(), timeout=60)
    if out.returncode != 0:
        return None
    return out.stdout.decode("utf-8", "replace")


def list_paths(git_dir: Path, ref: str, *, limit: int = 20000) -> list[str]:
    if not rev_parse(git_dir, ref):
        return []
    out = git(["ls-tree", "-r", "--name-only", ref], git_dir=git_dir)
    return [p for p in out.splitlines() if p][:limit]


def merge_base(git_dir: Path, a: str, b: str) -> Optional[str]:
    out = git(["merge-base", a, b], git_dir=git_dir, check=False).strip()
    return out or None


def diff(git_dir: Path, base: str, head: str) -> str:
    """The change a branch makes against its base (three dots: since they diverged)."""
    return git(["diff", "--no-color", f"{base}...{head}"], git_dir=git_dir)


def changed_files(git_dir: Path, base: str, head: str) -> list[dict[str, Any]]:
    status = {}
    for line in git(["diff", "--name-status", f"{base}...{head}"], git_dir=git_dir).splitlines():
        parts = line.split("\t")
        if len(parts) >= 2:
            status[parts[-1]] = {"A": "added", "D": "removed", "M": "modified"}.get(parts[0][:1], "renamed")
    out = []
    for line in git(["diff", "--numstat", f"{base}...{head}"], git_dir=git_dir).splitlines():
        parts = line.split("\t")
        if len(parts) == 3:
            add, rem, path = parts
            out.append({"path": path, "status": status.get(path, "modified"),
                        "additions": int(add) if add.isdigit() else 0,
                        "deletions": int(rem) if rem.isdigit() else 0})
    return out


def commits_between(git_dir: Path, base: str, head: str, *, limit: int = 200) -> list[dict[str, str]]:
    out = git(["log", f"--max-count={limit}", "--format=%H%x09%s", f"{base}..{head}"], git_dir=git_dir)
    return [{"sha": line.split("\t", 1)[0], "message": line.split("\t", 1)[-1]}
            for line in out.splitlines() if line.strip()]


@contextlib.contextmanager
def worktree(git_dir: Path, ref: Optional[str] = None):
    """A throwaway checkout of the bare repository (a real clone over file://), removed after."""
    tmp = Path(tempfile.mkdtemp(prefix="boss-local-wt-"))
    try:
        args = ["clone", "--quiet", "--no-hardlinks"]
        if ref:
            args += ["--branch", ref]
        git(args + [file_url(git_dir), str(tmp / "w")])
        yield tmp / "w"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


class LocalMergeMoved(LocalRepoError):
    """The commit a person approved is no longer on the change's branch (it was rewritten)."""


def merge(git_dir: Path, head: str, base: str, message: str, *, method: str = "merge",
          at: Optional[str] = None) -> str:
    """Merge branch `head` into branch `base` (fast-forward when possible, else a merge commit;
    `squash` makes one commit). Returns the new head of `base`. A conflict changes nothing and
    raises LocalMergeConflict with the conflicting paths.

    `at`: merge exactly that commit of `head` — the one a person approved — and not whatever
    the branch holds now. A follow-up build keeps committing to its lineage's branch, so the
    tip can be newer than the approval (neighborhood-board change #1, 2026-11-19: the merge
    swept in a follow-up's unreviewed checkpoint, and the follow-up then had no change of its
    own). Commits after `at` stay on the branch for their own change. `at` no longer on the
    branch raises LocalMergeMoved and changes nothing."""
    head_sha = branch_sha(git_dir, head)
    base_sha = branch_sha(git_dir, base)
    if not head_sha:
        raise LocalRepoError(f"There is no branch {head!r} to merge.")
    if not base_sha:
        raise LocalRepoError(f"There is no branch {base!r} to merge into.")
    if at:
        pinned = rev_parse(git_dir, at)
        # Words only, no sha or branch name: merge_failures.classify reads digits like "409"
        # in hex as a moved GitHub head and would retry this forever.
        if not pinned or merge_base(git_dir, pinned, head_sha) != pinned:
            raise LocalMergeMoved(
                "The approved commit is no longer on the change's branch (it was rewritten after "
                "the approval); nothing was merged. Open the build and press Re-check this change "
                "to review the current branch and get a fresh merge card.")
        head_sha = pinned
    if merge_base(git_dir, head_sha, base_sha) == head_sha:
        return base_sha                                   # already in
    if method != "squash" and merge_base(git_dir, head_sha, base_sha) == base_sha:
        git(["update-ref", f"refs/heads/{base}", head_sha, base_sha], git_dir=git_dir)
        if base == default_branch(git_dir):
            record_default_sha(git_dir, head_sha, clear_anomaly=True)
        return head_sha                                   # fast-forward
    with worktree(git_dir, base) as wt:
        git(["fetch", "--quiet", "origin", f"refs/heads/{head}:refs/remotes/origin/{head}"], cwd=wt)
        # The commit itself (an ancestor of the fetched branch), never the moving branch name.
        if method == "squash":
            done = subprocess.run(["git", "merge", "--squash", head_sha], cwd=str(wt),
                                  capture_output=True, env=_env(), timeout=300)
        else:
            done = subprocess.run(["git", "merge", "--no-ff", "-m", message, head_sha],
                                  cwd=str(wt), capture_output=True, env=_env(), timeout=300)
        if done.returncode != 0:
            conflicted = git(["diff", "--name-only", "--diff-filter=U"], cwd=wt, check=False)
            raise LocalMergeConflict(
                f"{head} does not merge cleanly into {base}"
                + (f": {', '.join(conflicted.split()[:8])} conflict." if conflicted.strip() else
                   f": {(done.stderr or b'').decode('utf-8', 'replace').strip()[-200:]}"))
        if method == "squash":
            staged = subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=str(wt),
                                    capture_output=True, env=_env(), timeout=60)
            if staged.returncode == 0:
                return branch_sha(git_dir, base) or ""
            git(["commit", "--quiet", "-m", message], cwd=wt)
        git(["push", "--quiet", "origin", f"HEAD:refs/heads/{base}"], cwd=wt)
    new_sha = branch_sha(git_dir, base) or ""
    if new_sha and base == default_branch(git_dir):
        record_default_sha(git_dir, new_sha, clear_anomaly=True)
    return new_sha


def _wire_alternates(wt_git: Path, git_dir: Path) -> None:
    alt = wt_git / "objects" / "info" / "alternates"
    alt.parent.mkdir(parents=True, exist_ok=True)
    alt.write_text(str((git_dir / "objects").resolve()) + "\n", encoding="utf-8")


def _matches_expected_squash_diff(git_dir: Path, expected_base_sha: str, head_sha: str,
                                  current_base_sha: str, changed: list[str]) -> bool:
    """True when `current_base_sha` matches the 3-way merge tree of `(expected_base_sha, head_sha)`
    on all paths in `changed`."""
    mt = subprocess.run(
        ["git", "--git-dir", str(git_dir), "merge-tree", "--write-tree",
         expected_base_sha, head_sha],
        capture_output=True, env=_env(), timeout=120,
    )
    if mt.returncode == 0:
        expected_tree = (mt.stdout or b"").decode("utf-8", "replace").splitlines()[0].strip()
        if not expected_tree:
            return False
        same_files = subprocess.run(
            ["git", "--git-dir", str(git_dir), "diff", "--quiet",
             current_base_sha, expected_tree, "--", *changed],
            capture_output=True, env=_env(), timeout=60,
        )
        return same_files.returncode == 0
    stderr = (mt.stderr or b"").decode("utf-8", "replace").lower()
    if mt.returncode == 1 and "usage:" not in stderr and "unknown option" not in stderr:
        return False
    # Fallback for Git < 2.38 without `merge-tree --write-tree`: temporary worktree 3-way merge.
    with worktree(git_dir, None) as wt:
        wt_git = wt / ".git"
        if not (rev_parse(wt_git, expected_base_sha) and rev_parse(wt_git, head_sha)
                and rev_parse(wt_git, current_base_sha)):
            _wire_alternates(wt_git, git_dir)
        co = subprocess.run(
            ["git", "checkout", "--quiet", "--detach", expected_base_sha],
            cwd=str(wt), capture_output=True, env=_env(), timeout=120,
        )
        if co.returncode != 0:
            return False
        done = subprocess.run(
            ["git", "merge", "--squash", head_sha],
            cwd=str(wt), capture_output=True, env=_env(), timeout=300,
        )
        if done.returncode != 0:
            return False
        wr = subprocess.run(
            ["git", "write-tree"],
            cwd=str(wt), capture_output=True, env=_env(), timeout=60,
        )
        if wr.returncode != 0:
            return False
        expected_tree = (wr.stdout or b"").decode("utf-8", "replace").strip()
        if not expected_tree:
            return False
        same_files = subprocess.run(
            ["git", "diff", "--quiet", current_base_sha, expected_tree, "--", *changed],
            cwd=str(wt), capture_output=True, env=_env(), timeout=60,
        )
        return same_files.returncode == 0


def already_squashed_into(git_dir: Path, head_branch: str, head_sha: str,
                          expected_base_sha: str, current_base_sha: str,
                          base_branch: str) -> bool:
    """True when `expected_base_sha` moved to `current_base_sha` with `head_sha`'s changes
    already squashed onto `base_branch` (so a retry after a DB rollback is idempotent)."""
    if not (head_sha and expected_base_sha and current_base_sha):
        return False
    if current_base_sha == expected_base_sha:
        return False
    if merge_base(git_dir, expected_base_sha, current_base_sha) != expected_base_sha:
        return False
    resolved_head = rev_parse(git_dir, head_sha)
    if not resolved_head:
        return False
    head_sha = resolved_head
    mb = merge_base(git_dir, head_sha, expected_base_sha) or expected_base_sha
    changed = [
        p for p in git(["diff", "--name-only", "--no-renames", mb, head_sha],
                       git_dir=git_dir).splitlines()
        if p.strip()
    ]
    if not changed:
        return False
    if not _matches_expected_squash_diff(git_dir, expected_base_sha, head_sha,
                                         current_base_sha, changed):
        return False
    with worktree(git_dir, base_branch) as wt:
        wt_git = wt / ".git"
        if not rev_parse(wt_git, current_base_sha):
            _wire_alternates(wt_git, git_dir)
        if rev_parse(wt_git, "HEAD") != current_base_sha:
            co = subprocess.run(
                ["git", "checkout", "--quiet", "--detach", current_base_sha],
                cwd=str(wt), capture_output=True, env=_env(), timeout=120,
            )
            if co.returncode != 0:
                return False
        if not rev_parse(wt_git, head_sha):
            if head_branch and branch_exists(git_dir, head_branch):
                git(["fetch", "--quiet", "origin",
                     f"refs/heads/{head_branch}:refs/remotes/origin/{head_branch}"],
                    cwd=wt, check=False)
            if not rev_parse(wt_git, head_sha):
                _wire_alternates(wt_git, git_dir)
                if not rev_parse(wt_git, head_sha):
                    return False
        done = subprocess.run(["git", "merge", "--squash", head_sha], cwd=str(wt),
                              capture_output=True, env=_env(), timeout=300)
        if done.returncode != 0:
            return False
        staged = subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=str(wt),
                                capture_output=True, env=_env(), timeout=60)
        if staged.returncode != 0:
            return False
    return True


def counts(git_dir: Path, branch: str, base: str) -> dict[str, int]:
    """How far `branch` stands from `base`: {"ahead", "behind"} in commits."""
    out = git(["rev-list", "--left-right", "--count", f"refs/heads/{base}...refs/heads/{branch}"],
              git_dir=git_dir, check=False).split()
    if len(out) != 2 or not all(p.isdigit() for p in out):
        return {"ahead": 0, "behind": 0}
    return {"ahead": int(out[1]), "behind": int(out[0])}


def merge_preview(git_dir: Path, branch: str, other: str) -> dict[str, Any]:
    """Whether `other` merges cleanly INTO `branch`, and the conflicting paths when it does not
    (the console's guided resolve lists them, BOSSAPP-996). Nothing is written: the merge runs
    in a throwaway clone that is removed after."""
    branch_tip = branch_sha(git_dir, branch)
    other_tip = branch_sha(git_dir, other) or rev_parse(git_dir, other)
    if not branch_tip:
        raise LocalRepoError(f"There is no branch {branch!r}.")
    if not other_tip:
        raise LocalRepoError(f"There is no branch {other!r} to merge in.")
    if merge_base(git_dir, other_tip, branch_tip) == other_tip:
        return {"mergeable": True, "conflicts": [], "already": True}
    with worktree(git_dir, branch) as wt:
        # The clone copies every branch, so the other tip is already here to merge against.
        done = subprocess.run(["git", "merge", "--no-commit", "--no-ff", other_tip],
                              cwd=str(wt), capture_output=True, env=_env(), timeout=300)
        if done.returncode == 0:
            return {"mergeable": True, "conflicts": [], "already": False}
        conflicts = [p for p in git(["diff", "--name-only", "--diff-filter=U"], cwd=wt,
                                    check=False).splitlines() if p.strip()]
    return {"mergeable": False, "conflicts": sorted(conflicts), "already": False}


def restack(git_dir: Path, branch: str, merged_head: str, base: str) -> dict[str, Any]:
    """PUT A WORK BRANCH BACK ON ITS BASE AFTER ITS CHANGE SET MERGED (BOSSAPP-980).

    A squash merge writes the branch's work onto `base` as ONE new commit, so the branch's own
    commits are not in base's history: the next change set from the same branch re-proposes
    everything already merged, every shared file is an add/add conflict, and nothing committed
    to that branch can EVER merge again (helpdesk-laptop, change #2 after #1 squash-merged,
    2026-11-10). The commits made AFTER `merged_head` (the branch's head when it merged) are
    replayed onto `base` (git rebase --onto) and the branch moves there, so it proposes only
    what came after the merge — the local half of GitHubAdapter.restack_after_merge.

    Returns {"restacked", "paths", "base"} (plus "why" when it refuses). A refusal changes
    nothing: a replay that conflicts (base moved beyond the merge in a way the commits do not
    absorb) needs an agent, not a git call."""
    head_sha = branch_sha(git_dir, branch)
    base_sha = branch_sha(git_dir, base)
    if not head_sha:
        raise LocalRepoError(f"There is no branch {branch!r} to restack.")
    if not base_sha:
        raise LocalRepoError(f"There is no branch {base!r} to restack onto.")
    merged_sha = rev_parse(git_dir, merged_head) if merged_head else None
    if not merged_sha:
        return {"restacked": False, "paths": [], "why": "no merged head on record"}
    if merge_base(git_dir, base_sha, head_sha) == base_sha:
        return {"restacked": False, "paths": [], "why": "already on its base"}
    if merge_base(git_dir, merged_sha, head_sha) != merged_sha:
        return {"restacked": False, "paths": [], "why": "the merged head is not in the branch"}
    paths = sorted({p for p in git(["diff", "--name-only", f"{merged_sha}..{head_sha}"],
                                   git_dir=git_dir).splitlines() if p.strip()})
    with worktree(git_dir, branch) as wt:
        done = subprocess.run(["git", "rebase", "--onto", base_sha, merged_sha],
                              cwd=str(wt), capture_output=True, env=_env(), timeout=300)
        if done.returncode != 0:
            subprocess.run(["git", "rebase", "--abort"], cwd=str(wt), capture_output=True,
                           env=_env(), timeout=60)
            said = (done.stderr or b"").decode("utf-8", "replace").strip()[-200:]
            return {"restacked": False, "paths": paths,
                    "why": f"replaying the commits made after the merge onto {base} "
                           f"conflicted: {said}"}
        git(["push", "--quiet", "--force", "origin", f"HEAD:refs/heads/{branch}"], cwd=wt)
    return {"restacked": True, "paths": paths, "base": base,
            "head_sha": branch_sha(git_dir, branch) or ""}


def commit_parents(git_dir: Path, ref: str) -> list[str]:
    """Return parent commit SHAs for `ref`, or [] if unreadable."""
    out = git(["rev-list", "--parents", "-n", "1", ref], git_dir=git_dir, check=False).strip()
    parts = out.split()
    return parts[1:] if len(parts) > 1 else []


# ── a local project's repository ─────────────────────────────────────────────────────────────

def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


#: Stack-specific build output, added to a new project's .gitignore by its stack's first word.
#: Go builds its program into /bin/ (the Go templates say `go build -o bin/<name> .`); only
#: there, since bin/ holds source in other stacks.
STACK_GITIGNORE = {"go": "# Go: compiled programs\n/bin/\n"}


def gitignore_for(stack: Optional[str] = None) -> str:
    """A new project's .gitignore: the shared rules plus its stack's own build output."""
    word = str(stack or "").strip().split(" ", 1)[0].lower()
    return GITIGNORE + STACK_GITIGNORE.get(word, "")


def initial_files(title: str, description: str = "", stack: Optional[str] = None
                  ) -> dict[str, str]:
    readme = f"# {title.strip() or 'New project'}\n"
    if description.strip():
        readme += f"\n{description.strip()}\n"
    readme += ("\nThis project's code lives on this machine, in a git repository BOSS keeps. "
               "Publish it to GitHub whenever you are ready; its whole history goes with it.\n")
    return {"README.md": readme, ".gitignore": gitignore_for(stack)}


def create(project_id: str, name: str, *, settings: Any = None, title: str = "",
           description: str = "", files: Optional[Mapping[str, Content]] = None,
           default: str = DEFAULT_BRANCH, stack: Optional[str] = None) -> dict[str, Any]:
    """A new local project's bare repository with an initial commit (README, .gitignore).
    Idempotent: an existing repository is returned as it is."""
    owner, repo = owner_for(project_id), clean_name(name)
    path = bare_path(owner, repo, settings)
    if exists(owner, repo, settings) and (existing_head := branch_sha(path, default_branch(path))):
        if not recorded_default_sha(path):
            record_default_sha(path, existing_head)
        return describe(owner, repo, settings)
    init_bare(path, default=default, marker={"project_id": project_id, "name": repo,
                                             "created_at": _now(), "origin": "new"})
    commit_files(path, default, files or initial_files(title or name, description, stack),
                 "Initial commit (BOSS)")
    return describe(owner, repo, settings)


def describe(owner: str, repo: str, settings: Any = None) -> dict[str, Any]:
    path = bare_path(owner, repo, settings)
    default = default_branch(path)
    head = branch_sha(path, default)
    return {"host": "local", "owner": owner, "repo": repo, "full_name": f"{owner}/{repo}",
            "path": str(path), "default_branch": default, "head_sha": head,
            "branches": branches(path) if head else [], "marker": marker_of(path)}


def delete_project_repos(project_id: str, settings: Any = None) -> bool:
    """Remove every bare repository of a project (Delete project). True when something went."""
    target = project_dir(project_id, settings)
    base = root(settings).resolve()
    try:
        resolved = target.resolve()
    except OSError:
        return False
    if base not in resolved.parents or resolved.name in (MIRRORS, ""):
        raise LocalRepoError("Refusing to delete outside the local repository root.")
    if not resolved.exists():
        return False
    shutil.rmtree(resolved)
    return True


# ── importing code that already exists ───────────────────────────────────────────────────────

def _has_history(source: Path) -> bool:
    if not (source / ".git").exists():
        return False
    return bool(git(["rev-parse", "--verify", "--quiet", "HEAD"], cwd=source, check=False).strip())


def import_tree(project_id: str, name: str, source: Path, *, settings: Any = None,
                keep_history: bool = True, default: Optional[str] = None,
                origin: str = "folder") -> dict[str, Any]:
    """A local repository from an existing folder. A folder with git history keeps all of it
    (every branch and tag; its remotes are not copied, and the folder itself is never written);
    a folder without history becomes one initial commit of its files, without dependencies,
    build output or a local .env."""
    source = Path(source)
    if not source.is_dir():
        raise LocalRepoError(f"There is no folder {source}.")
    owner, repo = owner_for(project_id), clean_name(name)
    path = bare_path(owner, repo, settings)
    if exists(owner, repo, settings):
        raise LocalRepoError(f"{owner}/{repo} already exists.")
    path.parent.mkdir(parents=True, exist_ok=True)
    marker = {"project_id": project_id, "name": repo, "created_at": _now(), "origin": origin,
              "source": str(source)}
    if keep_history and _has_history(source):
        remote = git(["remote", "get-url", "origin"], cwd=source, check=False).strip()
        git(["clone", "--bare", "--quiet", "--no-hardlinks", file_url(source), str(path)])
        git(["remote", "remove", "origin"], git_dir=path, check=False)
        if default:
            git(["symbolic-ref", "HEAD", f"refs/heads/{default}"], git_dir=path)
        marker.update({"history": "kept", "source_remote": re.sub(r"^(\w+://)[^/@]*@", r"\1", remote)
                       if remote else None})
        default_head = branch_sha(path, default or default_branch(path))
        if default_head:
            marker["default_branch_sha"] = default_head
        (path / MARKER).write_text(json.dumps(marker, indent=2) + "\n", encoding="utf-8")
        return describe(owner, repo, settings)
    init_bare(path, default=default or DEFAULT_BRANCH, marker={**marker, "history": "new"})
    with tempfile.TemporaryDirectory(prefix="boss-import-") as tmp:
        excludes = Path(tmp) / "exclude"
        excludes.write_text("\n".join(IMPORT_EXCLUDES) + "\n", encoding="utf-8")
        env = {"GIT_INDEX_FILE": str(Path(tmp) / "index"), "GIT_WORK_TREE": str(source)}
        git(["-c", f"core.excludesFile={excludes}", "add", "-A", "."], git_dir=path, cwd=source, env=env)
        tree = git(["write-tree"], git_dir=path, env=env).strip()
    sha = git(["commit-tree", tree, "-m", "Initial import (BOSS)"], git_dir=path).strip()
    git(["update-ref", f"refs/heads/{default or DEFAULT_BRANCH}", sha, _ZERO], git_dir=path)
    record_default_sha(path, sha)
    return describe(owner, repo, settings)


# ── pushing and mirroring (publish, and GitHub outages) ──────────────────────────────────────

def push(git_dir: Path, url: str, refspecs: Iterable[str], *, env: Optional[Mapping[str, str]] = None,
         timeout: int = 600) -> str:
    return git(["push", "--porcelain", url, *refspecs], git_dir=git_dir, env=env, timeout=timeout)


@contextlib.contextmanager
def mirror_lock(path: Path, *, wait: float = 300.0):
    """ONE FETCH AT A TIME PER MIRROR, across processes (the API's reads and the worker's builds):
    an exclusive lock on `<path>.lock`. Yields True once held, or False when `wait` seconds pass
    first (the caller decides whether the copy it has will do)."""
    import fcntl
    import time

    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(f"{path}.lock", "a+")  # noqa: SIM115 — held for the with-block
    held = False
    try:
        deadline = time.monotonic() + max(0.0, wait)
        while True:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                held = True
                break
            except OSError:
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.1)
        yield held
    finally:
        if held:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()


def ensure_mirror(owner: str, repo: str, url: str, *, settings: Any = None,
                  env: Optional[Mapping[str, str]] = None, timeout: int = 300,
                  path: Optional[Path] = None, lock: bool = True) -> Path:
    """The GitHub repository's bare mirror here, brought up to date (every branch and tag).
    Raises when GitHub cannot be reached; the mirror keeps what it had. `path` names another
    mirror of it (the repo API keeps one per binding); `lock` holds mirror_lock while fetching
    (False only for a caller already holding it)."""
    path = path or mirror_path(owner, repo, settings)
    if lock:
        with mirror_lock(path, wait=timeout) as held:
            if not held:
                raise LocalRepoError(f"git fetch took longer than {timeout}s (another fetch of "
                                     "this mirror is running).")
            return ensure_mirror(owner, repo, url, settings=settings, env=env, timeout=timeout,
                                 path=path, lock=False)
    if not (path / "HEAD").is_file():
        init_bare(path, marker={"mirror_of": f"{owner}/{repo}", "created_at": _now()})
    git(["fetch", "--quiet", "--prune", url, "+refs/heads/*:refs/heads/*", "+refs/tags/*:refs/tags/*"],
        git_dir=path, env=env, timeout=timeout)
    remote_head = git(["ls-remote", "--symref", url, "HEAD"], git_dir=path, env=env, check=False,
                      timeout=min(60, timeout))
    found = re.search(r"ref: refs/heads/(\S+)\s+HEAD", remote_head or "")
    if found:
        git(["symbolic-ref", "HEAD", f"refs/heads/{found.group(1)}"], git_dir=path)
    update_marker(path, fetched_at=_now())
    return path


__all__ = [
    "LocalMergeConflict", "LocalRepoError", "OWNER_PREFIX", "bare_path", "branch_exists",
    "branch_sha", "branches", "changed_files", "clean_name", "commit_files", "commits_between",
    "counts", "create", "default_branch", "mirror_lock", "delete_project_repos", "describe", "diff",
    "ensure_branch", "ensure_mirror", "exists", "file_url", "git", "git_available",
    "import_tree", "init_bare", "is_local", "is_local_owner", "list_paths", "merge",
    "merge_preview", "mirror_path", "owner_for", "project_of", "push", "read_file",
    "rev_parse", "root",
]
