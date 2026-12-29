"""EphemeralSandbox — a per-task, isolated working tree where a CodeAgent can
clone a repo, edit files, build, and run tests, then hand BOSS a real `git diff`.

This is the *front half* of the coding flow the architecture doc describes: the
place (and the ONLY place) code is cloned, edited, and tested. It deliberately
reuses the executable-allowlist + timeout safety proven in
``sandbox_validation.py`` so an agent can run build/test commands without
arbitrary shell access.

Phase 0 runs this in BOSS infra (a local temp dir). Phase 2 runs the same code
inside the customer's trust boundary (the BOSS Runner) — nothing here assumes
where it executes.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import contextlib
import logging
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import tempfile
import time
from typing import Any, Optional

from ..config import Settings
from . import owned_process
from ..schemas import FileChange
from .agent_env import SECRET_SHAPED, agent_environment
from .scheduling import low_priority
from .repo_files import MAX_FILE_BYTES, RepoFiles


#: Words that are shells, not programs. Seeing one as argv[0] means the caller wrote a shell
#: command and sandbox.run does not use a shell.
_SHELL_BUILTINS = frozenset({
    "[", "[[", "test", "if", "then", "else", "fi", "for", "while", "do", "done",
    "cd", "export", "source", ".", "eval", "exec", "set", "unset",
})

#: Operators that are shell syntax when they stand ALONE as a word.
#:
#: Scanning the raw string for these characters was wrong: it rejected
#: `python3 -c 'print(42)'`, where the parens are inside a quoted ARGUMENT and mean nothing to
#: anyone. shlex already knows what is quoted, so ask it — an operator that survives tokenising
#: as its own word is a real operator; one inside a quoted string is just text.
_SHELL_OPERATORS = frozenset({"&&", "||", "|", ";", ";;", ">", ">>", "<", "&"})


#: Characters that mean something to a shell when they are NOT inside quotes.
_SHELL_METACHARS = "&|;<>`"


_log = logging.getLogger(__name__)

#: Where package and browser downloads are kept BETWEEN sandboxes.
#:
#: Every stage gets a fresh shallow clone in a fresh temp dir — `provision` is per task, and
#: the warm-pool / per-repo cache that would avoid this is a microVM feature that is still
#: stubbed. So `npm install` and `playwright install` run again for each one, and with no
#: shared cache they re-download rather than re-link. Playwright browsers alone are hundreds of
#: megabytes.
#:
#: THIS CHANGES NOTHING ABOUT WHAT IS INSTALLED. npm still resolves from the lockfile and
#: verifies integrity; Playwright still checks it has the exact browser build it expects. The
#: cache only decides whether the bytes come off the network or off the disk, so a stale or
#: missing cache is a slow run, never a wrong one.
#:
#: Outside the clone on purpose: anything under the working tree is deleted with it, and
#: `git add -A` would otherwise sweep it into the diff.
_TOOL_CACHE_ROOT = os.environ.get("BOSS_SANDBOX_TOOL_CACHE", "/var/tmp/boss-tool-cache")


def _scratch_browsers_env() -> dict:
    """Playwright's hermetic mode (PLAYWRIGHT_BROWSERS_PATH=0): each project downloads its
    browsers into its own node_modules, which only that run's uid writes. Never a directory two
    sandboxes share (one project's browser binaries run by another), and never the image's
    root-owned /opt/pw-browsers."""
    return {"PLAYWRIGHT_BROWSERS_PATH": "0"}


def _shared_tool_caches() -> dict:
    """Env pointing npm and Playwright at a cache that outlives one sandbox."""
    try:
        npm = Path(_TOOL_CACHE_ROOT) / "npm"
        pw = Path(_TOOL_CACHE_ROOT) / "playwright"
        npm.mkdir(parents=True, exist_ok=True)
        pw.mkdir(parents=True, exist_ok=True)
        # THE NPM CACHE IS BOSS'S (BOSSAPP-1325): it holds every project's package tarballs,
        # private ones included. A sandboxed run has its own npm cache (sandbox_identity.env);
        # only the browsers stay readable to it.
        import os as _os_

        # A mode BOSS cannot set (a volume owned by another uid) never costs the cache: the
        # browsers' path below is kept either way (BOSSAPP-1327).
        for _path, _mode in ((Path(_TOOL_CACHE_ROOT), 0o711), (npm, 0o700), (pw, 0o755)):
            try:
                _os_.chmod(_path, _mode)
            except OSError as _exc:
                _log.warning("sandbox tool cache: could not set %o on %s (%s)", _mode, _path,
                             _exc)
    except Exception as exc:  # noqa: BLE001
        # An unwritable cache path must not stop a build: fall back to the tool defaults and
        # simply be as slow as before.
        _log.warning("sandbox tool cache unavailable at %s (%s); running uncached",
                     _TOOL_CACHE_ROOT, exc)
        # Never the image's own /opt/pw-browsers: it holds only BOSS's headless shell and is
        # root-owned, so a build's `playwright install chromium` would fail writing there
        # (BOSSAPP-1458). A scratch directory any build can download into, as before the cache.
        return _scratch_browsers_env()
    # The browsers: BOSS's shared, install-wide copy on the toolchain cache volume when this
    # process has one (playwright_cache — downloaded once, read-only to builds), else the old
    # per-container directory.
    try:
        from .playwright_cache import browsers_dir

        shared = browsers_dir()
        if shared is not None:
            pw = shared
    except Exception:  # noqa: BLE001 — a cache is an optimisation
        pass
    return {
        "npm_config_cache": str(npm),
        "PLAYWRIGHT_BROWSERS_PATH": str(pw),
    }



def _looks_like_shell(command: str) -> bool:
    import shlex as _shlex

    try:
        # posix=False KEEPS the quotes on each token, which is the whole point: it is the only
        # way to tell `python3 -c 'print(42)'` (parens are an argument) from `echo $(date)`
        # (substitution the shell would perform). posix=True strips quotes and makes them
        # indistinguishable, which rejected legitimate commands and broke two suites.
        tokens = _shlex.split(command or "", posix=False)
    except ValueError:
        return False  # unbalanced quotes — a different error, reported elsewhere
    if not tokens:
        return False
    if tokens[0].strip("'\"") in _SHELL_BUILTINS:
        return True
    for token in tokens:
        if token[:1] in ("'", '"'):
            continue  # a quoted argument is text, whatever it contains
        if token in _SHELL_OPERATORS:
            return True
        if any(ch in _SHELL_METACHARS for ch in token) or "$(" in token:
            return True
    return False


#: How long to keep reading a killed command's output before giving up on it. The command is
#: already dead; this only bounds how long a grandchild holding the pipe open can cost us.
_DRAIN_SECONDS = 10


def looks_like_shell(command: str) -> bool:
    """Public alias — the engine-native agent's tool layer applies the same rule."""
    return _looks_like_shell(command)


#: Never an allowlist entry, whatever BOSS_SANDBOX_VALIDATION_ALLOWED_COMMANDS says: a shell
#: (sandbox commands run WITHOUT one, and an allowed shell would run any line) or a way to run
#: as someone else or to run whatever it is handed.
NEVER_ALLOWED = frozenset({"sh", "bash", "zsh", "dash", "ksh", "mksh", "fish", "csh", "tcsh",
                           "env", "sudo", "su", "doas", "xargs", "nohup", "eval", "exec",
                           "busybox", "setpriv", "runuser", "pkexec", "chroot", "nsenter",
                           "unshare", "setsid", "timeout", "nice", "stdbuf"})
#: An entry is a program name looked up on PATH (`gwlint`) or an absolute path to one program
#: (`/opt/partner-tools/bin/lint`): letters, digits and `._+-` only — no shell metacharacters,
#: no spaces, no `..`, no relative path.
_ALLOW_ENTRY = re.compile(
    r"^(?:[A-Za-z0-9][A-Za-z0-9._+-]*|(?:/[A-Za-z0-9._+-]+)+)$")


def allowlist_entry_problem(entry: str) -> Optional[str]:
    """Why one BOSS_SANDBOX_VALIDATION_ALLOWED_COMMANDS entry is not used, or None."""
    word = str(entry or "").strip()
    if not _ALLOW_ENTRY.match(word):
        return (f"{word!r} is not a program name or an absolute path (letters, digits and . _ + -"
                " only; no spaces, shell characters or relative paths)")
    if word.startswith("/") and any(part in (".", "..") for part in word.split("/")):
        return f"{word!r} is not a normalised absolute path"
    if Path(word).name in NEVER_ALLOWED:
        return (f"{word!r} would run anything it is handed (a shell or a way to become another "
                "user), so it is never allowed")
    return None


def allowed_executables(settings) -> frozenset[str]:
    """THE ONE READING of BOSS_SANDBOX_VALIDATION_ALLOWED_COMMANDS: its entries that pass
    `allowlist_entry_problem`; the rest are dropped and logged, never half-honoured. Every
    check of a sandbox command reads this (the coding agent's tools, EphemeralSandbox.run,
    validation, the onboarding check)."""
    raw = str(getattr(settings, "sandbox_validation_allowed_commands", "") or "")
    kept: set[str] = set()
    for item in raw.split(","):
        word = item.strip()
        if not word:
            continue
        problem = allowlist_entry_problem(word)
        if problem:
            _log.warning("sandbox allowlist entry ignored: %s", problem)
            continue
        kept.add(word)
    return frozenset(kept)


def allowlist_problems(settings) -> list[str]:
    """Every entry of the allowlist that is not used, and why (said by `boss check-onboarding`)."""
    raw = str(getattr(settings, "sandbox_validation_allowed_commands", "") or "")
    return [p for item in raw.split(",") if item.strip()
            for p in [allowlist_entry_problem(item.strip())] if p]


def assert_allowed_executable(executable: str, settings) -> None:
    """Validate one executable name against the sandbox allowlist.

    Module-level so the coding agent's `bash` tool and `EphemeralSandbox.run`
    share ONE allowlist. A second copy of this rule is a second place for it to
    drift, and the drift would not be visible until something ran that should
    not have.
    """
    candidate = executable[2:] if executable.startswith("./") else executable
    allowed = allowed_executables(settings)
    if candidate.startswith("/") and candidate in allowed:
        # AN ABSOLUTE PATH THE OPERATOR LISTED, exactly as listed (a partner's linter
        # installed outside PATH); any other path is still refused below.
        return
    if "/" in candidate or "\\" in candidate or candidate.startswith(".."):
        raise SandboxError(
            "Sandbox commands must use allowlisted executable names or repo-local "
            "wrappers (./mvnw, ./gradlew), not arbitrary paths."
        )
    if candidate not in allowed:
        if candidate in _SHELL_BUILTINS or _looks_like_shell(executable):
            raise SandboxError(
                f"{executable!r} is shell syntax, and sandbox commands run WITHOUT a "
                "shell — the first word is executed directly, so operators like "
                "[ ] && || | ; > cannot work. Give one plain command "
                "(e.g. 'npm run verify') and put any conditional logic inside a script "
                "the repo already has.")
        raise SandboxError(
            f"Executable is not allowlisted: {executable}. Allowed: "
            f"{', '.join(sorted(allowed)) or '(none configured)'}.")


def _kill_process_group(proc) -> None:
    """Kill the command AND anything it started.

    Killing only the process we spawned leaves Playwright's webServer, a vite dev server, or a
    stray node running — each of which holds the stdout pipe open, which is the thing that
    turns a timeout into a permanent hang. `start_new_session=True` at spawn is what makes
    there be a group to kill.
    """
    import signal

    # `os.getpgid(proc.pid)` IS NOT ENOUGH, and the case where it fails is the case that
    # matters. By the time a command has hung this way the parent has usually already exited
    # and been reaped, so its pid no longer resolves — getpgid raises ProcessLookupError — while
    # the process GROUP is very much alive with the grandchild in it. Falling back to
    # `proc.kill()` there kills a process that is already dead and leaves the server holding the
    # pipe, which is silently doing nothing in the one situation this function exists for.
    #
    # Spawned with `start_new_session=True`, the child is the group leader, so the group id IS
    # its pid — usable whether or not the process itself still exists.
    for target in (_pgid_of(proc), proc.pid):
        if target is None:
            continue
        try:
            os.killpg(target, signal.SIGKILL)
            return
        except (ProcessLookupError, PermissionError, OSError):
            continue
    try:
        proc.kill()
    except Exception:  # noqa: BLE001 — best effort; the drain that follows is still bounded
        pass


def _pgid_of(proc):
    """The process group, while the process still exists to ask about."""
    try:
        return os.getpgid(proc.pid)
    except (ProcessLookupError, PermissionError, OSError, AttributeError):
        return None


def _mb(size: Optional[int]) -> str:
    """9437184 -> "9 MB"; small sizes in KB."""
    n = int(size or 0)
    if n >= 1024 * 1024:
        return f"{n / (1024 * 1024):.0f} MB"
    return f"{max(1, n // 1024)} KB"


class SandboxError(RuntimeError):
    pass


@dataclass
class CommandResult:
    command: str
    argv: list[str]
    exit_code: Optional[int]
    duration_ms: int
    timed_out: bool
    stdout: str
    stderr: str
    tampered: bool = False

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out


@dataclass
class DiffSummary:
    files_changed: int
    additions: int
    deletions: int
    paths: list[str] = field(default_factory=list)



def _tidies_after_command(fn):
    """workspace_perms.tidies_after_command, imported late (no import cycle at module load)."""
    import functools

    @functools.wraps(fn)
    def run(self, *args, **kwargs):
        from .workspace_perms import tidies_after_command
        return tidies_after_command(fn)(self, *args, **kwargs)

    run.__boss_tidies_after_command__ = True
    return run


def _runner_retained(path) -> bool:
    try:
        from .runner_dispatch import retained
    except Exception:  # noqa: BLE001 — teardown never fails over this
        return False
    return retained(path)


class EphemeralSandbox:
    """One isolated clone per task. Use as a context manager so the working tree
    is always torn down, even on failure::

        with EphemeralSandbox(settings, task_id="tsk_123") as sbx:
            sbx.provision(owner, repo, base_branch="main", token=tok)
            sbx.run("pytest -q")
            files = sbx.diff()
    """

    def __init__(self, settings: Settings, *, task_id: str):
        self.settings = settings
        self.task_id = task_id
        self.path: Optional[Path] = None
        self.base_branch: Optional[str] = None
        self.work_branch: Optional[str] = None
        self.base_sha: Optional[str] = None
        self.diff_base_sha: Optional[str] = None
        self._owns_dir = False
        self._provisioning = False
        self._private_staging: Optional[Path] = None
        self._repo_files: Optional[RepoFiles] = None
        # Set True only when `provision()` actually fetched+reset an existing warm
        # checkout instead of cloning — the lineage-sandbox cost claim must follow what
        # happened here, not what was merely requested.
        self.warm_reused = False

    # -- lifecycle ----------------------------------------------------------
    def __enter__(self) -> "EphemeralSandbox":
        return self

    def __exit__(self, *exc) -> None:
        self.teardown()

    def _root(self) -> Path:
        configured = self.settings.sandbox_root_path
        if configured:
            root = Path(configured).expanduser().resolve()
        else:
            root = Path(tempfile.gettempdir()) / "boss-sandboxes"
        # Owner-only (private_dirs, BOSSAPP-1325): an unisolated sandbox's tree is another
        # project's code to every sandboxed uid on the machine.
        from .private_dirs import ensure_private

        return ensure_private(root)

    def provision(
        self, owner: str, repo: str, *, base_branch: str = "main",
        work_branch: Optional[str] = None, token: Optional[str] = None,
        repo_host: str = "github", egress: Optional[Any] = None,
        warm_dir: Optional[Any] = None, reuse_warm: bool = False, web_base: str = "",
    ) -> Path:
        """Credentialed Git sees only a private checkout, before any workload can touch it.

        Publication is an atomic directory rename. After that point, Git in this checkout
        always runs with the workload's authority and never receives BOSS's Git credentials.
        A config blacklist is not sufficient: filters, includes, hooks and fsmonitor all
        execute commands, and the workload is allowed to mutate its own Git metadata.

        ``warm_dir`` (the lineage's claimed sandbox path — `lineage_sandbox.claim().run_dir`)
        pins where this clone lands so a later round of the SAME lineage can find it again.
        ``reuse_warm`` says that round found the path already live: fetch+reset it in place
        instead of paying for a fresh clone.
        """
        if self.path is not None:
            raise SandboxError("Sandbox already provisioned.")
        if reuse_warm and warm_dir and (Path(warm_dir) / ".git").exists():
            return self._provision_warm(
                owner, repo, base_branch=base_branch, work_branch=work_branch,
                token=token, repo_host=repo_host, egress=egress, warm_dir=Path(warm_dir),
                web_base=web_base,
            )
        from .sandbox_identity import current, mode

        self._sandbox = current()
        self._git_owner = owned_process.current_owner()
        if self._sandbox is None and mode() == "required":
            raise SandboxError("sandbox isolation requires an active run identity")
        root = self._sandbox.run_dir.parent if self._sandbox is not None else self._root()
        staging = Path(tempfile.mkdtemp(prefix=".boss-git-", dir=root))
        # mkdtemp honors the requested 0o700 bits, but a parent directory with the
        # setgid bit set (e.g. a shared sandbox root) still forces setgid onto this
        # new directory regardless of the mode passed to mkdir(2). Strip it explicitly
        # so private staging is never group-executable beyond the owning process.
        os.chmod(staging, 0o700)
        from .resource_ledger import claim_dir, release_dir

        claim_dir(staging)
        self._private_staging = staging
        self._provisioning = True
        try:
            self._provision(owner, repo, base_branch=base_branch, work_branch=work_branch,
                            token=token, repo_host=repo_host, egress=egress, web_base=web_base)
            assert self.path is not None
            # THE TREE THIS RUN STARTS FROM (base branch, or the resumed checkpoint): the diff is
            # measured from here, so an agent's own `git commit` cannot hide its work
            # (HelpDesk crun_a3a733ed: HEAD moved, impl_files 0, "code written" failed).
            self.diff_base_sha = self._git(["rev-parse", "HEAD"]).strip() or None
            # Pin the verified directory before publication; later reads never reopen an
            # attacker-replaced workspace pathname. The staging parent remains private.
            self._repo_files = RepoFiles(self.path)
            if warm_dir is not None:
                # Land ON the lineage's claimed path (not a random tempdir) so the next round
                # of this same lineage finds a live checkout here and can reuse it.
                destination = Path(warm_dir)
                destination.parent.mkdir(parents=True, exist_ok=True)
                if destination.exists():
                    shutil.rmtree(destination, ignore_errors=True)
            else:
                destination_root = self._sandbox.run_dir if self._sandbox is not None else self._root()
                destination = Path(tempfile.mkdtemp(prefix=f"{self.task_id}-", dir=destination_root))
            os.chmod(self.path, 0o2777 if self._sandbox is not None else 0o700)
            try:
                # Replaces only an empty directory, never follows a planted destination link.
                os.replace(self.path, destination)
            except Exception:
                with contextlib.suppress(OSError):
                    destination.rmdir()
                raise
            self.path = destination
            # .git/info/exclude was written while the checkout sat in BOSS's private staging,
            # so it got the private mode (0600, BOSS's): the run's uid could not read it, and
            # every git the agent ran said "warning: unable to access '.git/info/exclude':
            # Permission denied" (video 2, laptop run 4). Now inside the run directory, it is
            # written again with the mode the run's uid can read.
            self._share_local_excludes()
            # A lineage's claimed path outlives this run — teardown must never rmtree it;
            # purge() (lineage_sandbox's one teardown path) owns that lifecycle instead.
            self._owns_dir = warm_dir is None
            claim_dir(self.path)
            return self.path
        except Exception:
            self.teardown()
            raise
        finally:
            self._provisioning = False
            self._private_staging = None
            # The credential only belonged to private provisioning, never to later Git.
            self._git_env = {}
            self._git_own_config = []
            shutil.rmtree(staging, ignore_errors=True)
            release_dir(staging, "provisioning_ended")

    def _provision(
        self,
        owner: str,
        repo: str,
        *,
        base_branch: str = "main",
        work_branch: Optional[str] = None,
        token: Optional[str] = None,
        repo_host: str = "github",
        egress: Optional[Any] = None,
        web_base: str = "",
    ) -> Path:
        """``web_base`` is the GitHub web origin ``token`` belongs to (github_access_for's base,
        through github_urls.web_base_for): required for a GitHub clone without egress.

        Shallow-clone ``owner/repo`` into a fresh temp dir and check out a work
        branch. ``token`` (PAT or short-lived GitHub-App installation token) is
        used only for the clone URL and is never written to disk.

        ``egress`` (identity.runs.CloneAccess) is the identity path: the clone goes through the
        boss-egress proxy with a credential-free URL, git asks the run's shim for the per-run
        ``boss_egr_`` credential, and NO GitHub token exists anywhere in the sandbox
        (IDENTITY.md §7.10). ``token`` is then ignored."""
        if self._private_staging is None or not self._provisioning:
            raise SandboxError("private Git provisioning is required")
        self.path = self._private_staging / "checkout"
        self.path.mkdir(mode=0o700)
        os.chmod(self.path, 0o700)  # strip any inherited setgid bit, see staging above
        self._owns_dir = True
        self.base_branch = base_branch

        # BOSS-267: the host's authenticated clone-URL form lives in ONE place now.
        # The coding agent works in this clone, so the token never lands in it (IDENTITY.md
        # §7.10): the URL is credential-free and the token rides in the environment of this
        # object's OWN git processes only (never the agent's commands, never `.git/config`).
        from .repo_host import git_access
        legacy_access = git_access(repo_host, owner, repo, token or "", web_base=web_base) \
            if egress is None else None
        clone_url = legacy_access.url if legacy_access is not None else ""
        self._git_env = dict(legacy_access.env) if legacy_access is not None else {}
        egress_config: list[str] = []
        if egress is not None:
            token = None
            self._git_env = {}
            clone_url = egress.clone_url
            for key, value in egress.git_config:
                egress_config += ["-c", f"{key}={value}"]
            # BOSS's OWN git (this object's) asks for the credential through its own environment:
            # the shim socket belongs to the run's uid, and the credential never touches disk.
            own = getattr(egress, "own_git", None)
            if own is not None:
                self._git_env = dict(own.env)
                self._git_own_config = list(own.config)
                # THE CLONE IS BOSS's OWN GIT TOO. Its `-c` list follows the own helper, and the
                # egress config's `credential.helper=` (empty: reset) and shim helper came after
                # it — so the clone asked the shim socket, which belongs to the run's uid:
                # "Permission denied", then "could not read Username" (R2, the real-stack walk).
                egress_config = [a for k, v in egress.git_config if k != "credential.helper"
                                 for a in ("-c", f"{k}={v}")]

        depth = max(1, int(self.settings.sandbox_clone_depth or 1))
        self._git(
            [*egress_config, "clone", "--depth", str(depth), "--branch", base_branch, clone_url, "."],
            redact=token,
        )
        if egress is not None:
            # Keep pushes and fetches on the egress path inside this clone (still no secret on disk:
            # the helper asks the shim at the moment git needs it).
            for key, value in egress.git_config:
                self._git(["config", "--add" if key == "credential.helper" else "--replace-all", key, value])
        # Local identity for the bot author (commits are attributed to BOSS).
        self._git(["config", "user.name", "boss-agent"])
        self._git(["config", "user.email", "boss-agent@users.noreply.github.com"])
        # Per-clone ignore for build/test artifacts so `git add -A` never sweeps
        # them into the diff (uses .git/info/exclude — untracked, repo-safe).
        self._write_local_excludes()
        self.base_sha = self._git(["rev-parse", "HEAD"]).strip()

        # FETCH THE INTEGRATION BRANCH so an agent can reconcile against it.
        # A lineage branch is cloned --depth 1 --branch X, so the agent's world is that branch
        # and nothing else. Asked to merge two apps where one lives on the integration branch,
        # it saw one app and correctly left one app — twice, for $20, because the instruction
        # named a directory that was not in its working tree. GitHub's update-branch declines
        # when there is a real conflict, so tier 1 cannot help either.
        # Fetching it costs one shallow fetch and gives the agent something to actually merge.
        # Best-effort: a repo without the branch, or no network for it, proceeds as before.
        self.integration_ref = None
        self.integration_fetch_error = None
        integration = (getattr(self.settings, "sandbox_integration_branch", None)
                       or "main")
        if base_branch != integration:
            try:
                self._git(["fetch", "--depth", str(depth), "origin",
                           f"{integration}:refs/remotes/origin/{integration}"],
                          redact=token)
                self.integration_ref = f"origin/{integration}"
                self.integration_fetch_error = None
            except Exception as exc:  # noqa: BLE001 — never fail provisioning over this
                self.integration_ref = None
                # RECORD THE FAILURE. The first version swallowed this silently, so when a
                # consolidation produced one app instead of two there was no way to tell
                # whether the fetch had happened, the agent had ignored it, or the prompt was
                # wrong — three very different fixes, and no evidence to choose between them.
                # A best-effort step still has to say whether it succeeded.
                self.integration_fetch_error = f"{type(exc).__name__}: {exc}"[:200]

        self.work_branch = work_branch or f"boss/{self.task_id}"
        # A feedback-iteration clones its own accumulated branch (base_branch == work_branch),
        # so it is already checked out — `checkout -b` would fail on an existing branch. In
        # that case stay on it (diff() is relative to HEAD, so we produce only the new delta).
        self.resumed_from_checkpoint = False
        if self.work_branch != base_branch:
            # RESUME THE WORK BRANCH IF IT ALREADY EXISTS.
            #
            # Stages checkpoint by pushing their files to this branch, so "a failure costs the
            # CURRENT stage, never the run" (see _checkpoint_stage). That promise was only half
            # built: the write side pushed, and this side branched from `base_branch` and
            # ignored the pushed commits entirely. So every re-delivery — a deploy that killed
            # the worker mid-stage, a crash, a lost lease — cloned a tree with none of the
            # completed work in it and re-derived it from nothing. Measured in the comment on
            # the write-tests prompt: ~4.6 min and ~$1 to rewrite a suite that already existed.
            #
            # Checking the branch out instead restores every checkpointed stage, which is what
            # makes the checkpoint worth taking. A branch that does not exist yet — the normal
            # first run — falls through to exactly the old behaviour.
            if self._remote_branch_exists(self.work_branch, token=token):
                self._git(["fetch", "--depth", str(depth), "origin",
                           f"{self.work_branch}:refs/remotes/origin/{self.work_branch}"],
                          redact=token)
                self._git(["checkout", "-b", self.work_branch,
                           f"refs/remotes/origin/{self.work_branch}"])
                self.resumed_from_checkpoint = True
                _log.info(
                    "sandbox resumed task=%s branch=%s — work branch already existed, "
                    "checkpointed stages restored instead of re-run",
                    self.task_id, self.work_branch,
                )
            else:
                self._git(["checkout", "-b", self.work_branch])
        return self.path

    def _provision_warm(
        self, owner: str, repo: str, *, base_branch: str, work_branch: Optional[str],
        token: Optional[str], repo_host: str, egress: Optional[Any], warm_dir: Path,
        web_base: str = "",
    ) -> Path:
        """Reuse a lineage's already-cloned checkout: fetch+reset in place, no `git clone`,
        no fresh install/DB provisioning — that is the whole point of a warm sandbox."""
        from .repo_host import git_access
        from .resource_ledger import claim_dir

        from .sandbox_identity import current, mode

        # EVERY GIT HERE RUNS AS THE RUN'S UID, as on a fresh clone. This checkout's .git was
        # written by the lineage's previous round: a git with BOSS's authority on it (it ran as
        # BOSS: `_sandbox` was never set here) executed whatever that round configured — a
        # filter's clean command on `add -A`, an `ext::` remote on `fetch`. Lineage reuse is
        # keyed on the same uid (lineage_sandbox.claim), so this is the uid that wrote it.
        self._sandbox = current()
        self._git_owner = owned_process.current_owner()
        if self._sandbox is None and mode() == "required":
            raise SandboxError("sandbox isolation requires an active run identity")
        self.path = warm_dir
        self._owns_dir = False  # the lineage, not this run, owns this directory's lifetime
        self.base_branch = base_branch
        self.warm_reused = True
        legacy_access = git_access(repo_host, owner, repo, token or "", web_base=web_base) \
            if egress is None else None
        self._git_env = dict(legacy_access.env) if legacy_access is not None else {}
        self._git_own_config: list[str] = []
        if egress is not None:
            token = None
            own = getattr(egress, "own_git", None)
            if own is not None:
                self._git_env = dict(own.env)
                self._git_own_config = list(own.config)
        self.work_branch = work_branch or f"boss/{self.task_id}"
        fetch_ref = self.work_branch if self.work_branch != base_branch else base_branch
        self._git(["fetch", "origin", fetch_ref], redact=token)
        self._git(["checkout", "-B", self.work_branch, f"origin/{fetch_ref}"])
        self._git(["reset", "--hard", f"origin/{fetch_ref}"])
        self._git(["clean", "-fdx"])
        self.base_sha = self._git(["rev-parse", "HEAD"]).strip() or None
        self.diff_base_sha = self.base_sha
        self.resumed_from_checkpoint = True
        self._write_local_excludes()
        self._repo_files = RepoFiles(self.path)
        claim_dir(self.path)
        return self.path

    def _remote_branch_exists(self, branch: str, *, token: Optional[str]) -> bool:
        """Ask the remote, rather than assuming. Never fatal: if the check itself fails we
        branch from base as before, which is the pre-existing behaviour and always safe."""
        try:
            out = self._git(["ls-remote", "--heads", "origin", branch], redact=token)
            return bool((out or "").strip())
        except Exception:  # noqa: BLE001
            return False

    # Common build/test artifacts a coding agent's test run can generate — kept
    # out of the diff so PRs contain only real source changes.
    _ARTIFACT_PATTERNS = (
        "__pycache__/", "*.pyc", "*.pyo", ".pytest_cache/", ".mypy_cache/",
        ".ruff_cache/", "node_modules/", ".DS_Store", "dist/", "build/",
        "*.egg-info/", ".coverage", "coverage.xml", ".tox/",
        # IaC verify lane (spec 05 T3): terraform/tofu init+plan artifacts must never
        # ride the PR diff (the lane also redirects TF_DATA_DIR out of the checkout).
        ".terraform/", ".terraform.lock.hcl", "*.tfplan",
    )

    #: .git/info/exclude, relative to the checkout.
    _EXCLUDE = ".git/info/exclude"

    def _trusted_root(self) -> Optional[str]:
        """BOSS's own sandbox root above this checkout (only BOSS writes it): where a no-follow
        walk into the checkout starts."""
        isolated = getattr(self, "_sandbox", None)
        if isolated is not None:
            return str(isolated.run_dir.parent)
        from . import workspace_perms

        return workspace_perms.trusted_root_for(self.path)

    def _read_exclude(self) -> Optional[str]:
        """.git/info/exclude ("" when absent), read WITHOUT following a link: the run's uid owns
        this tree, and BOSS must never read (or below, rewrite) a file it pointed the name at."""
        from . import workspace_perms

        data = workspace_perms.read_nofollow(self.path, self._EXCLUDE, trusted=self._trusted_root())
        if data is None:
            # Absent, or a planted link (its target is never read: the link is replaced when
            # written): "". A regular file BOSS may not read: None, left alone.
            where = self.path / ".git" / "info" / "exclude"  # type: ignore[operator]
            return "" if where.is_symlink() or not os.path.lexists(where) else None
        return data.decode("utf-8", errors="replace")

    def _write_exclude(self, text: str) -> None:
        """.git/info/exclude written as a fresh file renamed over the name, through no-follow
        directory fds (workspace_perms.write_nofollow): a planted link to a BOSS file is replaced,
        never written through. 0666 (and a 2777 .git/info) only when the checkout sits inside the
        run's own 2770 run directory, which keeps every other uid out (workspace_perms.shared_mode);
        0600 (0755) anywhere else."""
        from . import workspace_perms

        ident = getattr(self, "_sandbox", None)
        mode = workspace_perms.shared_mode(self.path, 0o666, ident=ident)
        dir_mode = 0o2777 if mode == 0o666 else 0o755
        workspace_perms.write_nofollow(self.path, self._EXCLUDE, text.encode("utf-8"), mode=mode,
                                       trusted=self._trusted_root(), dir_mode=dir_mode)

    def _share_local_excludes(self) -> None:
        """Rewrite .git/info/exclude as it is, with the mode its place now gives it
        (`_write_exclude`: readable by the run's uid inside its own run directory). Best-effort."""
        if self.path is None or getattr(self, "_sandbox", None) is None:
            return
        try:
            existing = self._read_exclude()
            if existing:
                self._write_exclude(existing)
        except OSError:
            pass

    def _write_local_excludes(self) -> None:
        assert self.path is not None
        try:
            existing = self._read_exclude()
            if existing is None:
                return  # not a file BOSS may read: left alone
            self._write_exclude(existing.rstrip("\n") + "\n# BOSS sandbox artifact ignores\n"
                                + "\n".join(self._ARTIFACT_PATTERNS) + "\n")
        except OSError:
            pass  # best-effort; diff still works, just noisier

    def teardown(self) -> None:
        if self._repo_files is not None:
            self._repo_files.close()
            self._repo_files = None
        if self.path and self._owns_dir and _runner_retained(self.path):
            # A boss-runner turn still works in this checkout across the restart (BOSSAPP-828):
            # it is kept, and the re-attached turn carries its tree over and removes it.
            self._owns_dir = False
        if self.path and self._owns_dir and self.path.exists():
            shutil.rmtree(self.path, ignore_errors=True)
        if self.path and self._owns_dir:
            from .resource_ledger import release_dir
            release_dir(self.path, "teardown")
        self.path = None

    # -- commands -----------------------------------------------------------
    @_tidies_after_command
    def run(self, command: str, *, timeout: Optional[int] = None, cwd: Optional[str] = None,
            env: Optional[dict[str, str]] = None) -> CommandResult:
        """Run an allowlisted build/test command inside the sandbox cwd (or an app subdir).

        `env`: values BOSS chose for THIS command (a multi-service app's e2e phase is told where
        the backend it started listens: stack_verify). Added after the allow-list, never a
        credential: a credential-shaped name is dropped."""
        # A build/test command works the machine: it runs holding the build's heavy slot
        # (heavy_slot; a no-op outside a tracked build).
        from . import heavy_slot, start_profile

        with heavy_slot.heavy():
            started = time.monotonic()
            try:
                return self._run(command, timeout=timeout, cwd=cwd, env=env)
            finally:
                start_profile.spent("commands", time.monotonic() - started)

    def _run(self, command: str, *, timeout: Optional[int] = None, cwd: Optional[str] = None,
             env: Optional[dict[str, str]] = None) -> CommandResult:
        extra_env = dict(env or {})
        self._require_provisioned()
        from ..db import assert_not_in_written_tx

        assert_not_in_written_tx("sandbox.run")
        argv = shlex.split(command)
        if not argv:
            raise SandboxError("Empty command.")
        # Check the WHOLE command first. "npm run build && npm test" has a perfectly good
        # argv[0], so an argv[0]-only check passes it and then silently runs just the first
        # half — a verify that reports success having skipped the tests.
        if _looks_like_shell(command):
            raise SandboxError(
                f"{command!r} uses shell syntax, and sandbox commands run WITHOUT a shell. "
                "Operators like && || | ; > $ ( ) are not interpreted — the command would "
                "run only up to the first one. Give one plain command, or put the sequence "
                "in a script the repo already has (e.g. an npm script).")
        self._assert_allowed_executable(argv[0])
        limit = timeout or self.settings.sandbox_validation_timeout_seconds
        started = time.monotonic()
        workdir = cwd or self.path
        restore_note = ""
        try:
            from .official_canary import maybe_restore_for_command

            restore_note = maybe_restore_for_command(workdir, command)
        except Exception as exc:  # noqa: BLE001 — verify must still run
            restore_note = f"[boss] sandbox.restore failed {type(exc).__name__}: {exc}\n"
        env = agent_environment(os.environ, {"CI": "1", **_shared_tool_caches()})
        env.update({k: str(v) for k, v in extra_env.items()
                    if not any(m in k.upper() for m in SECRET_SHAPED)})
        # Image-global `playwright` (browser install CLI) has no `test` command.
        # Prefer the app's node_modules/.bin so @playwright/test / vite win.
        try:
            local_bin = str(Path(workdir) / "node_modules" / ".bin")
        except TypeError:
            local_bin = ""
        try:
            # The sandbox uid made node_modules; BOSS's own uid may not be able to look inside
            # it. A stat refused is "not here", never a dead build (HelpDesk crun_5344bcfa died
            # on PermissionError at this line). The command, run as the sandbox uid, still
            # finds its own .bin through npm.
            has_bin = bool(local_bin) and Path(local_bin).is_dir()
        except OSError:
            has_bin = False
        if has_bin:
            env["PATH"] = local_bin + os.pathsep + env.get("PATH", "")
        try:
            # npm install / build / playwright run in the API's own container; at normal
            # priority they starve it. See services/scheduling.py.
            # NOT subprocess.run. THE TIMEOUT DOES NOT BOUND IT.
            #
            # A build sat silent for eighteen minutes and forty-three seconds on one command:
            #
            #   turn 99  tool_call  Bash  {"command": "rm -rf .e2e-data && npm run verify",
            #                              "timeout": 180000}      23:49:36
            #   (no tool_result, ever)                             cancelled 00:08:19
            #
            # 46 tool calls in that run, 45 results. The three-minute timeout should have ended
            # it at 23:52:36 and did not.
            #
            # `subprocess.run(timeout=...)` kills the DIRECT CHILD and then calls communicate()
            # a second time to reap the pipes — with no timeout on that call. `npm run verify`
            # runs Playwright, Playwright starts the app's webServer, and that grandchild
            # inherits the stdout pipe. Killing npm leaves the server alive holding the write
            # end open, so the pipe never reaches EOF and the second communicate() blocks
            # forever. The stage stops producing turns and nothing anywhere times out.
            #
            # Two changes fix it. `start_new_session` puts the command in its own process
            # group, so the kill reaches the whole tree rather than just the process we
            # spawned; and the post-kill drain is BOUNDED, so even a pipe held open by
            # something we failed to kill costs ten seconds instead of the rest of the run.
            proc = owned_process.popen(  # noqa: S603 — argv is allowlisted above
                low_priority(argv),
                cwd=workdir,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
            # THE COMMAND ENDING ENDS THE READ (owned_process.communicate). A command that
            # left `npm run dev &` behind finished; waiting for EOF on a pipe the dev server
            # holds turned that into a timeout. Its exit now ends the tree, and a timeout kills
            # the tree with a bounded drain.
            try:
                _out, _err = owned_process.communicate(proc, timeout=limit)
            except subprocess.TimeoutExpired as _exc:
                _kill_process_group(proc)
                raise subprocess.TimeoutExpired(argv, limit, output=_exc.output or "",
                                                stderr=_exc.stderr or "")
            completed = subprocess.CompletedProcess(argv, proc.returncode, _out, _err)
            _ms = int((time.monotonic() - started) * 1000)
            # WHICH COMMAND ATE THE FIVE MINUTES.
            #
            # `duration_ms` was returned to the caller and, for everything except the recorded
            # test commands, dropped. So a stage that spent four of its five minutes installing
            # dependencies into a freshly cloned temp dir — which every stage gets, because
            # provision shallow-clones per task and the per-repo cache is a microVM feature
            # that is still stubbed — looked exactly like a stage that spent five minutes
            # running tests. One line per command, so the next slow run says so itself.
            _log.info(
                "sandbox cmd task=%s exit=%s %dms  %s",
                self.task_id, completed.returncode, _ms, command[:160],
            )
            return CommandResult(
                command=command,
                argv=argv,
                exit_code=completed.returncode,
                duration_ms=_ms,
                timed_out=False,
                stdout=restore_note + self._truncate(completed.stdout),
                stderr=self._truncate(completed.stderr),
            )
        except subprocess.TimeoutExpired as error:
            return CommandResult(
                command=command,
                argv=argv,
                exit_code=None,
                duration_ms=int((time.monotonic() - started) * 1000),
                timed_out=True,
                stdout=restore_note + self._truncate(error.stdout or ""),
                stderr=self._truncate(error.stderr or ""),
            )
        except OSError as error:
            return CommandResult(
                command=command,
                argv=argv,
                exit_code=127,
                duration_ms=int((time.monotonic() - started) * 1000),
                timed_out=False,
                stdout="",
                stderr=str(error),
            )

    # -- diff ---------------------------------------------------------------
    def has_changes(self) -> bool:
        self._require_provisioned()
        # staged + unstaged + untracked
        status = self._git(["status", "--porcelain"])
        return bool(status.strip())

    def undo_agent_commits(self) -> bool:
        """Put an agent's own commits back into the index: HEAD returns to the tree this run
        started from, every change stays staged. Every stage after it (the reviewers, the
        security check, the PR) then sees the real diff against HEAD. crun_86902c82's agent
        committed; its reviewer reported "no changes relative to HEAD, nothing to review" on a
        77-file pull request. Never raises."""
        base = getattr(self, "diff_base_sha", None)
        if not base or self.path is None:
            return False
        try:
            head = self._git(["rev-parse", "HEAD"]).strip()
            if head and head != base:
                self._git(["reset", "--soft", base])
                return True
        except Exception:  # noqa: BLE001 — the diff below still measures from the base
            pass
        return False

    def diff_summary(self) -> DiffSummary:
        self._require_provisioned()
        self.undo_agent_commits()
        self._stage_all()
        base = getattr(self, "diff_base_sha", None)
        numstat = self._git(["diff", "--cached", "--numstat", *([base] if base else [])]).strip()
        additions = deletions = 0
        paths: list[str] = []
        for line in numstat.splitlines():
            parts = line.split("\t")
            if len(parts) != 3:
                continue
            add, dele, path = parts
            additions += 0 if add == "-" else int(add)
            deletions += 0 if dele == "-" else int(dele)
            paths.append(path)
        return DiffSummary(
            files_changed=len(paths),
            additions=additions,
            deletions=deletions,
            paths=paths,
        )

    def unified_diff(self) -> str:
        """The raw patch — stays in the customer boundary; BOSS keeps only the
        summary unless the customer opts in (see architecture §5.1)."""
        self._require_provisioned()
        self._stage_all()
        base = getattr(self, "diff_base_sha", None)
        return self._git(["diff", "--cached", *([base] if base else [])], raw=True)

    def diff(self) -> list[FileChange]:
        """The changed tree as BOSS ``FileChange`` objects, ready to feed the
        existing ``propose_pull_request`` path. Binary files are skipped (the contents API
        path handles text upserts); a DELETED file is not a FileChange — `deleted_paths()`
        lists those, and every commit path writes them as deletions.

        BUILD OUTPUT NEVER FAILS A BUILD (crun_332011ee, 2026-11-18: `go build` left a 9 MB
        `fixtureclock` binary in the repository root and the build failed reading it). A
        compiled program the run added is left out, said in `left_out`, and kept out of git
        until the next diff; every diff re-checks and re-notes it. Anything else over the read
        cap (a text file, new or tracked) refuses in words."""
        self._require_provisioned()
        from ..db import assert_not_in_written_tx

        assert_not_in_written_tx("sandbox.diff")
        # Last round's left-out block is cleared FIRST, so this round stages and checks those
        # files again: one is noted again while it is still there, and a file the run removed or
        # ignored itself leaves no stale entry behind.
        self._write_left_out_block([])
        summary = self.diff_summary()
        from .governed_code_task_service import workspace_keepable
        from .repo_files import RepoFileRefused
        from . import workspace_perms

        # A test run (not only an agent turn) leaves files only the sandbox uid can read;
        # tidy the tree before BOSS reads it, as every agent turn already does.
        workspace_perms.normalize(self.path)

        changes: list[FileChange] = []
        self.unreadable_paths: list[str] = []
        #: Files this round left out of the work, each {path, bytes, words}.
        self.left_out: list[dict] = []
        # Files NEW in this run (untracked at its base): only these may be left out. A file git
        # already tracks is the project's own and is never silently dropped.
        new_files = self._added_paths()
        dropped: list[str] = []
        reader = self._repo_files or RepoFiles(self.path)
        try:
            for path in summary.paths:
                # Dependencies and build/test OUTPUT are not the work: a test run's
                # test-results/.last-run.json (made by the sandbox uid, unreadable to BOSS's)
                # killed the HelpDesk repair crun_bcbec2f6 here. They never belong in a PR.
                if not workspace_keepable(path):
                    continue
                if path in new_files and self._is_compiled_program(path):
                    dropped.append(path)        # a compiled program: never the work
                    self._leave_out(path, "compiled binary")
                    continue
                try:
                    content = reader.read_text(path, errors="strict")
                    if "\x00" in content:
                        # Valid UTF-8 with a NUL is still binary (git's own test): a binary that
                        # a lossy round-trip turned into UTF-8 must never ship as text.
                        raise UnicodeDecodeError("utf-8", b"", 0, 1, "NUL byte: binary file")
                except FileNotFoundError:
                    continue  # absent/deleted
                except UnicodeDecodeError:
                    if path in new_files:
                        self._leave_out(path, "binary file", advice="BOSS carries text files "
                                        "in a pull request only")
                    continue  # binary: the contents path carries text only
                except RepoFileRefused as exc:
                    # A file BOSS's uid may not read is reported and left out; a symlink or a
                    # path outside the repository (no PermissionError behind it) still fails.
                    if isinstance(exc.__cause__, PermissionError):
                        self.unreadable_paths.append(path)
                        continue
                    size = self._size_of(path)
                    if size is None or size <= MAX_FILE_BYTES:
                        raise
                    if path in new_files and self._ignored(path):
                        # .gitignore names it (staged before the rule was added): not the work.
                        self._unstage([path])
                        continue
                    tracked = "Git already tracks it" if path not in new_files else \
                        "It is not a compiled program"
                    raise RepoFileRefused(
                        f"{path} is {_mb(size)}, over the {_mb(MAX_FILE_BYTES)} BOSS reads a "
                        f"repository file up to. {tracked}, so BOSS will not leave it out: make "
                        "it smaller, split it, or add it to .gitignore.") from exc
                changes.append(FileChange(path=path, content=content))
        finally:
            if reader is not self._repo_files:
                reader.close()
        if dropped:
            self._unstage(dropped)
            self._write_left_out_block(dropped)
        return changes

    def deleted_paths(self) -> list[str]:
        """THE FILES THIS RUN DELETED (tracked at its base, gone from the tree), so a deletion
        reaches the change branch like any other change. `diff()` carries text files only: a
        removed path raised FileNotFoundError there and was skipped, so a build told to delete
        a file reported it done while the branch still had it (dry run 2, gap 1). Dependencies
        and build output are never the work, deleted or not."""
        self._require_provisioned()
        self._stage_all()
        base = getattr(self, "diff_base_sha", None)
        out = self._git(["diff", "--cached", "--name-only", "--diff-filter=D", "-z",
                         *([base] if base else [])], raw=True)
        from .governed_code_task_service import workspace_keepable

        return sorted(p for p in out.split("\0") if p and workspace_keepable(p))

    # -- build output ---------------------------------------------------------
    #: Executable headers: ELF and Mach-O (both byte orders, 32/64, fat). PE is checked apart.
    _EXECUTABLE_MAGIC = (b"\x7fELF", b"\xfe\xed\xfa\xce", b"\xfe\xed\xfa\xcf",
                         b"\xce\xfa\xed\xfe", b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe")
    #: The comment lines around the block of .git/info/exclude this sandbox owns.
    _LEFT_OUT_BEGIN = "# BOSS: build output left out (rewritten by every diff) — begin"
    _LEFT_OUT_END = "# BOSS: build output left out — end"

    def _added_paths(self) -> set[str]:
        """Paths this run ADDS (untracked at its base; .gitignore already applied by `add -A`)."""
        base = getattr(self, "diff_base_sha", None)
        try:
            out = self._git(["diff", "--cached", "--name-only", "--diff-filter=A", "-z",
                             *([base] if base else [])], raw=True)
        except Exception:  # noqa: BLE001 — unknown: nothing is treated as droppable
            return set()
        return {p for p in out.split("\0") if p}

    def _size_of(self, path: str) -> Optional[int]:
        try:
            return (self.path / path).lstat().st_size  # type: ignore[operator]
        except OSError:
            return None

    def _is_compiled_program(self, path: str) -> bool:
        """An executable by its header: ELF, Mach-O, or PE (`MZ` whose e_lfanew at 0x3C points
        at the "PE" signature followed by two NUL bytes). A text file that merely starts with
        "MZ" is not one."""
        try:
            with open(self.path / path, "rb") as handle:  # type: ignore[operator]
                head = handle.read(64)
                if head.startswith(self._EXECUTABLE_MAGIC):
                    return True
                if not head.startswith(b"MZ") or len(head) < 64:
                    return False
                offset = int.from_bytes(head[0x3C:0x40], "little")
                if offset < 64 or offset > 16 * 1024 * 1024:
                    return False
                handle.seek(offset)
                return handle.read(4) == b"PE\0\0"
        except OSError:
            return False

    def _ignored(self, path: str) -> bool:
        try:
            self._git(["check-ignore", "-q", "--no-index", "--", path])
            return True
        except Exception:  # noqa: BLE001 — exit 1 (not ignored) or no git: not ignored
            return False

    def _leave_out(self, path: str, what: str, *, advice: str = "add it to .gitignore") -> None:
        """Record a file this round left out of its pull request, in words."""
        if any(item["path"] == path for item in self.left_out):
            return
        size = self._size_of(path)
        sized = f"a {_mb(size)} {what}" if size else f"a {what}"
        self.left_out.append({"path": path, "bytes": size,
                              "words": f"left out: {path}, {sized} — {advice}"})

    def _unstage(self, paths: list[str]) -> None:
        try:
            self._git(["reset", "-q", "--", *paths])
        except Exception:  # noqa: BLE001 — still left out of the files; the note stands
            pass

    def _write_left_out_block(self, paths: list[str]) -> None:
        """Rewrite ONLY this sandbox's block of .git/info/exclude: exactly `paths` (anchored at the
        repository root), or no block at all. Every other line is kept as it is."""
        if self.path is None:
            return
        existing = self._read_exclude()
        if existing is None:
            return
        kept: list[str] = []
        inside = False
        for line in existing.splitlines():
            if line == self._LEFT_OUT_BEGIN:
                inside = True
                continue
            if line == self._LEFT_OUT_END:
                inside = False
                continue
            if not inside:
                kept.append(line)
        if paths:
            kept += [self._LEFT_OUT_BEGIN,
                     *("/" + p.replace("\\", "/") for p in sorted(set(paths))),
                     self._LEFT_OUT_END]
        text = "\n".join(kept) + ("\n" if kept else "")
        if text == existing:
            return
        try:
            self._write_exclude(text)
        except OSError:
            pass

    # -- internals ----------------------------------------------------------
    def _require_provisioned(self) -> None:
        if self.path is None:
            raise SandboxError("Sandbox is not provisioned.")

    #: Git subcommands that talk to the remote: the ones a network blip can fail.
    _NETWORK_GIT = frozenset({"clone", "fetch", "ls-remote", "push", "pull"})

    @staticmethod
    def _git_subcommand(args: list[str]) -> str:
        """`clone` from `-c k=v -c k=v clone ...`: the first word that is not an option."""
        skip = False
        for arg in args:
            if skip:
                skip = False
                continue
            if arg == "-c":
                skip = True
                continue
            if not arg.startswith("-"):
                return arg
        return args[0] if args else ""

    def _git(
        self, args: list[str], *, raw: bool = False, redact: Optional[str] = None
    ) -> str:
        """Run one git command in this checkout. A command that talks to the remote is retried
        when it fails on a TRANSIENT network error (transient_retry: HTTP 5xx, RPC failed, early
        EOF, "expected 'packfile'", reset, timeout), never on an auth answer — crun_2f76585e
        failed a whole build on one GitHub 502 during the clone."""
        sub = self._git_subcommand(args)
        if sub not in self._NETWORK_GIT:
            try:
                return self._git_once(args, raw=raw, redact=redact)
            except SandboxError as exc:
                # A .git another uid wrote last (git_dir_repair below): opened to the run's uid
                # again, then the same command once more. Anything else raises as it was.
                if not self._repair_git_dir(exc):
                    raise
                return self._git_once(args, raw=raw, redact=redact)
        from . import transient_retry

        def attempt() -> str:
            if sub == "clone" and self.path is not None and any(self.path.iterdir()):
                # A clone cut off mid-transfer leaves a partial tree; git refuses a non-empty
                # destination, so the next attempt starts from the empty checkout again.
                for child in self.path.iterdir():
                    if child.is_dir() and not child.is_symlink():
                        shutil.rmtree(child, ignore_errors=True)
                    else:
                        with contextlib.suppress(OSError):
                            child.unlink()
            return self._git_once(args, raw=raw, redact=redact)

        return transient_retry.call(
            attempt, operation=f"git {sub}", redact=redact,
            transient=lambda e: isinstance(e, SandboxError) and transient_retry.is_transient_git_error(e))

    #: How a refused open of the index reads in git's own words.
    _GIT_PERMISSION_WORDS = ("Permission denied", "insufficient permission", "Operation not permitted")

    #: What git says when a file or directory under .git refuses the run's uid.
    _GIT_STORE_WORDS = (".git/index", "index file open failed", "repository database", ".git/objects")

    @classmethod
    def _store_refused(cls, exc: BaseException) -> bool:
        """git could not open this checkout's index or add to its object store, for permissions.
        (Its words for an object store refusal end "unable to index file 'X'": both are one
        class here, and both are repaired.)"""
        text = str(exc)
        return any(w in text for w in cls._GIT_STORE_WORDS) and \
            any(w in text for w in cls._GIT_PERMISSION_WORDS)

    def _repair_git_dir(self, exc: BaseException) -> bool:
        """BOSS'S GIT WORKS WHOEVER WROTE .git LAST. True when `exc` is git refused this checkout's
        index or object store and the repair changed something worth one more try.

        BOSS's own git here runs AS the run's uid. A process of BOSS's uid that writes inside .git
        under a narrow umask leaves entries the run's uid may not use:
          * crun_6883ec7c: a reviewer's read-only guard's `git status` rewrote .git/index boss
            0600 (`.git/index: index file open failed: Permission denied`);
          * crun_47c3aea2: BOSS's tree snapshot's `git add -A` created .git/objects fan-out
            directories boss 0755 ("insufficient permission for adding an object to repository
            database .git/objects").
        workspace_perms.repair_git_index / repair_git_objects open exactly those, never following
        a link; any other refusal raises as it was."""
        if self.path is None or self._provisioning or not self._store_refused(exc):
            return False
        isolated = getattr(self, "_sandbox", None)
        run_uid = getattr(isolated, "uid", None)
        from . import workspace_perms

        # The walk starts at BOSS's own sandbox root (the run directory's parent, BOSS-owned).
        trusted = isolated.run_dir.parent if isolated is not None else None
        changed = (workspace_perms.repair_git_index(self.path, run_uid=run_uid,
                                                    trusted_root=trusted)
                   + workspace_perms.repair_git_objects(self.path, run_uid=run_uid,
                                                        trusted_root=trusted))
        if changed:
            self.git_dir_repaired = sorted(set(getattr(self, "git_dir_repaired", []) + changed))
        return bool(changed)

    def _stage_all(self) -> None:
        """`git add -A`, which works whoever last wrote .git (one repair-and-retry, `_git`).
        A refusal after that says what failed, in words."""
        try:
            self._git(["add", "-A"])
        except SandboxError as exc:
            if not self._store_refused(exc):
                raise
            what = ("object store (.git/objects)" if "repository database" in str(exc)
                    or ".git/objects" in str(exc) else "index (.git/index)")
            raise SandboxError(
                f"BOSS could not collect this build's changes: git refused this checkout's {what} "
                f"even after BOSS repaired its permissions ({exc}). The files the agents wrote "
                "are still in the workspace; Retry continues from the saved work.") from exc

    def _git_once(
        self, args: list[str], *, raw: bool = False, redact: Optional[str] = None
    ) -> str:
        assert self.path is not None
        try:
            isolated = getattr(self, "_sandbox", None)
            provisioning = self._provisioning
            own_config: list[str] = []
            if provisioning:
                for key, value in getattr(self, "_git_own_config", ()):
                    own_config += ["-c", f"{key}={value}"]
            # Never inherit ambient Git config, loader hooks, model credentials or BOSS
            # environment. Only the explicit provisioning credential enters private Git.
            env = {"PATH": os.defpath, "HOME": str(self.path), "LANG": "C.UTF-8",
                   "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1",
                   "GIT_CONFIG_GLOBAL": os.devnull, "GIT_ATTR_NOSYSTEM": "1"}
            # NO HOOK OR FSMONITOR FROM THE TREE RUNS WITH BOSS'S AUTHORITY (BOSSAPP-1325): a
            # run's uid can write the workspace's .git (and, before, a reviewer's copy linked to
            # it). Git that runs as BOSS — provisioning with its credential, or a workspace with
            # no sandbox uid — never executes what the tree configured; git that runs AS the
            # workload's uid may (it has nothing the workload has not).
            as_boss = provisioning or isolated is None
            from .git_safety import NO_TREE_CODE

            no_tree_code = list(NO_TREE_CODE) if as_boss else []
            argv = ["git", "-C", str(self.path), *no_tree_code, *own_config, *args]
            cwd = str(self.path)
            if provisioning:
                env.update(getattr(self, "_git_env", {}) or {})
            elif isolated is not None:
                from .sandbox_identity import for_owner

                if for_owner(getattr(self, "_git_owner", None)) is not isolated:
                    raise SandboxError("sandbox Git identity is no longer active")
            completed = owned_process.run(
                argv, capture_output=True, text=True,
                timeout=max(self.settings.sandbox_validation_timeout_seconds, 120),
                check=False, sandboxed=not provisioning and isolated is not None,
                cwd=cwd, env=env,
                **({"owner": self._git_owner} if not provisioning and isolated is not None else {}),
                **({"umask": 0} if provisioning and isolated is not None else {}),
            )
        except subprocess.TimeoutExpired as error:
            raise SandboxError(f"git {args[0]} timed out") from error
        if completed.returncode != 0:
            message = (completed.stderr or completed.stdout or "").strip()
            if redact:
                message = message.replace(redact, "***")
            raise SandboxError(f"git {args[0]} failed: {message}")
        return completed.stdout if raw else completed.stdout

    def _assert_allowed_executable(self, executable: str) -> None:
        assert_allowed_executable(executable, self.settings)

    def _truncate(self, output: str | bytes) -> str:
        if isinstance(output, bytes):
            output = output.decode("utf-8", errors="replace")
        # A run's own build-service password never leaves in its output (build_services).
        from .build_services import scrub

        output = scrub(output)
        limit = self.settings.sandbox_validation_output_limit_chars
        if len(output) <= limit:
            return output
        # Keep the TAIL as well as the head: a failing command prints its error last, and a
        # head-only cut kept npm's progress lines and dropped the reason (verification_target
        # .verify_log keeps the tail of what survives here).
        head = limit // 4
        return (output[:head] + f"\n…[truncated {len(output) - limit} chars]…\n"
                + output[-(limit - head):])
