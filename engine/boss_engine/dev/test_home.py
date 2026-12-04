"""NO TEST TOUCHES THE REAL HOME (2026-12-03: a test run deleted 9 of the operator's real backups).

While `boss prune` grew a pre-upgrade-backup retention step (PR #449), existing tests ran
scripts/install/prune.sh with the developer's own environment: it resolved "$HOME/boss-backups"
to the operator's real directory and trimmed it. Nothing in the suites kept HOME away from them.

Every pytest suite's conftest calls `activate()` FIRST, before anything reads HOME:

* THE SESSION'S HOME is a fresh temporary directory (HOME and the XDG directories), with a git
  identity of its own (GIT_CONFIG_GLOBAL), so `~`, `Path.home()`, "$HOME/boss-backups",
  "$HOME/.boss" and an install's default paths all resolve inside it. Each test then gets a HOME
  of its own (the `isolated_home` autouse fixture the conftests re-export).
* A CHILD PROCESS started with an explicit env that has no HOME gets the test's HOME (bash
  expands `~` from the password database when HOME is unset: the real home).
* THE GUARD (a Python audit hook, installed once per process) refuses, with PermissionError, any
  file operation under the real home's BOSS paths (`~/boss*`, `~/.boss*`) and any write, delete
  or rename anywhere else under the real home (the checkout and the interpreter aside), and any
  child process started with the real home as its HOME or cwd, or naming a BOSS path there.
  Every refusal is recorded with the test that made it, and the session fails at its end
  (`pytest_sessionfinish`), listing them.

The shell runners do the same with scripts/lib/test_home.sh.
"""
from __future__ import annotations

import os
import pwd
import shutil
import site
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Optional

#: Top-level names under the real home that are BOSS's: never touched by a test, read or write.
PROTECTED_PREFIXES = ("boss", ".boss")
_WRITE_EVENTS = frozenset({"os.remove", "os.rmdir", "os.rename", "os.mkdir", "shutil.rmtree",
                           "os.chmod", "os.chown", "os.truncate", "os.symlink", "os.link",
                           "os.utime", "shutil.move", "shutil.copyfile", "shutil.copytree"})
_PATH_EVENTS = _WRITE_EVENTS | frozenset({"open", "os.listdir", "os.scandir", "glob.glob",
                                          "os.chdir"})
_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND


class _State:
    active = False
    real_home: Optional[Path] = None
    session_home: Optional[Path] = None
    allowed: tuple[str, ...] = ()
    protected_root: str = ""
    current: str = "(collection)"
    violations: list[str] = []
    counter = 0
    in_hook = False
    reported = False


STATE = _State()


def real_home() -> Optional[Path]:
    """The account's home from the password database: what `~` means when HOME is not ours."""
    try:
        home = Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
    except (KeyError, OSError):
        return None
    # A home of "/" (some containers) would put every path under it: no guard is meaningful.
    return home if str(home) not in ("/", "") and home.is_dir() else None


def _norm(path: Any) -> Optional[str]:
    if isinstance(path, int) or path is None:
        return None
    try:
        raw = os.fsdecode(os.fspath(path))
    except TypeError:
        return None
    if not raw:
        return None
    # abspath, never resolve(): resolving would itself fire audited events and follow links
    # the test did not ask for.
    return os.path.abspath(raw)


