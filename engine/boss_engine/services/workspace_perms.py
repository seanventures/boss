"""A RUN'S WORKSPACE IS ALWAYS WRITABLE BY THE RUN AND BY BOSS.

crun_966aa44e (HelpDesk, login-oauth template) died after an hour on
`[Errno 13] Permission denied: '.../helpdesk-ai/auth/config.mjs'`. The template's reference files
are written read-only on purpose (templates/run_ref.py: files 0444, dirs 0555, OUTSIDE the
workspace). The coder `cp -r`-ed them into the workspace, the copies kept 0444/0555, and the next
BOSS-side write to that path (the mutation probe putting the implementation back) raised a bare
PermissionError that failed the whole build as `infra`.

The rule, in one place:

* `normalize(root)` — every file under a workspace is owner- (and, for files the sandbox uid owns,
  group-) writable; every directory owner/group rwx. `node_modules` and `.git` are skipped, so it
  is cheap enough to run after every agent turn (`tidies_workspace`, on every agent's `run_role`).
  Files the run's sandbox uid owns can only be chmod-ed BY that uid, so those go through
  boss-sandbox-exec as the run's uid; what BOSS owns it chmods itself.
* `make_writable(path)` — the lazy form, for one path and its parent: what a BOSS-side write does
  on EACCES before retrying once (`write_text`).
* `copy_tree(src, dst)` / `open_tree(root)` / `usable_mode(mode)` — EXECUTABLES STAY EXECUTABLE.
  Every place BOSS copies, seeds or opens a tree for another uid (the serve proof's copy, a
  preview's copy, a security scan's checkout, a toolchain cache) goes through these. Opening a
  file to "every uid" with `a+rw` / `0666 | mode` dropped the execute bit for the uid that is
  not the owner: HelpDesk AI crun_247435e1 installed tsx as the run's uid under umask 007
  (node_modules/tsx/dist/cli.mjs 0770), the readable pass made it 0776, BOSS's copy for the
  serve proof became BOSS-owned 0776 — and the run's uid, now "other", got
  `sh: 1: tsx: Permission denied`. Here an entry anyone could execute is executable by all.

The template reference itself stays read-only: it lives outside the workspace and nothing here
is ever pointed at it.
"""
from __future__ import annotations

import contextlib
import functools
import logging
import os
import shutil
import stat
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

log = logging.getLogger("boss.workspace_perms")

#: Never walked: huge, and not the agent's sources (git's own objects are 0444 by design).
SKIP_DIRS = frozenset({"node_modules", ".git"})

#: What BOSS needs on a path it owns, and on one the run's uid owns (BOSS writes it as group boss).
_OWN_FILE, _OWN_DIR = 0o200, 0o700
_GROUP_FILE, _GROUP_DIR = 0o220, 0o770

#: Run AS the run's uid: make what it owns under "$1" group-writable, skipping the same dirs.
_FIND_FIX = (
    'find "$1" \\( -name node_modules -o -name .git \\) -prune -o -user "$(id -u)" '
    '\\( \\( -type d ! -perm -0770 -exec chmod ug+rwx {} + \\) '
    '-o \\( -type f ! -perm -0660 -exec chmod ug+rw {} + \\) \\) 2>/dev/null; true'
)
#: As the run's uid: every file and directory it owns under "$1" readable (and dirs enterable).
#: `a+rwX`, never `a+rw`: a file its owner can execute (node_modules/.bin targets, scripts) stays
#: executable for whoever runs a COPY of it (see copy_tree).
_READABLE = ('find "$1" -user "$(id -u)" \\( -type d ! -perm -o+rwx -exec chmod a+rwx {} + \\) '
             '-o \\( -type f \\( ! -perm -o+rw -o \\( -perm -u+x ! -perm -o+x \\) \\) '
             '-exec chmod a+rwX {} + \\) 2>/dev/null; true')
