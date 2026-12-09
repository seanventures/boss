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
#: Bytes of `ls-tree -r` a recursive tree reads: TREE_CAP entries of ordinary path length, and
#: the bound on a monorepo's whole listing (the rest is "truncated"; Go to file says so).
TREE_BYTES = 1_000_000
#: Commits one history page returns.
HISTORY_CAP = 100
#: Commits a compare lists, files it lists, and characters of unified diff it returns.
COMPARE_COMMITS_CAP = 250
COMPARE_FILES_CAP = 1000
DIFF_CAP = 400_000
#: The whole of one search: seconds, and bytes of file content read.
SEARCH_TIME_BUDGET = 5.0
SEARCH_BYTE_BUDGET = 50_000_000
#: Bytes of name-status / numstat output a compare reads.
COMPARE_LIST_BYTES = 4_000_000
#: Seconds a GitHub mirror is trusted before the next read fetches it again.
MIRROR_TTL_SECONDS = 60
#: Bytes git reads to decide "binary" (git's own heuristic: a NUL in the first 8000).
_BINARY_PROBE = 8000

#: Git's empty tree: the base a repository's first commit is compared against (its whole tree is
#: what it added). Git knows this object without it being stored.
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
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


def _previous(raw: str) -> dict[str, Optional[str]]:
    """git blame --porcelain's `previous <sha> <path>`: the commit before this one that touched
    the file, and the file's path there. {previous_sha, previous_path}, both None without one."""
    sha, _, path = str(raw or "").partition(" ")
    if not _SHA.match(sha) or not path:
        return {"previous_sha": None, "previous_path": None}
    if path.startswith('"') and path.endswith('"'):
        # A quoted name (git's C-style quoting for unusual characters): unquoted once.
        try:
            path = (path[1:-1].encode("latin-1", "backslashreplace").decode("unicode_escape")
                    .encode("latin-1").decode("utf-8"))
        except (UnicodeError, ValueError):
            return {"previous_sha": sha, "previous_path": None}
    return {"previous_sha": sha, "previous_path": path}


_STAT = re.compile(r"(\d+) files? changed(?:, (\d+) insertions?\(\+\))?(?:, (\d+) deletions?\(-\))?")


def shortstat(text_: str) -> dict[str, int]:
    """{files, additions, deletions} from git's --shortstat line (a commit's size, W3c "+31 −4");
    an empty commit (a merge with no change of its own) is 0 · 0 · 0."""
    m = _STAT.search(text_ or "")
    if not m:
        return {"files": 0, "additions": 0, "deletions": 0}
    return {"files": int(m.group(1)), "additions": int(m.group(2) or 0),
            "deletions": int(m.group(3) or 0)}


def _is_binary(data: bytes) -> bool:
    return b"\x00" in data[:_BINARY_PROBE]


#: Extra bytes read past a cap so a credential straddling it is still whole when masked.
_MASK_MARGIN = 8192


def cut_at_line(body: str, cap: int) -> tuple[str, bool]:
    """`body` cut at the last line end within `cap` characters (a line is shown whole or not at
    all, so a credential on it is never shown by its prefix)."""
    if len(body) <= cap:
        return body, False
    head = body[:cap]
    end = head.rfind("\n")
    return (head[:end + 1] if end >= 0 else ""), True


def _masked_head(body: str, cap: int) -> tuple[str, bool]:
    """MASK, THEN CUT: the text masked whole, then cut at the last line end within `cap`, so a
    credential is never shown by a prefix the masker could not recognise."""
    return cut_at_line(_masked(body), cap)


def _lines_in(body: str) -> int:
    return body.count("\n") + (0 if body.endswith("\n") or not body else 1)


# ── snapshots: the same reads over git objects or a checkout ──────────────────────────────────

