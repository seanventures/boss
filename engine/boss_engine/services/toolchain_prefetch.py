"""A PROJECT'S CHECKERS NEED THEIR DEPENDENCIES BEFORE THE SANDBOX RUNS THEM (laptop chain,
2026-12-01).

The repository's declared validator is `go run ./cmd/gwlint validate {file} --json`. `go run`
needs gopkg.in/yaml.v3; the build sandbox could not reach the module proxy (`proxyconnect tcp:
dial tcp: lookup egress on 127.0.0.11:53: … operation not permitted`), so every check, the
mechanical fixer and `go vet`/`go test` failed on a download, and a correct file was rejected.

So BOSS fetches what the project's checkers need BEFORE the sandbox's commands run, as BOSS's
own user, with network, into the cache the sandbox's commands read:

* GO: `go mod download` in the clone, into the sandbox's GOMODCACHE. It RUNS NO REPO CODE:
  `go mod download` reads go.mod/go.sum, fetches module zips from the module proxy and checks
  them against go.sum and the checksum database — it compiles nothing, runs no generator, no cgo,
  no test, no tool. What could make Go run something else is closed off here:
    - GOENV=off: the repo (or anyone) cannot feed `go env -w` settings in;
    - GOFLAGS=-mod=readonly and nothing else: never -toolexec, -overlay, -modfile, -exec from
      the environment; go.mod and go.sum are never rewritten;
    - GOTOOLCHAIN=local: a go.mod `toolchain` line never downloads and runs another Go;
    - GOWORK=off: a go.work cannot pull in other directories' modules;
    - GOPROXY / GOSUMDB are BOSS's (the operator's mirror or the public ones), never the repo's;
      GONOSUMDB, GONOSUMCHECK, GOPRIVATE, GONOPROXY, GOINSECURE are empty, so nothing skips the
      checksum database or fetches over plain HTTP;
    - GOVCS=*:off: no version-control program is started for a direct fetch;
    - CGO_ENABLED=0, a fresh HOME/GOPATH/GOCACHE of its own, the credential-free environment.
* NODE: the existing registry-only path (acceptance.session.prepare_dependencies: only a fully
  vetted lockfile of registry tarballs, scripts off, no repo rc file).

A failure is SAID (the notes), never raised: the checks then read "couldn't validate here"
(validators.could_not_run), never a rejection of the file.
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Optional

log = logging.getLogger(__name__)

GO_DOWNLOAD = ["go", "mod", "download"]
GO_TIMEOUT = 300
#: Every Go variable that could make the download skip the checksum database, fetch over plain
#: HTTP, read settings from a file, or run a program: set by BOSS, whatever the caller's env.
_GO_CLEARED = ("GONOSUMDB", "GONOSUMCHECK", "GOPRIVATE", "GONOPROXY", "GOINSECURE")
_PROXY_VARS = ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "NO_PROXY", "no_proxy",
               "ALL_PROXY", "all_proxy")


def go_download_env(work: Path, gomodcache: Path,
                    source: Optional[dict[str, str]] = None) -> dict[str, str]:
    """The hardened environment of BOSS's `go mod download` (see the module note)."""
    from . import toolchains
    from .enterprise_network import go_environment
    from .local_fenced import skill_environment

    source = dict(os.environ if source is None else source)
    env = skill_environment(source)
    for name in _PROXY_VARS:
        if source.get(name):
            env[name] = source[name]
    # The egress CONNECT proxy, the governed way out a sandbox uses for the module proxy.
    egress = (source.get("BOSS_EGRESS_CONNECT_PROXY") or "").strip()
    if egress and not env.get("HTTPS_PROXY"):
        for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
            env[name] = egress
    home = work / "home"
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        boss_go = go_environment(source, default_proxy=toolchains.GOPROXY,
                                 default_sumdb=toolchains.GOSUMDB)
    except Exception:  # noqa: BLE001 — a bad operator setting: the public defaults
        boss_go = {"GOPROXY": toolchains.GOPROXY, "GOSUMDB": toolchains.GOSUMDB}
    env.update({
        "HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config"),
        "GOENV": "off", "GOFLAGS": "-mod=readonly", "GOTOOLCHAIN": "local", "GOWORK": "off",
        "GOVCS": "*:off", "CGO_ENABLED": "0",
        "GOPATH": str(work / "gopath"), "GOCACHE": str(work / "gocache"),
        "GOMODCACHE": str(gomodcache),
        "GOPROXY": boss_go.get("GOPROXY") or toolchains.GOPROXY,
        "GOSUMDB": boss_go.get("GOSUMDB") or toolchains.GOSUMDB,
        **{name: "" for name in _GO_CLEARED},
        "GIT_TERMINAL_PROMPT": "0",
    })
    return env


def _open_modes(path: Path) -> None:
    """The prefetched modules readable (and their directories writable, as restore_cache leaves a
    project's cache) to the run's uid, which is not BOSS."""
    from . import workspace_perms

    for dirpath, dirnames, filenames in os.walk(path, followlinks=False):
        try:
            os.chmod(dirpath, 0o2777)
        except OSError:
            pass
        for name in filenames:
            full = Path(dirpath) / name
            try:
                if full.is_symlink():
                    continue
                own = 0o700 if full.stat().st_mode & 0o111 else 0o600
                os.chmod(full, workspace_perms.usable_mode(own, is_dir=False))
            except OSError:
                continue


