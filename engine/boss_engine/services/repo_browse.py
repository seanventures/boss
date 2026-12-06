"""REPO BROWSE (BOSSAPP-1576): a project's repository at ANY ref, one implementation for the API
and for the agents' source tools.

Before this, a repository could be read only through a change (the PR review page's tree and
file, at that change's head) or as the default branch's commit list. The agents' tools
(`list_source`, `read_code`, `search_code`, `git_history`) read a checkout directly and had no
route, and blame existed nowhere. Now:

    refs()                         branches and tags
    tree(ref, path)                one directory at a ref
    file(ref, path)                one file at a ref (binary and large files are described, not sent)
    history(ref, path)             the commits touching a path (file history), or a branch's log
    blame(ref, path)               per line: the commit, its author and date
    compare(base, head)            commits and files between two refs, and the unified diff
    search / list_files / read_file / read_lines
                                   the reads the source tools make, on a git snapshot OR a checkout

ONE IMPLEMENTATION, TWO STORAGES. A read goes through a Snapshot: `GitSnapshot` reads git objects
at a resolved commit (the API: a bare repository has no working tree, and an object read cannot
leave the repository), `WorkTreeSnapshot` reads files under a checkout (the tools: BOSS's own
image has no `.git`). Listing, reading and searching are written once, over either.

WHERE THE GIT DIRECTORY COMES FROM is a provider, picked by the binding's host: `local` (BOSS's
own bare repository) and `github` (the repository's bare mirror, the one builds already keep
under local_repo.mirror_path, refreshed with the binding's credential). A Bitbucket provider
registers in PROVIDERS the same way, its mirror fetched through repo_host.git_access.

SAFETY. A ref is a name (check_ref): no option-shaped, range or reflog syntax reaches git, and
it must resolve to a commit. A path is relative and stays inside (check_path): no `..`, no
absolute path, no NUL, no `.git`; object reads look the path up in the tree with `ls-tree`
(never `<rev>:<path>` syntax), and checkout reads resolve symlinks before opening (safe_path).
Files over FILE_CAP_BYTES and binaries are described with their size, never sent; diffs,
trees, logs and searches are capped and say when they were cut.
"""
from __future__ import annotations

import fnmatch
import os
import re
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

from sqlalchemy import text

from . import local_repo
from .local_review import FILE_CAP_BYTES, language_of

#: Never worth listing or searching, always huge, and they bury the answer.
SKIP_DIRS = frozenset({".git", "node_modules", "__pycache__", ".next", ".venv", "dist", "build",
                       ".mypy_cache", ".pytest_cache", "browsers", "pw-browsers"})
#: A file the search reads; bigger ones are skipped.
SEARCH_FILE_BYTES = 400_000
#: Entries one directory listing returns.
TREE_CAP = 2000
#: Commits one history page returns.
HISTORY_CAP = 100
#: Commits a compare lists, files it lists, and characters of unified diff it returns.
COMPARE_COMMITS_CAP = 250
COMPARE_FILES_CAP = 1000
DIFF_CAP = 400_000
#: Seconds a GitHub mirror is trusted before the next read fetches it again.
MIRROR_TTL_SECONDS = 60
#: Bytes git reads to decide "binary" (git's own heuristic: a NUL in the first 8000).
_BINARY_PROBE = 8000

_REF = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._/\-]{0,249}$")
_SHA = re.compile(r"^[0-9a-f]{7,40}$")


class RepoBrowseError(ValueError):
    """A refusal in words, with the HTTP status a route answers with."""

    def __init__(self, message: str, status: int = 422, error: str = "repo_refused"):
        super().__init__(message)
        self.status = status
        self.error = error

    def body(self) -> dict[str, Any]:
        return {"error": self.error, "message": str(self)}


# ── what a caller may name ────────────────────────────────────────────────────────────────────

def check_ref(ref: Any) -> str:
    """A branch, tag or commit NAME. Refused: anything git would read as an option (`-x`), a
    range (`a..b`), a reflog or revision expression (`@{`, `~`, `^`, `:`), whitespace and control
    characters, and what git itself refuses as a ref name (`//`, a trailing `/` or `.lock`)."""
    raw = str(ref or "").strip()
    if (not raw or not _REF.match(raw) or ".." in raw or "//" in raw or "/." in raw
            or raw.endswith(("/", ".", ".lock"))):
        shown = raw[:60] if raw.isprintable() else "that"
        raise RepoBrowseError(f"{shown!r} is not a branch, tag or commit name.", 422, "bad_ref")
    return raw