#: The lazy form: exactly the named paths (a file and its parent), as the run's uid.
_CHMOD_PATHS = 'for p in "$@"; do if [ -d "$p" ]; then chmod a+rwx "$p"; else chmod a+rwX "$p"; fi; done 2>/dev/null; true'


def _identity(root: Path) -> Any:
    """The run's sandbox identity when `root` is inside its directory, else None."""
    try:
        from . import sandbox_identity

        ident = sandbox_identity.current()
        if ident is None:
            return None
        Path(root).resolve().relative_to(Path(ident.run_dir).resolve())
        return ident
    except Exception:  # noqa: BLE001 — not isolated / not inside the run: in-process only
        return None


def shared_mode(path: Any, shared: int, private: int = 0o600, *, ident: Any = None) -> int:
    """`shared` (a mode the run's uid can read, e.g. 0604 / 0666) ONLY when `path` lies inside the
    bound sandbox identity's run directory and that directory admits no one else (no "other"
    bits: <uid>:boss 2770) — that directory is what keeps every other uid out. `private` otherwise:
    no identity bound, a checkout outside its run directory (the warm-lineage path), or a run
    directory others can enter. Never raises."""
    try:
        if ident is None:
            from . import sandbox_identity

            ident = sandbox_identity.current()
        if ident is None:
            return private
        run_dir = os.path.realpath(str(ident.run_dir))
        st = os.lstat(run_dir)
        if not stat.S_ISDIR(st.st_mode) or stat.S_IMODE(st.st_mode) & 0o007:
            return private
        target = os.path.realpath(str(path))
        if os.path.commonpath([run_dir, target]) != run_dir or target == run_dir:
            return private
        return shared
    except Exception:  # noqa: BLE001 — cannot tell: private
        return private


def _as_run_uid(ident: Any, script: str, *args: str) -> bool:
    """Run `script` as the run's sandbox uid (boss-sandbox-exec), never as BOSS. Never raises."""
    try:
        from . import owned_process, sandbox_identity

        helper = sandbox_identity.helper_path()
        if helper is None:
            return False
        proc = owned_process.run([helper, "run", str(ident.uid), "--", "/bin/sh", "-c", script,
                                  "sh", *args], capture_output=True, timeout=120,
                                 sandboxed=False, cwd="/")
        return proc.returncode == 0
    except Exception as exc:  # noqa: BLE001
        log.warning("workspace permissions: helper chmod failed: %s", type(exc).__name__)
        return False


def _fix_one(path: Path, st: os.stat_result, me: int) -> Optional[bool]:
    """chmod one entry BOSS owns. True fixed, False fine already, None: another uid owns it and
    it needs fixing (only that uid can)."""
    is_dir = stat.S_ISDIR(st.st_mode)
    mode = stat.S_IMODE(st.st_mode)
    if st.st_uid == me:
        want = _OWN_DIR if is_dir else _OWN_FILE
        if mode & want == want:
            return False
        try:
            os.chmod(path, mode | want)
            return True
        except OSError:
            return None
    want = _GROUP_DIR if is_dir else _GROUP_FILE
    return False if mode & want == want else None