class WorkTreeSnapshot:
    """Files under a checkout (or an image's source, which has no `.git`)."""

    kind = "worktree"

    def __init__(self, root: str):
        self.root = os.path.realpath(root)

    def _inside(self, rel: str) -> Optional[str]:
        """The resolved path of `rel`, or None when it escapes or is git's own directory."""
        if ".git" in (rel or "").replace(os.sep, "/").split("/"):
            return None
        full = safe_path(rel, self.root)
        # A committed symlink (`foo -> .git/config`) resolves INTO git's directory: refused too.
        if full is not None and ".git" in os.path.relpath(full, self.root).split(os.sep):
            return None
        return full

    def is_dir(self, rel: str) -> bool:
        full = self._inside(rel)
        return full is not None and os.path.isdir(full)

    def files(self, rel: str = "") -> Iterator[tuple[str, int]]:
        base = safe_path(rel, self.root)
        if base is None:
            return
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
            for name in sorted(filenames):
                full = os.path.join(dirpath, name)
                if os.path.islink(full) and self._inside(os.path.relpath(full, self.root)) is None:
                    continue                      # a symlink out of the checkout, or into .git
                try:
                    size = os.path.getsize(full)
                except OSError:
                    continue
                yield os.path.relpath(full, self.root), size

    def size(self, rel: str) -> Optional[int]:
        full = self._inside(rel)
        if full is None or not os.path.isfile(full):
            return None
        try:
            return os.path.getsize(full)
        except OSError:
            return None

    def read(self, rel: str) -> Optional[bytes]:
        # A symlink inside the checkout pointing out of it resolves outside: never opened.
        full = self._inside(rel)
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


def compile_pattern(pattern: Any) -> Any:
    """A caller's regex, compiled by the `regex` engine, whose every match takes a timeout: a
    backtracking pattern (`(a+)+$`) costs at most the search's time budget, never the worker."""
    import regex

    raw = str(pattern or "")
    if not raw or len(raw) > 300:
        raise RepoBrowseError("Give a pattern of 1 to 300 characters.", 422, "bad_pattern")
    try:
        return regex.compile(raw)
    except (regex.error, ValueError, OverflowError) as error:
        raise RepoBrowseError(f"That is not a valid pattern: {error}.", 422,
                              "bad_pattern") from None


def _masked(value: str) -> str:
    from .redaction import mask_display

    return mask_display(value)