def check_path(path: Any, *, allow_root: bool = False) -> str:
    """A path inside the repository, normalised ("" is the root when `allow_root`). Refused in
    words: an absolute path, `..` or `.` segments, NUL and control characters, backslashes, and
    git's own directory."""
    raw = str(path if path is not None else "").strip()
    if allow_root:
        raw = raw.rstrip("/")
        if raw in ("", "."):
            return ""
    if (not raw or raw.startswith("/") or "\\" in raw
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw)):
        raise RepoBrowseError("Give a path relative to the repository root.", 422, "bad_path")
    segments = raw.split("/")
    if any(s in ("..", ".") for s in segments):
        raise RepoBrowseError("A path cannot leave the repository.", 422, "bad_path")
    parts = [s for s in segments if s]
    if parts and parts[0] == ".git":
        raise RepoBrowseError("A path cannot leave the repository.", 422, "bad_path")
    return "/".join(parts)


def safe_path(rel: str, root: str) -> Optional[str]:
    """`rel` resolved under the checkout `root`, or None if it escapes. The check is on the
    RESOLVED path, so `../../etc/passwd` and a symlink out are both caught — a prefix check on
    the raw string is not the same test."""
    candidate = os.path.realpath(os.path.join(root, (rel or "").lstrip("/")))
    real = os.path.realpath(root)
    return candidate if candidate == real or candidate.startswith(real + os.sep) else None


def deepen(root: str, depth: int = 200) -> None:
    """Give a shallow checkout enough history to answer a question about the past.

    Best-effort by design: history is an ENRICHMENT of an answer that a stale or shallow
    checkout can still mostly give, so a failure here must never turn into a failed read."""
    try:
        if not os.path.isfile(os.path.join(root, ".git", "shallow")):
            return
        subprocess.run(["git", "-C", root, "fetch", f"--depth={depth}"],
                       capture_output=True, timeout=120)
    except Exception:  # noqa: BLE001
        pass


def _skipped(rel: str, under: str = "") -> bool:
    """A file inside a SKIP_DIRS folder below `under` (a folder asked for by name is read)."""
    tail = rel[len(under) + 1:] if under and rel.startswith(under + "/") else rel
    return any(part in SKIP_DIRS for part in tail.split("/")[:-1])


def _iso(epoch: str, tz: str) -> Optional[str]:
    try:
        sign = -1 if tz.startswith("-") else 1
        offset = timedelta(hours=int(tz[1:3]), minutes=int(tz[3:5])) * sign
        return datetime.fromtimestamp(int(epoch), tz=timezone(offset)).isoformat()
    except (ValueError, IndexError):
        return None


def _is_binary(data: bytes) -> bool:
    return b"\x00" in data[:_BINARY_PROBE]


def _lines_in(body: str) -> int:
    return body.count("\n") + (0 if body.endswith("\n") or not body else 1)


# ── snapshots: the same reads over git objects or a checkout ──────────────────────────────────

class WorkTreeSnapshot:
    """Files under a checkout (or an image's source, which has no `.git`)."""

    kind = "worktree"

    def __init__(self, root: str):
        self.root = os.path.realpath(root)

    def is_dir(self, rel: str) -> bool:
        full = safe_path(rel, self.root)
        return full is not None and os.path.isdir(full)

    def files(self, rel: str = "") -> Iterator[tuple[str, int]]:
        base = safe_path(rel, self.root)
        if base is None:
            return
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
            for name in sorted(filenames):
                full = os.path.join(dirpath, name)
                if os.path.islink(full) and safe_path(os.path.relpath(full, self.root),
                                                      self.root) is None:
                    continue                                  # a symlink out of the checkout
                try:
                    size = os.path.getsize(full)
                except OSError:
                    continue
                yield os.path.relpath(full, self.root), size

    def size(self, rel: str) -> Optional[int]:
        full = safe_path(rel, self.root)
        if full is None or not os.path.isfile(full):
            return None
        try:
            return os.path.getsize(full)
        except OSError:
            return None

    def read(self, rel: str) -> Optional[bytes]:
        # A symlink inside the checkout pointing out of it resolves outside: never opened.
        full = safe_path(rel, self.root)
        if full is None or not os.path.isfile(full):
            return None
        try:
            with open(full, "rb") as fh:
                return fh.read()
        except OSError:
            return None