def normalize(root: Any, *, readable_by_boss: bool = True) -> int:
    """Make the workspace at `root` writable again (see the module doc). Returns how many entries
    needed fixing. Never raises: a workspace BOSS cannot tidy is reported by the write that
    follows, not by this."""
    base = Path(root)
    try:
        if not base.is_dir():
            return 0
    except OSError:
        return 0
    me = os.geteuid()
    fixed, foreign = 0, False
    for dirpath, dirnames, filenames in os.walk(base, topdown=True, followlinks=False):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        here = Path(dirpath)
        for name in [*dirnames, *filenames, ""] if dirpath == str(base) else [*dirnames, *filenames]:
            p = here / name if name else here
            try:
                st = os.lstat(p)
            except OSError:
                continue
            if stat.S_ISLNK(st.st_mode) or not (stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode)):
                continue
            res = _fix_one(p, st, me)
            if res is None:
                foreign = True
                fixed += 1
            elif res:
                fixed += 1
        # A directory BOSS could not enter/list is walked as the run's uid below.
    ident = _identity(base) if foreign or readable_by_boss else None
    if foreign and ident is not None:
        _as_run_uid(ident, _FIND_FIX, str(base))
    if readable_by_boss and ident is not None:
        # EVERYTHING the run made is readable AND writable by BOSS, whatever its group (an agent's
        # atomic write lands a file with the run uid's own group, so group bits never reach BOSS;
        # crun_8be4992e could not restore lib/visibility.mjs after its mutation probe): a tool that writes
        # 0600 / 0700 (or a file whose group is the run uid's own) left BOSS unable to read the
        # template's junit report, dist/ and node_modules/ (HelpDesk crun_8e9b3b0e, after five
        # earlier crashes of the same class). Others gain nothing: the run directory is
        # <uid>:boss 2770, so no other uid can enter it.
        _as_run_uid(ident, _READABLE, str(base))
    if fixed:
        log.info("workspace permissions: %d entr%s under %s made writable", fixed,
                 "y" if fixed == 1 else "ies", base)
    return fixed


#: The only .git entries repair_git_index opens: what `git add`/`git status` must read and write.
_INDEX_NAMES = ("index", "index.lock")