def search(snap: Snapshot, rx: Any, path: str = "", glob: Optional[str] = None,
           limit: int = 40, max_bytes: int = SEARCH_FILE_BYTES, *,
           time_budget: Optional[float] = None, byte_budget: Optional[int] = None,
           ) -> tuple[list[dict[str, Any]], bool, Optional[str]]:
    """Lines matching `rx` (compile_pattern): ([{file, line, text}], truncated, why it stopped
    early — "limit", "time_budget" or "byte_budget", else None). Binaries and files over
    `max_bytes` are skipped; the whole search reads at most `byte_budget` bytes and runs at most
    `time_budget` seconds, each match bounded by what is left. A line is masked BEFORE it is
    cut to 300 characters, so a credential is never shown by its prefix."""
    import time

    deadline = time.monotonic() + (SEARCH_TIME_BUDGET if time_budget is None else time_budget)
    budget = SEARCH_BYTE_BUDGET if byte_budget is None else byte_budget
    import regex

    timed = isinstance(rx, regex.Pattern)
    hits: list[dict[str, Any]] = []
    read = 0
    for rel, size in snap.files(path):
        if _skipped(rel, path) or size > max_bytes:
            continue
        if glob and not fnmatch.fnmatch(rel.rsplit("/", 1)[-1], glob):
            continue
        if read + size > budget:
            return hits, True, "byte_budget"
        data = snap.read(rel)
        if data is None or _is_binary(data):
            continue
        read += len(data)
        for n, line in enumerate(data.decode("utf-8", "ignore").splitlines(), 1):
            left = deadline - time.monotonic()
            if left <= 0:
                return hits, True, "time_budget"
            try:
                found = rx.search(line, timeout=min(left, 1.0)) if timed else rx.search(line)
            except TimeoutError:
                return hits, True, "time_budget"
            if found:
                hits.append({"file": rel, "line": n, "text": _masked(line.rstrip())[:300]})
                if len(hits) >= limit:
                    return hits, True, "limit"
    return hits, False, None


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
        #: Which kind of credential fetched this copy ("connection" | "install" | "app" |
        #: "build"); never the credential itself. None for a local repository.
        self.credential_kind: Optional[str] = None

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

    def capped(self, args: list[str], cap: int, *, timeout: int = 60) -> tuple[bytes, bool]:
        """(stdout, cut): at most `cap` bytes of a git command's output, streamed; git is killed
        the moment the cap (or `timeout`) is reached, never buffered whole first."""
        import threading

        proc = subprocess.Popen(["git", "--git-dir", str(self.git_dir), *args],
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                env=local_repo._env({"GIT_LITERAL_PATHSPECS": "1"}))  # noqa: SLF001
        timer = threading.Timer(timeout, proc.kill)
        timer.start()
        chunks: list[bytes] = []
        got = 0
        cut = False
        try:
            while True:
                chunk = proc.stdout.read(65536)  # type: ignore[union-attr]
                if not chunk:
                    break
                chunks.append(chunk)
                got += len(chunk)
                if got > cap:
                    cut = True
                    proc.kill()
                    break
        finally:
            timer.cancel()
            proc.stdout.close()  # type: ignore[union-attr]
            proc.wait()
        if not cut and proc.returncode not in (0, None):
            if proc.returncode < 0:                       # killed by the timer
                raise RepoBrowseError(f"git took longer than {timeout}s reading "
                                      f"{self.label or 'the repository'}.", 503, "git_timeout")
            raise RepoBrowseError(f"git could not read {self.label or 'the repository'}.", 422,
                                  "git_failed")
        return b"".join(chunks)[:cap], cut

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

    def tree(self, ref: Optional[str], path: Any = "", *, recursive: bool = False) -> dict[str, Any]:
        """One directory at a ref: folders first, then files, each with its size and type
        (`blob`, `tree`, `symlink`, `submodule`). `recursive`: every file under it instead
        (no folder rows, sorted by path, capped at TREE_CAP) — a file tree and Go to file."""
        name = self._ref_or_default(ref)
        sha = self.resolve(name)
        rel = check_path(path, allow_root=True)
        found = self.entry(sha, rel)
        if not found:
            raise RepoBrowseError(f"There is no {rel} at {name}.", 404, "no_path")
        if found["type"] != "tree":
            raise RepoBrowseError(f"{rel} is a file, not a folder.", 422, "not_a_directory")
        args = ["ls-tree", "--full-tree", "-l", "-z"] + (["-r"] if recursive else []) + [sha] \
            + (["--", rel + "/"] if rel else [])
        cut = False
        if recursive:
            # A monorepo's whole tree can be millions of entries: read at most what TREE_CAP
            # entries need (git is stopped there), and drop the entry the cap split.
            out, cut = self.capped(args, TREE_BYTES)
            if cut:
                out = out[: out.rfind(b"\x00") + 1]
        else:
            out = self.git(args, raw=True)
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
        if recursive:
            items.sort(key=lambda i: i["path"])
        else:
            items.sort(key=lambda i: (i["type"] != "tree", i["name"].lower()))
        truncated = cut or len(items) > TREE_CAP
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
        # Each record leads with \x1e, so the --shortstat line git prints after it (the commit's
        # size: files, +lines, −lines; for a file's history, that file's part) stays with it.
        args = ["log", f"--max-count={limit + 1}", f"--skip={skip}", "--shortstat",
                "--format=%x1e%H%x1f%P%x1f%an%x1f%aI%x1f%s"]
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
            head, _, rest = record.strip("\n").partition("\n")
            parts = head.split("\x1f")
            if len(parts) < 5:
                continue
            commit, parents, author, date, subject = parts
            items.append({"sha": commit, "short": commit[:7], "parents": parents.split(),
                          "author": author, "date": date, "message": subject,
                          **shortstat(rest)})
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
                                 "boundary": "boundary" in meta,
                                 # THE FILE BEFORE THIS COMMIT (W3b ↺): its parent and the
                                 # file's name there (a rename keeps its old name). Absent on a
                                 # boundary or root commit, where there is no "before".
                                 **_previous(meta.get("previous", ""))})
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
        head_sha = self.resolve(head)
        if str(base or "").strip().lower() == EMPTY_TREE:
            # THE FIRST COMMIT (walk R-3): compared with the empty tree, as GitHub shows a root
            # commit — every file it added — instead of "no parent to compare with".
            base_sha, merge_base, since = EMPTY_TREE, None, EMPTY_TREE
            behind = 0
            ahead = int(self.git(["rev-list", "--count", head_sha], check=False).strip() or 0)
            span = [head_sha]
        else:
            base_sha = self.resolve(base)
            merge_base = self.git(["merge-base", base_sha, head_sha], check=False).strip() or None
            since = merge_base or base_sha
            counts = self.git(["rev-list", "--left-right", "--count",
                               f"{base_sha}...{head_sha}"], check=False).split()
            behind, ahead = (int(counts[0]), int(counts[1])) if len(counts) == 2 else (0, 0)
            span = [f"{base_sha}..{head_sha}"]
        log = self.git(["log", f"--max-count={COMPARE_COMMITS_CAP}",
                        "--format=%H%x1f%an%x1f%aI%x1f%s%x1e", *span])
        commits = []
        for record in log.split("\x1e"):
            parts = record.strip("\n").split("\x1f")
            if len(parts) == 4:
                commits.append({"sha": parts[0], "short": parts[0][:7], "author": parts[1],
                                "date": parts[2], "message": parts[3]})
        status: dict[str, dict[str, Any]] = {}
        names, names_cut = self.capped(["diff", "--name-status", "-z", "-M", since, head_sha],
                                       COMPARE_LIST_BYTES)
        tokens = names.decode("utf-8", "surrogateescape").split("\x00")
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
        stats, stats_cut = self.capped(["diff", "--numstat", "-z", "-M", since, head_sha],
                                       COMPARE_LIST_BYTES)
        lists_cut = names_cut or stats_cut
        tokens = stats.decode("utf-8", "surrogateescape").split("\x00")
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
        raw, cut = self.capped(["diff", "--no-color", "-M", since, head_sha],
                               DIFF_CAP + _MASK_MARGIN, timeout=120)
        diff, diff_cut = _masked_head(raw.decode("utf-8", "replace"), DIFF_CAP)
        return {"base": str(base), "head": str(head), "base_sha": base_sha, "head_sha": head_sha,
                "merge_base": merge_base, "ahead": ahead, "behind": behind,
                "commits": commits, "commits_truncated": ahead > len(commits),
                "files": files[:COMPARE_FILES_CAP],
                "files_truncated": len(files) > COMPARE_FILES_CAP or lists_cut,
                "diff": diff, "diff_truncated": cut or diff_cut}

    def search(self, ref: Optional[str], pattern: str, path: Any = "", glob: Optional[str] = None,
               limit: int = 40) -> dict[str, Any]:
        rx = compile_pattern(pattern)
        rel = check_path(path, allow_root=True)
        limit = max(1, min(int(limit or 40), 200))
        with self.snapshot(ref) as snap:
            hits, truncated, stopped = search(snap, rx, rel, glob, limit)
        return {"ref": self._ref_or_default(ref), "sha": snap.sha, "path": rel,
                "matches": hits, "truncated": truncated, "stopped": stopped}