class GitSnapshot:
    """The tree of one commit, read as git objects: nothing outside the repository is reachable."""

    kind = "git"

    def __init__(self, repo: "GitRepo", sha: str):
        self.repo = repo
        self.sha = sha
        self._index: Optional[dict[str, tuple[str, str, int]]] = None
        self._batch: Optional[subprocess.Popen] = None

    def _all(self) -> dict[str, tuple[str, str, int]]:
        """path → (type, oid, size) for every blob of the commit (one ls-tree)."""
        if self._index is None:
            out = self.repo.git(["ls-tree", "--full-tree", "-r", "-l", "-z", self.sha], raw=True)
            index: dict[str, tuple[str, str, int]] = {}
            for entry in out.split(b"\x00"):
                if not entry:
                    continue
                meta, _, name = entry.partition(b"\t")
                fields = meta.split()
                if len(fields) < 4:
                    continue
                kind, oid, size = fields[1].decode(), fields[2].decode(), fields[3].decode()
                path = name.decode("utf-8", "surrogateescape")
                index[path] = (kind, oid, int(size) if size.isdigit() else 0)
            self._index = index
        return self._index

    def is_dir(self, rel: str) -> bool:
        if not rel:
            return True
        return self.repo.entry(self.sha, rel).get("type") == "tree"

    def files(self, rel: str = "") -> Iterator[tuple[str, int]]:
        prefix = rel + "/" if rel else ""
        for path, (kind, _oid, size) in sorted(self._all().items()):
            if kind == "blob" and path.startswith(prefix):
                yield path, size

    def size(self, rel: str) -> Optional[int]:
        got = self._all().get(rel)
        return got[2] if got and got[0] == "blob" else None

    def read(self, rel: str) -> Optional[bytes]:
        got = self._all().get(rel)
        if not got or got[0] != "blob":
            return None
        if self._batch is not None:
            return self._batch_read(got[1])
        return self.repo.git(["cat-file", "blob", got[1]], raw=True)

    # A search reads every blob: one `cat-file --batch` process for all of them, not one each.

    def __enter__(self) -> "GitSnapshot":
        self._batch = subprocess.Popen(
            ["git", "--git-dir", str(self.repo.git_dir), "cat-file", "--batch"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=local_repo._env())  # noqa: SLF001 — git without the machine's own config
        return self

    def __exit__(self, *exc: Any) -> None:
        proc, self._batch = self._batch, None
        if proc is not None:
            try:
                proc.stdin.close()  # type: ignore[union-attr]
                proc.wait(timeout=10)
            except Exception:  # noqa: BLE001
                proc.kill()

    def _batch_read(self, oid: str) -> Optional[bytes]:
        proc = self._batch
        proc.stdin.write(oid.encode() + b"\n")  # type: ignore[union-attr]
        proc.stdin.flush()  # type: ignore[union-attr]
        header = proc.stdout.readline().split()  # type: ignore[union-attr]
        if len(header) < 3 or header[1] == b"missing":
            return None
        data = proc.stdout.read(int(header[2]))  # type: ignore[union-attr]
        proc.stdout.read(1)  # type: ignore[union-attr]
        return data


Snapshot = Any  # WorkTreeSnapshot | GitSnapshot


def list_files(snap: Snapshot, path: str = "", glob: Optional[str] = None,
               limit: int = 200) -> tuple[list[dict[str, Any]], bool]:
    """Every file under `path` (recursive, SKIP_DIRS left out): [{file, bytes}], truncated."""
    files: list[dict[str, Any]] = []
    for rel, size in snap.files(path):
        if _skipped(rel, path) or (glob and not fnmatch.fnmatch(rel.rsplit("/", 1)[-1], glob)):
            continue
        files.append({"file": rel, "bytes": size})
        if len(files) >= limit:
            return files, True
    return files, False


def search(snap: Snapshot, rx: "re.Pattern[str]", path: str = "", glob: Optional[str] = None,
           limit: int = 40, max_bytes: int = SEARCH_FILE_BYTES) -> tuple[list[dict[str, Any]], bool]:
    """Lines matching `rx`: [{file, line, text}], truncated. Binaries and big files are skipped."""
    hits: list[dict[str, Any]] = []
    for rel, size in snap.files(path):
        if _skipped(rel, path) or size > max_bytes:
            continue
        if glob and not fnmatch.fnmatch(rel.rsplit("/", 1)[-1], glob):
            continue
        data = snap.read(rel)
        if data is None or _is_binary(data):
            continue
        for n, line in enumerate(data.decode("utf-8", "ignore").splitlines(), 1):
            if rx.search(line):
                hits.append({"file": rel, "line": n, "text": line.rstrip()[:300]})
                if len(hits) >= limit:
                    return hits, True
    return hits, False


def read_file(snap: Snapshot, rel: str, *, cap: Optional[int] = None) -> dict[str, Any]:
    """One file: its size, language, and its text unless it is binary or over `cap` (default
    FILE_CAP_BYTES)."""
    cap = FILE_CAP_BYTES if cap is None else cap
    size = snap.size(rel)
    if size is None:
        raise RepoBrowseError(f"There is no file {rel}.", 404, "no_file")
    out: dict[str, Any] = {"path": rel, "language": language_of(rel), "size": size}
    if size > cap:
        return {**out, "too_large": True, "binary": False, "text": None, "lines": None,
                "message": f"{rel} is {size // 1024} KB; files over {cap // 1024} KB are not "
                           "shown here."}
    data = snap.read(rel) or b""
    if _is_binary(data):
        return {**out, "binary": True, "too_large": False, "text": None, "lines": None,
                "message": f"{rel} is a binary file."}
    body = data.decode("utf-8", "replace")
    return {**out, "binary": False, "too_large": False, "text": body, "lines": _lines_in(body)}


def read_lines(view: dict[str, Any], start: Optional[int] = None, end: Optional[int] = None,
               span: int = 400) -> dict[str, Any]:
    """A line range of a read file (1-based, inclusive): what the source tools hand an agent."""
    lines = (view.get("text") or "").splitlines(keepends=True)
    total = len(lines)
    first = max(1, int(start or 1))
    last = min(total, int(end or min(total, first + span - 1)))
    return {"total_lines": total, "start": first, "end": last, "truncated": last < total,
            "content": "".join(lines[first - 1:last])}


# ── one git directory ─────────────────────────────────────────────────────────────────────────

class GitRepo:
    """Reads on one git directory: a bare repository, a mirror, or a checkout's `.git`."""

    def __init__(self, git_dir: Path, *, label: str = "", host: str = "local",
                 stale: bool = False, worktree: Optional[str] = None):
        self.git_dir = Path(git_dir)
        self.label = label
        self.host = host
        self.stale = stale
        self.worktree = worktree
        #: The project binding it was opened for (open_repo), else None.
        self.binding: Optional[dict[str, Any]] = None

    @classmethod
    def for_checkout(cls, root: str, *, label: str = "") -> "GitRepo":
        return cls(Path(root) / ".git", label=label, host="checkout", worktree=root)

    def git(self, args: list[str], *, raw: bool = False, check: bool = True,
            timeout: int = 60) -> Any:
        try:
            # Literal pathspecs: a path is a name, never a glob or `:(magic)`.
            return local_repo.git(args, git_dir=self.git_dir, raw=raw, check=check,
                                  timeout=timeout, env={"GIT_LITERAL_PATHSPECS": "1"})
        except local_repo.LocalRepoError as error:
            raise RepoBrowseError(f"git could not read {self.label or 'the repository'}: "
                                  f"{str(error)[-200:]}", 422, "git_failed") from None

    # refs ------------------------------------------------------------------------------------

    def default_branch(self) -> Optional[str]:
        out = self.git(["symbolic-ref", "--quiet", "HEAD"], check=False).strip()
        return out[len("refs/heads/"):] if out.startswith("refs/heads/") else None

    def resolve(self, ref: Any) -> str:
        """The full commit sha `ref` names (a checked name), or 404 unknown_ref."""
        name = check_ref(ref)
        candidates = [name] if self.worktree is None else [name, f"origin/{name}"]
        for candidate in candidates:
            out = self.git(["rev-parse", "--verify", "--quiet", "--end-of-options",
                            f"{candidate}^{{commit}}"], check=False).strip()
            if out:
                return out
        raise RepoBrowseError(f"There is no branch, tag or commit {name} in "
                              f"{self.label or 'this repository'}.", 404, "unknown_ref")

    def _ref_or_default(self, ref: Optional[str]) -> str:
        return ref if ref else (self.default_branch() or "HEAD")

    def refs(self, limit: int = 500) -> dict[str, Any]:
        fmt = "%(refname)%09%(objectname)%09%(*objectname)%09%(creatordate:iso-strict)%09%(subject)"
        out = self.git(["for-each-ref", f"--count={max(1, int(limit))}", "--sort=-creatordate",
                        f"--format={fmt}", "refs/heads", "refs/tags"])
        default = self.default_branch()
        branches, tags = [], []
        for line in out.splitlines():
            parts = line.split("\t", 4)
            if len(parts) < 5:
                continue
            name, sha, peeled, date, subject = parts
            if name.startswith("refs/heads/"):
                short = name[len("refs/heads/"):]
                branches.append({"name": short, "sha": sha, "date": date or None,
                                 "message": subject, "default": short == default})
            elif name.startswith("refs/tags/"):
                tags.append({"name": name[len("refs/tags/"):], "sha": peeled or sha,
                             "date": date or None, "message": subject})
        branches.sort(key=lambda b: (not b["default"],))
        return {"default_branch": default, "branches": branches, "tags": tags}

    # one entry at a commit ---------------------------------------------------------------------

    def entry(self, sha: str, rel: str) -> dict[str, Any]:
        """{type, oid, size, mode} of one path at a commit ({} when absent): an ls-tree lookup,
        so the path is never parsed as revision syntax."""
        if not rel:
            return {"type": "tree", "oid": sha, "size": None, "mode": "040000"}
        out = self.git(["ls-tree", "--full-tree", "-l", "-z", sha, "--", rel], raw=True)
        for item in out.split(b"\x00"):
            meta, _, name = item.partition(b"\t")
            fields = meta.split()
            if len(fields) >= 4 and name.decode("utf-8", "surrogateescape") == rel:
                size = fields[3].decode()
                return {"type": fields[1].decode(), "oid": fields[2].decode(),
                        "size": int(size) if size.isdigit() else None,
                        "mode": fields[0].decode()}
        return {}

    def snapshot(self, ref: Optional[str]) -> GitSnapshot:
        return GitSnapshot(self, self.resolve(self._ref_or_default(ref)))

    # the reads -----------------------------------------------------------------------------

    def tree(self, ref: Optional[str], path: Any = "") -> dict[str, Any]:
        """One directory at a ref: folders first, then files, each with its size and type
        (`blob`, `tree`, `symlink`, `submodule`)."""
        name = self._ref_or_default(ref)
        sha = self.resolve(name)
        rel = check_path(path, allow_root=True)
        found = self.entry(sha, rel)
        if not found:
            raise RepoBrowseError(f"There is no {rel} at {name}.", 404, "no_path")
        if found["type"] != "tree":
            raise RepoBrowseError(f"{rel} is a file, not a folder.", 422, "not_a_directory")
        out = self.git(["ls-tree", "--full-tree", "-l", "-z", sha]
                       + (["--", rel + "/"] if rel else []), raw=True)
        items = []
        for item in out.split(b"\x00"):
            meta, _, raw_name = item.partition(b"\t")
            fields = meta.split()
            if len(fields) < 4:
                continue
            mode, kind, oid, size = (f.decode() for f in fields[:4])
            full = raw_name.decode("utf-8", "surrogateescape")
            if mode == "120000":
                kind = "symlink"
            elif kind == "commit":
                kind = "submodule"
            items.append({"name": full.rsplit("/", 1)[-1], "path": full, "type": kind,
                          "size": int(size) if size.isdigit() else None, "mode": mode, "oid": oid})
        items.sort(key=lambda i: (i["type"] != "tree", i["name"].lower()))
        truncated = len(items) > TREE_CAP
        return {"ref": name, "sha": sha, "path": rel, "items": items[:TREE_CAP],
                "truncated": truncated}

    def file(self, ref: Optional[str], path: Any) -> dict[str, Any]:
        """One file at a ref. Over FILE_CAP_BYTES or binary: described, `text` None."""
        name = self._ref_or_default(ref)
        sha = self.resolve(name)
        rel = check_path(path)
        found = self.entry(sha, rel)
        if not found:
            raise RepoBrowseError(f"There is no file {rel} at {name}.", 404, "no_file")
        base = {"ref": name, "sha": sha, "path": rel, "mode": found["mode"],
                "blob_sha": found["oid"], "language": language_of(rel)}
        if found["type"] == "tree":
            raise RepoBrowseError(f"{rel} is a folder.", 422, "is_directory")
        if found["type"] == "commit":
            return {**base, "size": None, "submodule": True, "binary": False, "too_large": False,
                    "text": None, "lines": None, "message": f"{rel} is a submodule at "
                                                            f"{found['oid'][:7]}."}
        view = read_file(GitSnapshot(self, sha), rel)
        if found["mode"] == "120000":
            view["symlink"] = True
        return {**base, **view}

    def history(self, ref: Optional[str], path: Any = "", *, limit: int = 30, skip: int = 0,
                search: Optional[str] = None) -> dict[str, Any]:
        """The commits reachable from `ref` that touch `path` (a file follows its renames),
        newest first; `search` keeps those whose change adds or removes that string (-S)."""
        name = self._ref_or_default(ref)
        sha = self.resolve(name)
        rel = check_path(path, allow_root=True)
        limit = max(1, min(int(limit or 30), HISTORY_CAP))
        skip = max(0, int(skip or 0))
        args = ["log", f"--max-count={limit + 1}", f"--skip={skip}",
                "--format=%H%x1f%P%x1f%an%x1f%aI%x1f%s%x1e"]
        if search:
            needle = str(search)
            if "\x00" in needle or len(needle) > 200:
                raise RepoBrowseError("Search for at most 200 characters.", 422, "bad_search")
            args += ["-S", needle]
        is_file = bool(rel) and self.entry(sha, rel).get("type") == "blob"
        if is_file:
            args.append("--follow")
        args += [sha, "--"] + ([rel] if rel else [])
        items = []
        for record in self.git(args).split("\x1e"):
            parts = record.strip("\n").split("\x1f")
            if len(parts) < 5:
                continue
            commit, parents, author, date, subject = parts
            items.append({"sha": commit, "short": commit[:7], "parents": parents.split(),
                          "author": author, "date": date, "message": subject})
        more = len(items) > limit
        return {"ref": name, "sha": sha, "path": rel, "items": items[:limit], "skip": skip,
                "has_more": more, "next_skip": skip + limit if more else None}

    def blame(self, ref: Optional[str], path: Any) -> dict[str, Any]:
        """Per line of a file at a ref: the commit that last changed it, its author and date."""
        name = self._ref_or_default(ref)
        sha = self.resolve(name)
        rel = check_path(path)
        found = self.entry(sha, rel)
        if not found:
            raise RepoBrowseError(f"There is no file {rel} at {name}.", 404, "no_file")
        if found["type"] != "blob":
            raise RepoBrowseError(f"{rel} is not a file.", 422, "not_a_file")
        size = int(found.get("size") or 0)
        if size > FILE_CAP_BYTES:
            raise RepoBrowseError(f"{rel} is {size // 1024} KB; blame reads files up to "
                                  f"{FILE_CAP_BYTES // 1024} KB.", 422, "too_large")
        head = self.git(["cat-file", "blob", found["oid"]], raw=True)[:_BINARY_PROBE]
        if _is_binary(head):
            raise RepoBrowseError(f"{rel} is a binary file; it has no lines to blame.", 422,
                                  "binary")
        out = self.git(["blame", "--porcelain", sha, "--", rel], raw=True, timeout=120)
        commits: dict[str, dict[str, Any]] = {}
        lines: list[dict[str, Any]] = []
        current: Optional[str] = None
        orig = 0
        meta: dict[str, str] = {}
        for raw_line in out.split(b"\n"):
            if raw_line.startswith(b"\t"):
                info = commits.setdefault(current or "", {})
                if not info.get("author"):
                    info.update({"author": meta.get("author", ""),
                                 "date": _iso(meta.get("author-time", ""),
                                              meta.get("author-tz", "+0000")),
                                 "message": meta.get("summary", ""),
                                 "boundary": "boundary" in meta})
                lines.append({"line": len(lines) + 1, "sha": current, "orig_line": orig,
                              "author": info["author"], "date": info["date"],
                              "content": raw_line[1:].decode("utf-8", "replace")})
                meta = {}
                continue
            words = raw_line.decode("utf-8", "replace").split(" ", 1)
            if len(words[0]) == 40 and _SHA.match(words[0]):
                current = words[0]
                nums = words[1].split() if len(words) > 1 else []
                orig = int(nums[0]) if nums and nums[0].isdigit() else 0
                meta = {}
            elif words[0]:
                meta[words[0]] = words[1] if len(words) > 1 else ""
        ranges: list[dict[str, Any]] = []
        for line in lines:
            if ranges and ranges[-1]["sha"] == line["sha"] and ranges[-1]["end"] == line["line"] - 1:
                ranges[-1]["end"] = line["line"]
            else:
                ranges.append({"sha": line["sha"], "start": line["line"], "end": line["line"]})
        return {"ref": name, "sha": sha, "path": rel, "language": language_of(rel),
                "lines": lines, "commits": commits, "ranges": ranges}

    def compare(self, base: Any, head: Any) -> dict[str, Any]:
        """What `head` has that `base` does not, as GitHub's compare reads it: commits base..head,
        the files and unified diff since their merge base, and how far each is ahead."""
        base_sha, head_sha = self.resolve(base), self.resolve(head)
        merge_base = self.git(["merge-base", base_sha, head_sha], check=False).strip() or None
        since = merge_base or base_sha
        counts = self.git(["rev-list", "--left-right", "--count", f"{base_sha}...{head_sha}"],
                          check=False).split()
        behind, ahead = (int(counts[0]), int(counts[1])) if len(counts) == 2 else (0, 0)
        log = self.git(["log", f"--max-count={COMPARE_COMMITS_CAP}",
                        "--format=%H%x1f%an%x1f%aI%x1f%s%x1e", f"{base_sha}..{head_sha}"])
        commits = []
        for record in log.split("\x1e"):
            parts = record.strip("\n").split("\x1f")
            if len(parts) == 4:
                commits.append({"sha": parts[0], "short": parts[0][:7], "author": parts[1],
                                "date": parts[2], "message": parts[3]})
        status: dict[str, dict[str, Any]] = {}
        tokens = self.git(["diff", "--name-status", "-z", "-M", since, head_sha]).split("\x00")
        i = 0
        while i < len(tokens):
            code = tokens[i][:1]
            if not code:
                i += 1
                continue
            if code in "RC" and i + 2 < len(tokens):
                old, new, i = tokens[i + 1], tokens[i + 2], i + 3
            else:
                old, new, i = None, tokens[i + 1] if i + 1 < len(tokens) else "", i + 2
            kind = {"A": "added", "D": "removed", "R": "renamed", "C": "copied"}.get(code,
                                                                                  "modified")
            status[new] = {"status": kind, "previous_path": old}
        files = []
        tokens = self.git(["diff", "--numstat", "-z", "-M", since, head_sha]).split("\x00")
        i = 0
        while i < len(tokens):
            parts = tokens[i].split("\t")
            if len(parts) < 3:
                i += 1
                continue
            add, rem, path = parts[0], parts[1], parts[2]
            if path == "" and i + 2 < len(tokens):          # a rename: old and new follow
                path, i = tokens[i + 2], i + 3
            else:
                i += 1
            info = status.get(path, {"status": "modified", "previous_path": None})
            files.append({"path": path, **info, "binary": add == "-" and rem == "-",
                          "additions": int(add) if add.isdigit() else 0,
                          "deletions": int(rem) if rem.isdigit() else 0})
        diff = self.git(["diff", "--no-color", "-M", since, head_sha], timeout=120)
        return {"base": str(base), "head": str(head), "base_sha": base_sha, "head_sha": head_sha,
                "merge_base": merge_base, "ahead": ahead, "behind": behind,
                "commits": commits, "commits_truncated": ahead > len(commits),
                "files": files[:COMPARE_FILES_CAP], "files_truncated": len(files) > COMPARE_FILES_CAP,
                "diff": diff[:DIFF_CAP], "diff_truncated": len(diff) > DIFF_CAP}

    def search(self, ref: Optional[str], pattern: str, path: Any = "", glob: Optional[str] = None,
               limit: int = 40) -> dict[str, Any]:
        try:
            rx = re.compile(pattern)
        except re.error as error:
            raise RepoBrowseError(f"That is not a valid pattern: {error}.", 422,
                                  "bad_pattern") from None
        rel = check_path(path, allow_root=True)
        limit = max(1, min(int(limit or 40), 200))
        with self.snapshot(ref) as snap:
            hits, truncated = search(snap, rx, rel, glob, limit)
        return {"ref": self._ref_or_default(ref), "sha": snap.sha, "path": rel,
                "matches": hits, "truncated": truncated}


# ── which repository: the project's bindings, one provider per host ──────────────────────────

def bindings(c: Any, project_id: str) -> list[dict[str, Any]]:
    """The project's active repository bindings, the primary first."""
    return [dict(r) for r in c.execute(text(
        "SELECT id, full_name, owner, name, COALESCE(host, 'github') AS host, role, "
        "default_branch FROM github_repository_bindings WHERE project_id = :p AND "
        "status = 'active' ORDER BY (role = 'primary') DESC, created_at"),
        {"p": project_id}).mappings()]


def binding_for(c: Any, project_id: str, repo: Optional[str] = None) -> dict[str, Any]:
    """The binding `repo` names (its id or owner/name), else the project's primary. A repository
    the project has not bound is refused: a broad token is not authority to read it here."""
    rows = bindings(c, project_id)
    if repo:
        wanted = str(repo).strip().lower()
        rows = [r for r in rows if str(r["id"]).lower() == wanted
                or str(r["full_name"]).lower() == wanted]
        if not rows:
            raise RepoBrowseError("That repository is not bound to this project.", 404,
                                  "repository_not_bound")
    if not rows:
        raise RepoBrowseError("This project has no repository yet.", 404, "no_repository")
    return rows[0]


def _local_provider(c: Any, settings: Any, project_id: str, row: dict[str, Any]) -> GitRepo:
    git_dir = local_repo.bare_path(row["owner"], row["name"], settings)
    if not (git_dir / "HEAD").is_file():
        raise RepoBrowseError(f"{row['full_name']} has no repository on this machine yet.", 404,
                              "no_repository")
    return GitRepo(git_dir, label=row["full_name"], host="local")


def github_mirror_access(c: Any, settings: Any, project_id: str, owner: str,
                         name: str) -> tuple[str, dict[str, str]]:
    """(url, env) to fetch the repository with the binding's own credential (the token rides in
    git's environment, never in the URL or on disk). Tests replace this function."""
    from ..identity import github_urls
    from .github_connections import github_access_for
    from .github_outage import access_for

    token, api_base = github_access_for(c, settings, project_id, owner, name)
    return access_for(None, owner, name, token, web_base=github_urls.web_base_for(api_base))


def _mirror_fresh(git_dir: Path) -> bool:
    fetched = local_repo.marker_of(git_dir).get("fetched_at") if (git_dir / "HEAD").is_file() \
        else None
    if not fetched:
        return False
    try:
        at = datetime.fromisoformat(str(fetched).replace("Z", "+00:00"))
    except ValueError:
        return False
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - at < timedelta(seconds=MIRROR_TTL_SECONDS)


def _github_provider(c: Any, settings: Any, project_id: str, row: dict[str, Any]) -> GitRepo:
    """The repository's bare mirror (every branch and tag), fetched when older than
    MIRROR_TTL_SECONDS. GitHub down: the mirror answers as it was, marked `stale`."""
    from .github_outage import refresh_mirror

    owner, name = row["owner"], row["name"]
    git_dir = local_repo.mirror_path(owner, name, settings)
    stale = False
    if not _mirror_fresh(git_dir):
        url, env = github_mirror_access(c, settings, project_id, owner, name)
        got = refresh_mirror(settings, owner, name, url=url, env=env, timeout=300)
        if not got.get("ok"):
            if not (git_dir / "HEAD").is_file():
                raise RepoBrowseError(f"{row['full_name']} could not be fetched, and there is no "
                                      "copy here yet.", 503, "repository_unreachable")
            stale = True
    return GitRepo(git_dir, label=row["full_name"], host="github", stale=stale)


#: How each host's repository is opened. A Bitbucket (or GitLab) binding is one more entry: a
#: function that returns a GitRepo over its mirror; every read above works on it unchanged.
PROVIDERS: dict[str, Callable[[Any, Any, str, dict[str, Any]], GitRepo]] = {
    "local": _local_provider,
    "github": _github_provider,
}


def open_repo(c: Any, settings: Any, project_id: str, repo: Optional[str] = None) -> GitRepo:
    """The project's repository (`repo`: a binding id or owner/name; default its primary)."""
    row = binding_for(c, project_id, repo)
    host = str(row.get("host") or "github").lower()
    if local_repo.is_local_owner(row.get("owner")):
        host = "local"
    provider = PROVIDERS.get(host)
    if provider is None:
        raise RepoBrowseError(f"Browsing a {host} repository is not supported yet.", 501,
                              "host_not_supported")
    found = provider(c, settings, project_id, row)
    found.binding = {"id": row["id"], "full_name": row["full_name"], "host": host,
                     "role": row.get("role")}
    return found


def described(repo: GitRepo, body: dict[str, Any]) -> dict[str, Any]:
    """A read's answer, with which repository it read and whether that copy may be behind."""
    return {"repository": repo.binding or {"full_name": repo.label},
            "stale": repo.stale, **body}


__all__ = [
    "COMPARE_COMMITS_CAP", "DIFF_CAP", "FILE_CAP_BYTES", "GitRepo", "GitSnapshot", "HISTORY_CAP",
    "PROVIDERS", "RepoBrowseError", "SKIP_DIRS", "TREE_CAP", "WorkTreeSnapshot", "binding_for",
    "bindings", "check_path", "check_ref", "deepen", "described", "list_files", "open_repo",
    "read_file", "read_lines", "safe_path", "search",
]