def _open_dir_chain(path: str, *, trusted: Optional[str] = None) -> Optional[int]:
    """An O_DIRECTORY fd for `path`, every component opened with O_NOFOLLOW relative to the one
    before: a symlink ANYWHERE on the way (a run's uid swapping its workspace, or .git, for a
    link to a BOSS directory) refuses, never follows. None when refused.

    The walk starts at `trusted` (BOSS's own sandbox root, which only BOSS can write) resolved
    with its realpath when `path` lies under it — so a symlinked ancestor of that root (macOS
    /var -> /private/var, a data mount) is fine — and at "/" otherwise."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    target = os.path.abspath(path)
    start, rest = "/", Path(target).parts[1:]
    if trusted:
        for spelling in {os.path.abspath(trusted), os.path.realpath(trusted)}:
            if target.startswith(spelling.rstrip("/") + "/"):
                start = os.path.realpath(trusted)
                rest = Path(os.path.relpath(target, spelling)).parts
                break
    try:
        fd = os.open(start, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_CLOEXEC", 0))
    except OSError:
        return None
    try:
        for part in rest:
            if part in ("..", "."):
                raise OSError("no relative components")
            nxt = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = nxt
        return fd
    except OSError:
        os.close(fd)
        return None


def trusted_root_for(path: Any) -> Optional[str]:
    """BOSS's own sandbox root when `path` lies under it (the walk may start there: only BOSS
    writes it), else None (the walk starts at "/")."""
    try:
        from . import sandbox_identity

        root = str(sandbox_identity.run_root())
    except Exception:  # noqa: BLE001
        return None
    target = os.path.abspath(str(path))
    for spelling in {os.path.abspath(root), os.path.realpath(root)}:
        if target.startswith(spelling.rstrip("/") + "/"):
            return root
    return None


def _parent_fd(root: Any, rel: str, *, trusted: Any = None, create_mode: Optional[int] = None):
    """(fd of the directory holding `rel` inside `root`, its last name), every component reached
    with O_NOFOLLOW (`_open_dir_chain`); missing directories are made (mode `create_mode`) when
    asked. None when refused: a symlink on the way, a `..`, or no such directory."""
    parts = [p for p in str(rel).replace("\\", "/").split("/") if p not in ("", ".")]
    if not parts or ".." in parts:
        return None
    fd = _open_dir_chain(str(root), trusted=str(trusted) if trusted else trusted_root_for(root))
    if fd is None:
        return None
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    try:
        for part in parts[:-1]:
            try:
                nxt = os.open(part, flags, dir_fd=fd)
            except FileNotFoundError:
                if create_mode is None:
                    raise
                os.mkdir(part, create_mode, dir_fd=fd)
                nxt = os.open(part, flags, dir_fd=fd)
                os.fchmod(nxt, create_mode)
            os.close(fd)
            fd = nxt
        return fd, parts[-1]
    except OSError:
        os.close(fd)
        return None


def read_nofollow(root: Any, rel: str, *, trusted: Any = None) -> Optional[bytes]:
    """`rel` under `root`, read WITHOUT following a link anywhere on its path. None when absent,
    not a regular file, a file with more than one hard link, or refused. Never raises."""
    got = _parent_fd(root, rel, trusted=trusted)
    if got is None:
        return None
    dfd, name = got
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                     | getattr(os, "O_CLOEXEC", 0), dir_fd=dfd)
    except OSError:
        os.close(dfd)
        return None
    try:
        st = os.fstat(fd)
        # ONE link only (as the repairs): a hardlink the run's uid planted to a BOSS file would
        # otherwise be read here and its content written back somewhere the run can read.
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            return None
        chunks = []
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)
    except OSError:
        return None
    finally:
        os.close(fd)
        os.close(dfd)


def write_nofollow(root: Any, rel: str, data: bytes, *, mode: int, trusted: Any = None,
                   dir_mode: Optional[int] = None) -> None:
    """Write `rel` under `root` as BOSS WITHOUT following a link anywhere on its path: a fresh file
    (O_CREAT|O_EXCL|O_NOFOLLOW) in the parent reached by `_parent_fd`, then renamed over the name
    — which replaces a planted symlink itself, never what it points at. Raises OSError when it
    cannot (a symlink on the way, no parent and no `dir_mode` to make it)."""
    got = _parent_fd(root, rel, trusted=trusted, create_mode=dir_mode)
    if got is None:
        raise PermissionError(f"refused to write {rel}: a link or no such directory on the way")
    dfd, name = got
    import secrets as _secrets

    tmp = f".boss-{_secrets.token_hex(6)}.tmp"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                     | getattr(os, "O_CLOEXEC", 0), 0o600, dir_fd=dfd)
        try:
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view):]
            os.fchmod(fd, mode)
        finally:
            os.close(fd)
        os.rename(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp, dir_fd=dfd)
        raise
    finally:
        os.close(dfd)


def unlink_nofollow(root: Any, rel: str, *, trusted: Any = None, directory: bool = False) -> bool:
    """Remove `rel` under `root` (a file, a link itself, or with `directory` an empty directory)
    WITHOUT following a link on the way to it. True when removed. Never raises."""
    got = _parent_fd(root, rel, trusted=trusted)
    if got is None:
        return False
    dfd, name = got
    try:
        if directory:
            os.rmdir(name, dir_fd=dfd)
        else:
            os.unlink(name, dir_fd=dfd)
        return True
    except OSError:
        return False
    finally:
        os.close(dfd)


def repair_git_index(workspace: Any, *, run_uid: Optional[int],
                     trusted_root: Any = None) -> list[str]:
    """`.git/index` (and a left-over `.git/index.lock`) USABLE BY THE RUN'S UID AGAIN, whoever
    last wrote it. Returns the entries changed. Never raises.

    BOSS's own git on a run's checkout runs AS the run's uid (sandbox._git_once). crun_6883ec7c
    (Recipe box, 2026-11-18) died on `fatal: .git/index: index file open failed: Permission
    denied`: a review seat's read-only guard ran `git status` as the API's uid (boss), `git
    status` opportunistically rewrote .git/index, and it did so while the hourly backup had set
    the PROCESS-WIDE umask to 077 for its pg_dump: .git/index became boss 0600. The run's uid has
    no supplementary groups, so only the "other" bits reach it. (Both causes are gone — no
    process umask, a guard that never writes; this is the defence in depth.)

    THE RUN'S UID CONTROLS THIS TREE, so nothing here follows a path it could swap: the .git
    directory is reached component by component with O_NOFOLLOW, each index file is opened
    O_NOFOLLOW relative to that fd, and only a REGULAR file with ONE link that BOSS's uid owns is
    changed, by fchmod on the open fd. Nothing else in .git is ever touched."""
    if run_uid is None:
        return []
    git_fd = _open_dir_chain(str(Path(workspace) / ".git"),
                             trusted=str(trusted_root) if trusted_root else None)
    if git_fd is None:
        return []
    me = os.geteuid()
    changed: list[str] = []
    try:
        for name in _INDEX_NAMES:
            try:
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                             | getattr(os, "O_CLOEXEC", 0), dir_fd=git_fd)
            except OSError:
                continue  # absent, a symlink (ELOOP), or not ours to open
            try:
                st = os.fstat(fd)
                if (not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_uid != me
                        or st.st_uid == run_uid):
                    continue
                mode = stat.S_IMODE(st.st_mode)
                want = mode | 0o444 | (0o222 if mode & 0o200 else 0)
                if want != mode:
                    os.fchmod(fd, want)
                    changed.append(f".git/{name}")
            except OSError:
                continue
            finally:
                os.close(fd)
    finally:
        os.close(git_fd)
    if changed:
        log.warning("workspace permissions: %s under %s opened to the run's uid again",
                    ", ".join(changed), workspace)
    return changed


#: .git/objects' own entries the run's uid must be able to add objects into: the 256 fan-out
#: directories, and pack/ and info/.
def _object_dir_name(name: str) -> bool:
    return name in ("pack", "info") or (len(name) == 2 and all(c in "0123456789abcdef" for c in name))


def repair_git_objects(workspace: Any, *, run_uid: Optional[int],
                       trusted_root: Any = None) -> list[str]:
    """.git/objects (and its fan-out, pack/ and info/ directories) WRITABLE BY THE RUN'S UID AGAIN,
    whoever created them. Returns the directories changed. Never raises.

    crun_47c3aea2 (Recipe box follow-up, 2026-11-18): BOSS's own tree snapshot (`git add -A` into
    a temporary index, as the API's uid under umask 022) created 50 of the fan-out directories
    boss 0755; the run's `git add -A` then failed with "insufficient permission for adding an
    object to repository database .git/objects". (The snapshot now runs as the run's uid; this
    is the defence in depth for any other BOSS-uid writer.)

    The same rules as repair_git_index: .git/objects is reached component by component with
    O_NOFOLLOW from BOSS's own sandbox root; each child is opened O_DIRECTORY|O_NOFOLLOW relative
    to that fd; only a directory BOSS's uid owns is changed, by fchmod on the open fd (rwx for
    all, setgid kept). Objects themselves (0444 by design) and anything else are never
    touched."""
    if run_uid is None:
        return []
    objects_fd = _open_dir_chain(str(Path(workspace) / ".git" / "objects"),
                                 trusted=str(trusted_root) if trusted_root else None)
    if objects_fd is None:
        return []
    me = os.geteuid()
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    changed: list[str] = []

    def fix(fd: int, label: str) -> None:
        st = os.fstat(fd)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != me or st.st_uid == run_uid:
            return
        mode = stat.S_IMODE(st.st_mode)
        if mode | 0o777 != mode:
            os.fchmod(fd, mode | 0o777)
            changed.append(label)

    try:
        with contextlib.suppress(OSError):
            fix(objects_fd, ".git/objects")
        try:
            names = os.listdir(objects_fd)
        except OSError:
            names = []
        for name in names:
            if not _object_dir_name(name):
                continue
            try:
                fd = os.open(name, flags, dir_fd=objects_fd)
            except OSError:
                continue  # a symlink (ELOOP), a file, or gone
            try:
                fix(fd, f".git/objects/{name}")
            except OSError:
                pass
            finally:
                os.close(fd)
    finally:
        os.close(objects_fd)
    if changed:
        log.warning("workspace permissions: %d object director%s under %s opened to the run's "
                    "uid again", len(changed), "y" if len(changed) == 1 else "ies", workspace)
    return changed


def make_writable(path: Any, *, within: Any = None) -> None:
    """The lazy form: `path` (if it exists) and its parent directory. With `within`, nothing is
    touched unless the path resolves inside it (an agent-named path never reaches outside its
    workspace through a symlink). Never raises."""
    p = Path(path)
    if within is not None:
        try:
            p.parent.resolve().relative_to(Path(within).resolve())
        except (ValueError, OSError):
            return
    me = os.geteuid()
    foreign: list[str] = []
    for target in (p.parent, p):
        try:
            st = os.lstat(target)
        except OSError:
            continue
        if stat.S_ISLNK(st.st_mode):
            continue
        if _fix_one(target, st, me) is None:
            foreign.append(str(target))
    if foreign:
        ident = _identity(p.parent)
        if ident is not None:
            _as_run_uid(ident, _CHMOD_PATHS, *foreign)


def usable_mode(mode: int, *, is_dir: bool) -> int:
    """`mode` opened to every uid in a run directory (only that run and BOSS can enter it):
    read+write for all, directories enterable, and EXECUTE FOR ALL WHEN ANYONE HAD IT. Never
    drops a bit. The one formula behind open_tree and copy_tree."""
    if is_dir:
        return mode | 0o2777
    return mode | 0o666 | (0o111 if mode & 0o111 else 0)


def open_tree(root: Any) -> int:
    """Every entry BOSS owns under `root` (node_modules included) gets `usable_mode`, so the uid
    that runs what BOSS copied or seeded there can read, write and EXECUTE it. Symlinks are never
    followed. Returns how many entries changed. Never raises."""
    changed = 0
    me = os.geteuid()
    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        for name in ["", *dirnames, *filenames]:
            p = os.path.join(dirpath, name) if name else dirpath
            try:
                st = os.lstat(p)
            except OSError:
                continue
            if st.st_uid != me or stat.S_ISLNK(st.st_mode):
                continue
            is_dir = stat.S_ISDIR(st.st_mode)
            if not (is_dir or stat.S_ISREG(st.st_mode)):
                continue
            mode = stat.S_IMODE(st.st_mode)
            want = usable_mode(mode, is_dir=is_dir)
            if want != mode:
                with contextlib.suppress(OSError):
                    os.chmod(p, want)
                    changed += 1
    return changed


def copy_tree(src: Any, dst: Any, *, ignore: Optional[Callable[..., Any]] = None,
              symlinks: bool = True, open_to_run: bool = True) -> Path:
    """Copy a workspace (or part of one) for ANOTHER uid to run: modes are carried over
    (shutil.copy2) and then opened with `open_tree`, so a file executable in `src` is executable
    in `dst` for whoever runs it — the copy is BOSS's, the run's uid is "other" to it. Links are
    kept as links (npm's relative .bin links resolve inside the copy). Raises what copytree
    raises. `open_to_run=False` (no sandbox uid: BOSS runs it itself) only carries the modes."""
    shutil.copytree(src, dst, dirs_exist_ok=True, symlinks=symlinks, ignore=ignore,
                    copy_function=shutil.copy2)
    if open_to_run:
        open_tree(dst)
    return Path(dst)


def write_text(path: Any, content: str, *, encoding: str = "utf-8") -> None:
    """`Path.write_text` for a BOSS-side write into a run's workspace: on EACCES the path (and its
    parent) are made writable and the write is tried once more. A second failure raises."""
    p = Path(path)
    try:
        p.write_text(content, encoding=encoding)
    except PermissionError:
        make_writable(p)
        p.write_text(content, encoding=encoding)
    # A file BOSS writes stays editable by the run: its uid has no supplementary groups, so
    # only the other bits reach it (safe: the run directory is <uid>:boss 2770).
    with contextlib.suppress(OSError):
        if p.stat().st_uid == os.geteuid():
            os.chmod(p, (p.stat().st_mode & 0o7777) | 0o666)


def write_bytes(path: Any, content: bytes) -> None:
    """`write_text`'s byte-exact twin: the same EACCES retry and run-editable mode, no codec."""
    p = Path(path)
    try:
        p.write_bytes(content)
    except PermissionError:
        make_writable(p)
        p.write_bytes(content)
    with contextlib.suppress(OSError):
        if p.stat().st_uid == os.geteuid():
            os.chmod(p, (p.stat().st_mode & 0o7777) | 0o666)