# ── which repository: the project's bindings, one provider per host ──────────────────────────

def bindings(c: Any, project_id: str) -> list[dict[str, Any]]:
    """The project's active repository bindings, the primary first."""
    return [dict(r) for r in c.execute(text(
        "SELECT id, full_name, owner, name, COALESCE(host, 'github') AS host, role, "
        "default_branch, connection_id FROM github_repository_bindings WHERE project_id = :p "
        "AND status = 'active' ORDER BY (role = 'primary') DESC, created_at"),
        {"p": project_id}).mappings()]


def browsable(rows: list[dict[str, Any]], project_id: str) -> list[dict[str, Any]]:
    """The bindings the Repo tab can open here, one per repository (walk R-9): never another
    project's local repository (the local provider refuses it), never the same repository
    twice. Only a project with two or more of these shows a repository picker."""
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for r in rows:
        owner = str(r.get("owner") or "")
        if local_repo.is_local_owner(owner) and owner != local_repo.OWNER_PREFIX + project_id:
            continue
        # One per (host, repository): the same owner/name on GitHub and on a GHES host are two.
        key = (str(r.get("host") or "github").lower(), str(r.get("full_name") or "").lower())
        if key in seen:
            continue
        seen.add(key)
        out.append(r)
    return out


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


#: Opens the repository: returned by a provider INSIDE the database transaction (which only
#: looks things up), called AFTER it (which may fetch over the network).
Opener = Callable[[], GitRepo]


def require_own_local(project_id: str, row: dict[str, Any]) -> None:
    """A local owner names the project whose directory it is (`local_<project>`): a binding row
    naming another project's owner is never this project's repository — for a read or a write
    (BOSSAPP-1576 review, blocker 1; #503 review, blocker 3)."""
    try:
        owner_project = local_repo.project_of(str(row.get("owner") or ""))
    except local_repo.LocalRepoError:
        owner_project = None
    if owner_project != project_id:
        raise RepoBrowseError("That repository is not bound to this project.", 404,
                              "repository_not_bound")