def _under(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def is_protected(path: str) -> bool:
    """A path under the real home's BOSS entries (~/boss, ~/boss-backups, ~/.boss, …)."""
    home = STATE.protected_root
    if not home or not _under(path, home) or path == home:
        return False
    first = path[len(home):].lstrip(os.sep).split(os.sep, 1)[0]
    return first.startswith(PROTECTED_PREFIXES)


def _violates(event: str, path: str, *, write: bool) -> bool:
    home = STATE.protected_root
    if not home or not _under(path, home):
        return False
    if any(_under(path, root) for root in STATE.allowed):
        return False
    if is_protected(path):
        return True
    return write


def _record(what: str) -> None:
    STATE.violations.append(f"{STATE.current}: {what}")
    raise PermissionError(f"test isolation: {what} — tests run with a temporary HOME and never "
                          "touch the real home directory (engine/boss_engine/dev/test_home.py)")


def _hook(event: str, args: tuple) -> None:
    if not STATE.active or STATE.in_hook:
        return
    if event in _PATH_EVENTS:
        if not args:
            return
        write = event in _WRITE_EVENTS
        if event == "open":
            mode = args[1] if len(args) > 1 else None
            flags = args[2] if len(args) > 2 else 0
            write = bool((isinstance(mode, str) and any(ch in mode for ch in "wax+"))
                         or (isinstance(flags, int) and flags & _WRITE_FLAGS))
        pairs = [(args[0], write)]
        if event in ("shutil.copyfile", "shutil.copytree", "os.symlink", "os.link"):
            pairs = [(args[0], False)]       # the source (or link target) is only read
        if event in ("os.rename", "os.symlink", "os.link", "shutil.move", "shutil.copyfile",
                     "shutil.copytree") and len(args) > 1:
            pairs.append((args[1], True))
        for raw, is_write in pairs:
            path = _norm(raw)
            if path and _violates(event, path, write=is_write):
                STATE.in_hook = True
                try:
                    _record(f"{event} {path}")
                finally:
                    STATE.in_hook = False
    elif event == "subprocess.Popen":
        _executable, argv, cwd, env = (list(args) + [None] * 4)[:4]
        home = STATE.protected_root
        problems = []
        if env is not None and home:
            given = env.get("HOME") if hasattr(env, "get") else None
            if given is not None and _norm(given) == home:
                problems.append("a child process with the real HOME")
        cwd_path = _norm(cwd)
        if cwd_path and (is_protected(cwd_path) or cwd_path == home):
            problems.append(f"a child process in {cwd_path}")
        for item in argv if isinstance(argv, (list, tuple)) else [argv]:
            if isinstance(item, (str, bytes, os.PathLike)):
                text_ = os.fsdecode(os.fspath(item))
                for token in text_.replace("=", " ").replace(":", " ").split():
                    path = _norm(token) if token.startswith(("/", "~")) else None
                    if path and token.startswith("~"):
                        path = None          # `~` in an argument is the child's HOME (ours)
                    if path and is_protected(path) and not any(_under(path, r) for r in STATE.allowed):
                        problems.append(f"a child process naming {path}")
        if problems:
            STATE.in_hook = True
            try:
                _record("; ".join(problems))
            finally:
                STATE.in_hook = False


_ORIGINAL_POPEN_INIT = subprocess.Popen.__init__


def _popen_init(self, args, *pargs, **kwargs):  # noqa: ANN001
    """A child given an explicit env without HOME gets the test's HOME, never the real one."""
    env = kwargs.get("env")
    if STATE.active and env is not None and hasattr(env, "get") and "HOME" not in env \
            and b"HOME" not in env:
        env = dict(env)
        env["HOME"] = os.environ.get("HOME", str(STATE.session_home or ""))
        kwargs["env"] = env
    return _ORIGINAL_POPEN_INIT(self, args, *pargs, **kwargs)


def _allowed_roots(repo_root: Path) -> tuple[str, ...]:
    roots = {str(repo_root), sys.prefix, sys.base_prefix, sys.exec_prefix,
             os.path.abspath(tempfile.gettempdir())}
    try:
        roots.update(site.getsitepackages())
    except AttributeError:
        pass
    try:
        roots.add(site.getusersitepackages())
    except AttributeError:
        pass
    # A git worktree's metadata lives in the main checkout's .git.
    dot_git = repo_root / ".git"
    try:
        if dot_git.is_file():
            line = dot_git.read_text(encoding="utf-8").strip()
            if line.startswith("gitdir:"):
                gitdir = Path(line.split(":", 1)[1].strip())
                roots.add(str(gitdir.parent.parent if gitdir.parent.name == "worktrees" else gitdir))
    except OSError:
        pass
    for extra in os.environ.get("BOSS_TEST_HOME_ALLOW", "").split(os.pathsep):
        if extra.strip():
            roots.add(os.path.abspath(extra.strip()))
    return tuple(sorted(os.path.abspath(r) for r in roots if r))


def activate(repo_root: Path) -> Path:
    """Give this process a temporary HOME and install the guard. Idempotent: the first call
    wins (every suite's conftest calls it; one pytest process may load several)."""
    if STATE.session_home is not None:
        return STATE.session_home
    home = real_home()
    STATE.real_home = home
    STATE.protected_root = str(home) if home else ""
    session = Path(tempfile.mkdtemp(prefix="boss-test-home-")).resolve()
    STATE.session_home = session
    gitconfig = session / ".gitconfig"
    gitconfig.write_text("[user]\n\tname = BOSS Test\n\temail = boss-test@example.invalid\n"
                         "[init]\n\tdefaultBranch = main\n[safe]\n\tdirectory = *\n",
                         encoding="utf-8")
    # Nor does the Docker CLI's own config come from the real home: a test reading the
    # developer's ~/.docker/config.json (an installer's credential-helper check) is not repeatable.
    docker_config = os.environ.get("DOCKER_CONFIG")
    if docker_config and home and _under(os.path.abspath(os.path.expanduser(docker_config)), str(home)):
        del os.environ["DOCKER_CONFIG"]
    # THE INTERPRETER'S PACKAGES STAY WHERE THEY ARE. Python finds the user's site-packages
    # (pip install --user: lxml on the laptop) from HOME when it starts: a child Python started
    # with the temporary HOME would lose them (a SAML guard failed on `import lxml`, 2026-12-04).
    # PYTHONUSERBASE pins it, read before HOME moves; HOME itself is still the temporary one.
    if not os.environ.get("PYTHONUSERBASE"):
        try:
            os.environ["PYTHONUSERBASE"] = site.getuserbase()
        except AttributeError:
            pass
    os.environ["HOME"] = str(session)
    os.environ["GIT_CONFIG_GLOBAL"] = str(gitconfig)
    for name, sub in (("XDG_CONFIG_HOME", ".config"), ("XDG_CACHE_HOME", ".cache"),
                      ("XDG_DATA_HOME", ".local/share"), ("XDG_STATE_HOME", ".local/state")):
        os.environ[name] = str(session / sub)
    # BOSS's own path overrides, when the developer's shell exports them, must not point a test at
    # the real install: unset, they fall back to the temporary HOME.
    for name in ("BOSS_BACKUP_DIR", "BOSS_INSTALL_DIR", "BOSS_HOME", "BOSS_BIN_DIR"):
        value = os.environ.get(name)
        if value and home and _under(os.path.abspath(os.path.expanduser(value)), str(home)) \
                and not _under(os.path.abspath(value), str(repo_root)):
            del os.environ[name]
    STATE.allowed = _allowed_roots(repo_root.resolve()) + (str(session),)
    if home is not None:
        subprocess.Popen.__init__ = _popen_init  # type: ignore[method-assign]
        sys.addaudithook(_hook)
        STATE.active = True
    import atexit

    atexit.register(shutil.rmtree, str(session), True)
    return session


def enter_test(nodeid: str) -> Path:
    """A fresh HOME for one test, under the session's; returns it."""
    STATE.current = nodeid
    STATE.counter += 1
    base = STATE.session_home or Path(tempfile.mkdtemp(prefix="boss-test-home-"))
    path = base / "t" / str(STATE.counter)
    path.mkdir(parents=True, exist_ok=True)
    return path


def session_failed(session: Any) -> bool:
    """At the session's end: report every refusal and fail the run. True when it did."""
    if not STATE.violations:
        return False
    if STATE.reported:
        session.exitstatus = 1
        return True
    STATE.reported = True
    lines = ["", "TEST ISOLATION: tests reached the real home directory "
             "(engine/boss_engine/dev/test_home.py):"]
    seen: set[str] = set()
    for item in STATE.violations:
        if item not in seen:
            seen.add(item)
            lines.append(f"  - {item}")
    sys.stderr.write("\n".join(lines) + "\n")
    session.exitstatus = 1
    return True


# ─── what each conftest re-exports (`from boss_engine.dev.test_home import *`) ─────────────────

try:
    import pytest
except ImportError:  # pragma: no cover — imported by the product image, which has no pytest
    pytest = None  # type: ignore[assignment]

if pytest is not None:
    @pytest.fixture(autouse=True)
    def isolated_home(request, monkeypatch):  # noqa: ANN001
        """Every test runs with a HOME of its own (never the real one)."""
        path = enter_test(request.node.nodeid)
        monkeypatch.setenv("HOME", str(path))
        yield path
        STATE.current = "(between tests)"

    def pytest_sessionfinish(session, exitstatus):  # noqa: ANN001, ARG001
        session_failed(session)

    __all__ = ["isolated_home", "pytest_sessionfinish"]
else:  # pragma: no cover
    __all__ = []