# --- SNAPSHOT AND RESTORE ARE BYTE-EXACT ---------------------------------------------------------
# A build snapshots files (frozen tests, implementation files around the mutation probe) and
# writes them back. That used to be `read_text(errors="ignore")` + `write_text`: every byte that
# is not UTF-8 was dropped and every CRLF became LF. A binary under tests/ (the vigil parquet
# fixtures, 2026-12-28) came back as VALID UTF-8, so the diff no longer saw a binary and the
# build's commits pushed six corrupted fixtures ("BOSS proposal update: ...parquet").

def snapshot_files(root: Any, paths: Any) -> dict[str, bytes]:
    """The exact bytes of every regular file of `paths` (relative to `root`) that exists."""
    base = Path(root)
    out: dict[str, bytes] = {}
    for rel in paths or ():
        f = base / rel
        if f.is_file():
            out[str(rel)] = f.read_bytes()
    return out


def snapshot_texts(snapshot: Mapping[str, bytes]) -> dict[str, str]:
    """The TEXT files of a snapshot (strict UTF-8). A binary is left out: no text logic (a
    mutation plant, a test count) ever edits one."""
    out: dict[str, str] = {}
    for rel, raw in snapshot.items():
        if b"\x00" in raw:
            continue
        try:
            out[rel] = raw.decode("utf-8")
        except UnicodeDecodeError:
            continue
    return out