def _local_provider(c: Any, settings: Any, project_id: str, row: dict[str, Any]) -> Opener:
    """BOSS's own bare repository — only the CALLING project's (require_own_local)."""
    require_own_local(project_id, row)
    git_dir = local_repo.bare_path(row["owner"], row["name"], settings)

    def opener() -> GitRepo:
        if not (git_dir / "HEAD").is_file():
            raise RepoBrowseError(f"{row['full_name']} has no repository on this machine yet.",
                                  404, "no_repository")
        return GitRepo(git_dir, label=row["full_name"], host="local")
    return opener


# ── the GitHub provider: a mirror per binding, served only after its own credential proved it ─
#
# THE MIRROR IS THE BINDING'S, not the install's (review blocker 2). One mirror per (credential
# host, connection, binding): what another project fetched with another credential is never
# what this one serves. A copy is served only while THIS binding's credential has proven access
# (a fetch that succeeded within MIRROR_TTL_SECONDS); otherwise it is fetched first, under a
# lock shared with builds (local_repo.mirror_lock), with a short read-path timeout, outside any
# database transaction. A failure is recorded with backoff, so a dead remote is not re-fetched
# on every read. An auth or not-found failure refuses (access revoked means no content, stale
# or not); only a network failure may serve the copy, marked stale, for STALE_MAX_SECONDS after
# the binding last proved access — and never for a binding that has never proved it.

#: Seconds a fetch on the read path may take (a build's own refresh keeps its 300).
READ_FETCH_TIMEOUT = 45
#: Seconds a read waits for another fetch of the same mirror before deciding without it.
LOCK_WAIT_SECONDS = 20
#: Seconds a network outage may serve the last verified copy (marked stale).
STALE_MAX_SECONDS = 2 * 3600
#: The longest wait between fetch attempts after failures (10 s, doubling).
BACKOFF_MAX_SECONDS = 300
_STATE = "boss-browse.json"

_AUTH_FAIL = re.compile(r"authentication failed|could not read (username|password)|terminal "
                        r"prompts disabled|permission denied|error: 40[13]\b|\b40[13]\b|"
                        r"invalid username or password|bad credentials|access denied", re.I)
_NOT_FOUND = re.compile(r"repository not found|not found|does not appear to be a git repository"
                        r"|error: 404\b|no such file or directory|does not exist", re.I)
_NETWORK = re.compile(r"could not resolve host|failed to connect|connection (timed out|refused|"
                      r"reset)|timed out|took longer than|network is unreachable|no route to host"
                      r"|early eof|ssl|tls|gnutls|another fetch of this mirror", re.I)


def classify_fetch_error(message: str) -> str:
    """auth | not_found | network | unknown. An unknown failure is refused like auth: only a
    failure known to be the network's may ever serve an older copy."""
    said = str(message or "")
    if _AUTH_FAIL.search(said):
        return "auth"
    if _NOT_FOUND.search(said):
        return "not_found"
    if _NETWORK.search(said):
        return "network"
    return "unknown"


def _slug(value: Any) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", str(value or "none")).strip("._") or "none"


def browse_mirror_path(settings: Any, api_base: str, connection_id: Any, binding_id: Any,
                       credential: str = "connection") -> Path:
    """Where one binding's mirror lives: keyed by the credential that fetches it (its host, its
    connection, which kind of credential) and the binding."""
    from urllib.parse import urlparse

    host = urlparse(str(api_base or "")).hostname or "github"
    return (local_repo.root(settings) / "_browse" / _slug(host) / _slug(connection_id)
            / _slug(credential) / f"{_slug(binding_id)}.git")