def prefetch_go(root: Path, gomodcache: Optional[Path], *,
                runner: Optional[Callable[..., Any]] = None,
                open_to_run: bool = True) -> list[str]:
    """`go mod download` for the Go module at `root` into `gomodcache` (hardened; see the module
    note). Returns plain notes. Never raises."""
    root = Path(root)
    if not (root / "go.mod").is_file():
        return []
    if gomodcache is None:
        return ["go modules were not prefetched: no module cache to fill"]
    run = runner or subprocess.run
    if runner is None and not shutil.which("go"):
        return ["go is not installed here; its modules were not prefetched"]
    work = Path(tempfile.mkdtemp(prefix="boss-goprefetch-"))
    try:
        gomodcache = Path(gomodcache)
        gomodcache.mkdir(parents=True, exist_ok=True)
        env = go_download_env(work, gomodcache)
        began = time.monotonic()
        try:
            got = run(list(GO_DOWNLOAD), cwd=str(root), capture_output=True, text=True,
                      timeout=GO_TIMEOUT, env=env, stdin=subprocess.DEVNULL)
        except Exception as exc:  # noqa: BLE001 — said, never raised
            return [f"go mod download could not run ({type(exc).__name__}); the project's Go "
                    "checks may not run here"]
        if getattr(got, "returncode", 1) != 0:
            tail = (str(getattr(got, "stderr", "") or "") or str(getattr(got, "stdout", "") or ""))
            tail = " ".join(tail.split())[-200:]
            return [f"go mod download failed (exit {got.returncode}): {tail}"]
        if open_to_run:
            _open_modes(gomodcache)
        return [f"go modules prefetched ({int(time.monotonic() - began)} s)"]
    finally:
        shutil.rmtree(work, ignore_errors=True)


VALIDATORS_FILE = ".boss/validators.yaml"


def wanted(root: Path, remediation: Any = None) -> bool:
    """A build whose checks the PROJECT declares (`.boss/validators.yaml`) or a remediation held
    to a validator: its checkers must find their dependencies before they run."""
    root = Path(root)
    return bool(remediation) or (root / VALIDATORS_FILE).is_file()


def needs_prefetch(root: Path) -> bool:
    """A tree whose checks need dependencies fetched first: a Go module, or a Node lockfile."""
    root = Path(root)
    return any((root / n).is_file() for n in ("go.mod", "package-lock.json",
                                              "npm-shrinkwrap.json", "pnpm-lock.yaml",
                                              "yarn.lock"))


def prefetch(root: Path, *, gomodcache: Optional[Path], settings: Any = None,
             runner: Optional[Callable[..., Any]] = None) -> list[str]:
    """Everything the project's checkers need, fetched before they run: Go modules, then the
    Node dependencies (the registry-only path). Notes; never raises."""
    notes: list[str] = []
    try:
        notes += prefetch_go(Path(root), gomodcache, runner=runner)
    except Exception as exc:  # noqa: BLE001
        log.info("toolchain_prefetch: go failed", exc_info=True)
        notes.append(f"go modules were not prefetched ({type(exc).__name__})")
    try:
        from .acceptance.session import prepare_dependencies

        notes += prepare_dependencies(Path(root), settings, runner=runner)
    except Exception as exc:  # noqa: BLE001
        log.info("toolchain_prefetch: node failed", exc_info=True)
        notes.append(f"node dependencies were not prefetched ({type(exc).__name__})")
    return notes


def sandbox_gomodcache(sandbox: Any) -> Optional[Path]:
    """The GOMODCACHE a build sandbox's commands read: its run identity's HOME (toolchains.
    sandbox_env), else BOSS's own (an unisolated sandbox runs as BOSS)."""
    ident = getattr(sandbox, "_sandbox", None)
    home = getattr(ident, "home", None)
    if home is not None:
        try:
            from . import toolchains

            value = toolchains.sandbox_env(home).get("GOMODCACHE")
        except Exception:  # noqa: BLE001
            value = None
        return Path(value or Path(home) / "go" / "pkg" / "mod")
    value = os.environ.get("GOMODCACHE")
    if value:
        return Path(value)
    gopath = (os.environ.get("GOPATH") or "").split(os.pathsep)[0]
    return Path(gopath or Path.home() / "go") / "pkg" / "mod"


def for_build(sandbox: Any, root: Path, settings: Any = None) -> list[str]:
    """The build's prefetch: into the sandbox's own module cache, before any check or agent
    command runs in it. Off with settings.build_prefetch_dependencies = False. Never raises."""
    if settings is not None and getattr(settings, "build_prefetch_dependencies", True) is False:
        return []
    try:
        root = Path(root)
        if not needs_prefetch(root):
            return []
        had_node_modules = (root / "node_modules").exists()
        notes = prefetch(root, gomodcache=sandbox_gomodcache(sandbox), settings=settings)
        if not had_node_modules and (root / "node_modules").is_dir():
            # BOSS installed them; the run's uid builds on them (and may reinstall).
            _open_modes(root / "node_modules")
        return notes
    except Exception as exc:  # noqa: BLE001
        log.info("toolchain_prefetch: build prefetch failed", exc_info=True)
        return [f"dependencies were not prefetched ({type(exc).__name__})"]