def restore_files(root: Any, snapshot: Mapping[str, bytes]) -> None:
    """Put every file of `snapshot` back exactly as it was taken."""
    base = Path(root)
    for rel, raw in snapshot.items():
        write_bytes(base / rel, raw)


def read_text_or_none(path: Any) -> Optional[str]:
    """A file's text, or None when it is missing or binary: never a lossy decode."""
    p = Path(path)
    if not p.is_file():
        return None
    return snapshot_texts({"f": p.read_bytes()}).get("f")


def tidies_workspace(fn: Callable[..., Any]) -> Callable[..., Any]:
    """For an agent's `run_role(prompt, cwd, *, read_only=...)`: after every turn that could
    change files, the workspace is normalized, so nothing the agent copied in read-only can
    stop BOSS (or the next stage) from writing it."""

    @functools.wraps(fn)
    def run_role(self, prompt, cwd, *args, **kwargs):
        try:
            return fn(self, prompt, cwd, *args, **kwargs)
        finally:
            if not kwargs.get("read_only"):
                with contextlib.suppress(Exception):
                    normalize(cwd)

    run_role.__boss_tidies_workspace__ = True  # type: ignore[attr-defined]
    return run_role


def tidies_after_command(fn: Callable[..., Any]) -> Callable[..., Any]:
    """For a sandbox's `run(command, ...)`: after EVERY command (install, build, the test run),
    the workspace is normalized, as an agent turn's is. A Playwright run leaves test-results/
    readable only by the sandbox uid, and BOSS then crashed reading it three times in a row
    (node_modules/.bin, test-results/.last-run.json, test-results/go.mod)."""

    @functools.wraps(fn)
    def run(self, *args, **kwargs):
        try:
            return fn(self, *args, **kwargs)
        finally:
            with contextlib.suppress(Exception):
                if getattr(self, "path", None):
                    normalize(self.path)

    run.__boss_tidies_after_command__ = True  # type: ignore[attr-defined]
    return run