def _state(path: Path) -> dict[str, Any]:
    import json

    try:
        return json.loads(Path(f"{path}.{_STATE}").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_state(path: Path, **fields: Any) -> dict[str, Any]:
    import json

    data = {**_state(path), **fields}
    target = Path(f"{path}.{_STATE}")
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(tmp, target)
    return data


def _now() -> float:
    import time

    return time.time()


def single_org_install(c: Any) -> bool:
    """True when this install holds exactly one organisation: the only case in which the
    install's own credentials (BOSS_GITHUB_TOKEN, the Setup App) belong to the same tenant as
    every project, so a repo read may use them."""
    try:
        with c.begin_nested():
            return int(c.execute(text("SELECT count(*) FROM orgs")).scalar() or 0) == 1
    except Exception:  # noqa: BLE001 — unknown is not single-tenant
        return False


def _install_tokens(settings: Any) -> set[str]:
    values = {str(getattr(settings, "github_token", "") or "").strip(),
              str(os.environ.get("BOSS_GITHUB_TOKEN") or "").strip(),
              str(os.environ.get("GITHUB_TOKEN") or "").strip()}
    return {v for v in values if v}


def binding_credential(c: Any, settings: Any, project_id: str,
                       row: dict[str, Any]) -> tuple[str, str, str]:
    """(token, api base, kind) a repo read fetches with. The binding's own connection's
    credential comes first (review of #455: the builds' resolver tries the install's
    BOSS_GITHUB_TOKEN first, so a project binding someone else's private repository would have
    been fetched with the install's token and served). The rules:

      * the connection must be the binding's own, belong to this project, and be healthy;
      * a credential that IS the install's (an env reference to BOSS_GITHUB_TOKEN, or the Setup
        App's `identity_github:app`) is used only on a single-organisation install
        (single_org_install), where install and tenant are the same party;
      * when the connection's own credential cannot be read, a single-organisation install falls
        back to the credential its builds use (builds_credential), for this host only;
      * otherwise (no connection; an unreadable secret on a multi-organisation install; a builds'
        credential for another host) the read is refused (403).
    `kind` ("connection" | "install" | "app" | "build") keys the mirror with the credential it
    used, and is reported on every read (described: `credential_kind`), never the credential."""
    from ..identity import github_urls
    from .github_connections import (
        GitHubConnectionNotFoundError, GitHubConnectionService, GitHubConnectionStateError,
    )

    def refuse(why: str) -> RepoBrowseError:
        return RepoBrowseError(f"BOSS cannot read {row['full_name']} with this project's "
                               f"connection: {why}", 403, "repository_access_refused")

    connection_id = str(row.get("connection_id") or "").strip()
    if not connection_id:
        raise refuse("the binding has no GitHub connection.")
    service = GitHubConnectionService(settings)
    try:
        conn = service.get_connection(c, project_id, connection_id)
    except GitHubConnectionNotFoundError:
        raise refuse("its connection is not this project's.") from None
    if str(conn.get("status") or "") not in ("configured", "active"):
        raise refuse(f"the connection is {conn.get('status')}.")
    api_base = github_urls.api_base(conn.get("api_base_url"))
    ref = str(conn.get("credential_ref") or "")
    single = None
    if ref == "identity_github:app":
        single = single_org_install(c)
        if not single:
            raise refuse("the install's GitHub App is not used for repo reads on a "
                         "multi-organisation install; connect a token for this repository.")
        from ..identity import github_setup

        with c.begin_nested():
            token = github_setup.control_plane_token(c, row["owner"], row["name"]) or ""
        kind = "app"
    else:
        try:
            token = service.token_for_connection(c, project_id=project_id,
                                                 connection_id=connection_id) or ""
        except (GitHubConnectionStateError, GitHubConnectionNotFoundError, ValueError,
                LookupError):
            token = ""                                    # unreadable: refused below, fail closed
        kind = "connection"
        if token and str(token).strip() in _install_tokens(settings):
            single = single_org_install(c) if single is None else single
            if not single:
                raise refuse("its credential is the install's own token, which is not used for "
                             "repo reads on a multi-organisation install.")
            kind = "install"
    if not token:
        # THE SAME CREDENTIAL A BUILD OF THIS PROJECT CLONES WITH (build_credential). Builds on
        # this very binding worked while the Repo tab said "cannot read": a build resolves the
        # App installation, the install's token, the project's registered credential and the
        # Setup App in turn, and this read stopped at the first. On a single-organisation
        # install, where the install and the tenant are the same party, the read now asks the
        # builds' resolver for what it would use; on a multi-organisation install the install's
        # credentials stay off-limits (#455) and the refusal says where to fix it.
        single = single_org_install(c) if single is None else single
        if single:
            token = builds_credential(c, settings, project_id, row, api_base)
            kind = "build"
    if not token:
        raise refuse("its saved credential could not be read here. Re-save it in Settings › "
                     "Repos, or test the connection there.")
    return str(token), api_base, kind


def builds_credential(c: Any, settings: Any, project_id: str, row: dict[str, Any],
                      api_base: str) -> str:
    """The token a build of this project clones `row`'s repository with (github_connections
    .build_credential: one decision for builds and reads), or "" when it holds none for THIS
    host: a token that belongs to another GitHub host is never sent to this one."""
    from ..identity import github_urls
    from .github_connections import build_credential

    try:
        with c.begin_nested():
            token, base = build_credential(c, settings, project_id, row["owner"], row["name"])
    except Exception:  # noqa: BLE001 — no credential is an answer; the caller refuses
        return ""
    if not token or github_urls.api_base(base) != github_urls.api_base(api_base):
        return ""
    return str(token)


def github_mirror_access(c: Any, settings: Any, project_id: str,
                         row: dict[str, Any]) -> tuple[str, dict[str, str], str, str]:
    """(url, env, api base, credential kind) to fetch the binding's repository with ITS OWN
    connection's credential (binding_credential); the token rides in git's environment, never
    in the URL or on disk. Tests replace this function."""
    from ..identity import github_urls
    from .github_outage import access_for

    token, api_base, kind = binding_credential(c, settings, project_id, row)
    try:
        url, env = access_for(None, row["owner"], row["name"], token,
                              web_base=github_urls.web_base_for(api_base))
    except Exception:  # noqa: BLE001 — a token never sent to another host (BOSSAPP-1286)
        raise RepoBrowseError(f"BOSS cannot read {row['full_name']} with this project's "
                              "connection: its credential belongs to another GitHub host.", 403,
                              "repository_access_refused") from None
    return url, env, api_base, kind


def fetch_mirror(path: Path, owner: str, name: str, url: str, env: dict[str, str],
                 timeout: int) -> tuple[bool, str, str]:
    """(ok, kind, message): one fetch of the binding's mirror (the caller holds its lock)."""
    try:
        local_repo.ensure_mirror(owner, name, url, env=env, timeout=timeout, path=path,
                                 lock=False)
        return True, "ok", ""
    except Exception as error:  # noqa: BLE001 — classified, recorded and answered in words
        said = str(error)[-300:]
        return False, classify_fetch_error(said), said


def _backoff(failures: int) -> float:
    return float(min(BACKOFF_MAX_SECONDS, 10 * 2 ** max(0, failures - 1)))


def _open_mirror(path: Path, row: dict[str, Any], url: str, env: dict[str, str]) -> GitRepo:
    label = row["full_name"]

    def serve(stale: bool) -> GitRepo:
        return GitRepo(path, label=label, host="github", stale=stale)

    def verified_recently(state: dict[str, Any], within: float) -> bool:
        at = state.get("verified_at")
        return bool(at) and (_now() - float(at)) < within and (path / "HEAD").is_file()

    state = _state(path)
    if verified_recently(state, MIRROR_TTL_SECONDS):
        return serve(False)
    kind = state.get("last_error_kind")
    waiting = (state.get("failures") and state.get("attempted_at")
               and _now() - float(state["attempted_at"]) < _backoff(int(state["failures"])))
    if not waiting:
        with local_repo.mirror_lock(path, wait=LOCK_WAIT_SECONDS) as held:
            if not held:
                kind = "network"                     # another fetch is running: do not wait on it
            else:
                state = _state(path)                 # it may have just finished one
                if verified_recently(state, MIRROR_TTL_SECONDS):
                    return serve(False)
                _save_state(path, attempted_at=_now())
                ok, kind, said = fetch_mirror(path, row["owner"], row["name"], url, env,
                                              READ_FETCH_TIMEOUT)
                if ok:
                    _save_state(path, verified_at=_now(), failures=0, last_error_kind=None,
                                last_error=None)
                    return serve(False)
                state = _save_state(path, failures=int(state.get("failures") or 0) + 1,
                                    last_error_kind=kind, last_error=said)
    if kind == "network" and verified_recently(state, STALE_MAX_SECONDS):
        return serve(True)
    if kind in ("auth", "not_found", "unknown"):
        raise RepoBrowseError(f"BOSS cannot read {label} with this project's connection (GitHub "
                              "refused it or it does not exist).", 403, "repository_access_refused")
    raise RepoBrowseError(f"{label} could not be reached, and this project has no recent copy "
                          "of it.", 503, "repository_unreachable")


def _github_provider(c: Any, settings: Any, project_id: str, row: dict[str, Any]) -> Opener:
    """The binding's own mirror (every branch and tag); see the rules above."""
    url, env, api_base, kind = github_mirror_access(c, settings, project_id, row)
    path = browse_mirror_path(settings, api_base, row.get("connection_id"), row["id"], kind)

    def opener() -> GitRepo:
        repo = _open_mirror(path, row, url, env)
        repo.credential_kind = kind
        return repo
    return opener


#: How each host's repository is opened: a function, called inside the transaction, returning
#: an Opener called after it. A Bitbucket (or GitLab) binding is one more entry over its own
#: mirror (repo_host.git_access speaks those hosts); every read above works on it unchanged.
PROVIDERS: dict[str, Callable[[Any, Any, str, dict[str, Any]], Opener]] = {
    "local": _local_provider,
    "github": _github_provider,
}


def locate(c: Any, settings: Any, project_id: str, repo: Optional[str] = None) -> Opener:
    """The project's repository (`repo`: a binding id or owner/name; default its primary), as an
    Opener: everything that needs the database happens here, the network after."""
    row = binding_for(c, project_id, repo)
    host = str(row.get("host") or "github").lower()
    if local_repo.is_local_owner(row.get("owner")):
        host = "local"
    provider = PROVIDERS.get(host)
    if provider is None:
        raise RepoBrowseError(f"Browsing a {host} repository is not supported yet.", 501,
                              "host_not_supported")
    opener = provider(c, settings, project_id, row)
    binding = {"id": row["id"], "full_name": row["full_name"], "host": host,
               "role": row.get("role")}

    def opened() -> GitRepo:
        found = opener()
        found.binding = binding
        return found
    return opened


def pull_host(c: Any, settings: Any, project_id: str, repo: Optional[str] = None, *,
              engine: Any = None) -> tuple[Any, dict[str, Any], bool]:
    """THE WRITE SIDE OF locate: the repository host adapter that opens a PR on the binding
    `repo` names (default the primary) — (adapter, binding row, is_local). The same binding rule
    and the same local-owner guard as a read: a row naming another project's local repository
    is refused before any write."""
    row = binding_for(c, project_id, repo)
    local = local_repo.is_local_owner(row.get("owner")) or str(row.get("host") or "") == "local"
    if local:
        require_own_local(project_id, row)
        from .local_repo_host import LocalGitAdapter

        owner, _, name = str(row["full_name"]).partition("/")
        return (LocalGitAdapter(settings, owner=owner, repo=name, project_id=project_id,
                                engine=engine), row, True)
    from . import change_review

    return change_review.github_adapter_for(c, settings, project_id, str(row["id"])), row, False


def open_repo(c: Any, settings: Any, project_id: str, repo: Optional[str] = None) -> GitRepo:
    """locate + open in one call (callers that hold no transaction across a fetch)."""
    return locate(c, settings, project_id, repo)()


def foreign_local_bindings(c: Any) -> list[dict[str, Any]]:
    """Active binding rows whose owner is ANOTHER project's local repository (`local_<other>`):
    written before create_repository_binding refused them. Reported, never deleted; the repo
    API and the source tools already refuse to read them."""
    rows = c.execute(text(
        "SELECT id, project_id, full_name FROM github_repository_bindings WHERE status = 'active' "
        "AND owner LIKE :prefix AND owner <> :prefix_concat || project_id"),
        {"prefix": local_repo.OWNER_PREFIX + "%", "prefix_concat": local_repo.OWNER_PREFIX}
    ).mappings()
    return [dict(r) for r in rows]


def described(repo: GitRepo, body: dict[str, Any]) -> dict[str, Any]:
    """A read's answer, with which repository it read and whether that copy may be behind."""
    out = {"repository": repo.binding or {"full_name": repo.label}, "stale": repo.stale, **body}
    if repo.credential_kind:
        out["credential_kind"] = repo.credential_kind   # the KIND only, never token material
    return out


__all__ = [
    "COMPARE_COMMITS_CAP", "DIFF_CAP", "FILE_CAP_BYTES", "GitRepo", "GitSnapshot", "HISTORY_CAP",
    "PROVIDERS", "RepoBrowseError", "SKIP_DIRS", "TREE_CAP", "WorkTreeSnapshot", "binding_for",
    "bindings", "browse_mirror_path", "check_path", "check_ref", "classify_fetch_error",
    "compile_pattern", "cut_at_line", "deepen",
    "browsable", "described", "list_files", "locate", "open_repo",
    "shortstat",
    "read_file", "read_lines", "safe_path", "search",
]
