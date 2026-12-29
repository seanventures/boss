"""THE LEFTOVER CLEANER: what runs, previews and reviews leave behind on a small host, found and
removed on a schedule, with a dry run and metrics (Phase 0b-B; WS1 memory, 2026-12-28).

The resource reaper (resource_reaper.tick) already ends what the ownership ledger names. Read on
the laptop install the same day, these were left over and nothing removed them:

* temp trees BOSS makes under prefixes the reaper did not know: reviewers' copies
  (`boss-review-copy-*`, engine_contract), e-mail reviews (`boss-email-review.*`), base-commit
  worktrees (`boss-baseline-*`);
* preview logs (`<preview root>/<preview id>.log` and `_logs/<id>.log`) of previews long ended:
  the workdir sweep keeps `_logs` by design and never looked at the root's own log files;
* dangling Docker volumes labelled by this install (a preview or sandbox container removed
  without its anonymous volume);
* worktree records in BOSS's repository cache whose directory is gone (`git worktree prune`);
* Docker's build cache, which only shrank past 75% disk on a host BOSS owns.

Stale build-database ledger rows are build_services' own reconciler (reap), fixed beside this.

THE RULES. Nothing that belongs to a live run or preview is touched: a temp tree claimed in the
ownership ledger, written to within MIN_AGE_SECONDS, or that is the working directory of a live
process stays; a preview log stays while its preview starts or runs, and for LOG_KEEP_SECONDS
after; volumes only when Docker calls them dangling (no container, running or stopped, uses
them) and they carry this install's label; `git worktree prune` only forgets worktrees whose
directory is already gone and never a locked one; the build cache is pruned only above its cap,
only of entries older than 72 h, and only on a host BOSS owns unless BOSS_BUILD_CACHE_PRUNE=1.

`run(engine, dry_run=True)` lists exactly what a real pass would remove and the bytes; the real
pass removes it. BOSS_CLEANER_DRY_RUN=1 makes the scheduled pass a dry run. Each pass counts
items and bytes per category into BOSS's own metrics (boss_cleanup_items_total,
boss_cleanup_bytes_total) and keeps its last report for GET /v1/system/resources.
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

_log = logging.getLogger("boss.leftover_cleaner")

#: Temp trees BOSS makes that the reaper's DIR_PREFIXES did not cover.
TEMP_PREFIXES = ("boss-review-copy-", "boss-email-review.", "boss-baseline-")
#: Nothing written under a tree for this long, and nothing claims it: a leftover.
MIN_AGE_SECONDS = 6 * 3600
#: A preview log is kept this long after its preview ended (for reading what went wrong).
LOG_KEEP_SECONDS = 24 * 3600
#: Worktree records are forgotten only when their directory has been gone this long.
WORKTREE_EXPIRE = "24.hours.ago"
#: Docker's build cache cap (GB) above which entries older than 72 h are pruned: the same knob
#: and default as prune.sh's (`0`: no cap, nothing pruned here).
BUILD_CACHE_CAP_GB_ENV = "BOSS_BUILD_CACHE_CAP_GB"
BUILD_CACHE_CAP_GB = 10.0
DRY_RUN_ENV = "BOSS_CLEANER_DRY_RUN"
#: How often the reaper runs a pass (it runs every minute; this is hourly).
EVERY_SECONDS = 3600.0

CATEGORIES = ("temp_dirs", "preview_logs", "volumes", "worktrees", "build_cache")
_PREVIEW_ID = re.compile(r"^(prev_[0-9a-zA-Z]+)")
_LAST: dict[str, Any] = {}


def _du(path: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(path, onerror=lambda _e: None):
        for name in files:
            try:
                total += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                continue
    return total


def _env_true(name: str) -> bool:
    return (os.environ.get(name) or "").strip().lower() in ("1", "true", "yes", "on")


def live_cwds(proc: Path = Path("/proc")) -> set[str]:
    """Working directories of the processes this one can see: a tree a live process works in is
    never a leftover, whatever its mtime says."""
    out: set[str] = set()
    try:
        names = [n for n in os.listdir(proc) if n.isdigit()]
    except OSError:
        return out
    for name in names:
        try:
            out.add(os.readlink(proc / name / "cwd"))
        except OSError:
            continue
    return out


def _in_use(path: Path, claimed: set[str], cwds: set[str]) -> bool:
    key = str(path)
    inside = key + os.sep
    return (key in claimed or any(c.startswith(inside) for c in claimed)
            or any(c == key or c.startswith(inside) for c in cwds))


# ------------------------------------------------------------------------------------------ #
# the categories: each returns (items, bytes, removed paths or names)
# ------------------------------------------------------------------------------------------ #

def temp_dirs(*, dry_run: bool, tmp: Optional[Path] = None, now: Optional[float] = None,
              claimed: Optional[set[str]] = None, cwds: Optional[set[str]] = None,
              min_age: float = MIN_AGE_SECONDS) -> dict[str, Any]:
    from .resource_reaper import _newest_mtime

    tmp = tmp or Path(tempfile.gettempdir())
    now = time.time() if now is None else now
    claimed = claimed or set()
    cwds = live_cwds() if cwds is None else cwds
    found, kept, freed = [], 0, 0
    try:
        entries = [e for e in tmp.iterdir() if e.name.startswith(TEMP_PREFIXES)]
    except OSError:
        entries = []
    for entry in sorted(entries):
        if entry.is_symlink() or not entry.is_dir():
            continue
        if _in_use(entry, claimed, cwds) or now - _newest_mtime(entry) < min_age:
            kept += 1
            continue
        size = _du(entry)
        if not dry_run:
            shutil.rmtree(entry, ignore_errors=True)
            if entry.exists():
                kept += 1            # another uid's files: the sandbox sweep's to remove
                continue
        found.append(str(entry))
        freed += size
    return {"items": len(found), "bytes": freed, "kept": kept, "paths": found[:20]}


def preview_logs(*, dry_run: bool, live_ids: set[str], root: Optional[Path] = None,
                 now: Optional[float] = None, keep: float = LOG_KEEP_SECONDS) -> dict[str, Any]:
    """Log files of previews that are not starting or running, older than `keep`."""
    if root is None:
        from .preview_service import PREVIEW_ROOT as root
    now = time.time() if now is None else now
    found, kept, freed = [], 0, 0
    files: list[Path] = []
    for folder in (root, root / "_logs"):
        try:
            files += [f for f in folder.iterdir() if f.suffix == ".log" and f.is_file()
                      and not f.is_symlink()]
        except OSError:
            continue
    for f in sorted(files):
        m = _PREVIEW_ID.match(f.name)
        try:
            st = f.stat()
        except OSError:
            continue
        if m is None or m.group(1) in live_ids or "*" in live_ids or now - st.st_mtime < keep:
            kept += 1
            continue
        if not dry_run:
            try:
                f.unlink()
            except OSError:
                kept += 1
                continue
        found.append(str(f))
        freed += st.st_size
    return {"items": len(found), "bytes": freed, "kept": kept, "paths": found[:20]}


def volumes(*, dry_run: bool, install_id: Optional[str],
            docker: Callable[[list[str]], str]) -> dict[str, Any]:
    """Dangling volumes carrying this install's label: no container, running or stopped, uses
    them. Never a volume without the label (compose's named volumes have none of BOSS's)."""
    if not install_id:
        return {"items": 0, "bytes": 0, "skipped": "no install id"}
    names = [n for n in docker(["volume", "ls", "-q", "--filter", "dangling=true", "--filter",
                                f"label=boss.install_id={install_id}"]).split() if n]
    removed = []
    for name in names:
        if not dry_run:
            docker(["volume", "rm", name])
        removed.append(name)
    return {"items": len(removed), "bytes": 0, "names": removed[:20]}


def repo_roots(base: Optional[Path] = None) -> list[Path]:
    """The clones in BOSS's repository cache (BOSS_REPO_CACHE / the repos volume)."""
    roots = [base] if base else [Path(p) for p in (os.environ.get("BOSS_REPO_CACHE") or "",
                                                     "/var/lib/boss/repos") if p]
    out: list[Path] = []
    for root in roots:
        try:
            children = sorted(root.iterdir())
        except OSError:
            continue
        for child in [root, *children]:
            if (child / ".git").exists() or (child / "worktrees").is_dir():
                out.append(child)
    return out


def worktrees(*, dry_run: bool, roots: Iterable[Path],
              git: Callable[[list[str]], str]) -> dict[str, Any]:
    """`git worktree prune` in each cached clone: only records whose directory is gone (and
    none that is locked) are forgotten; no checked-out tree is ever removed by it."""
    pruned: list[str] = []
    for root in roots:
        out = git(["-C", str(root), "worktree", "prune", "--verbose", "--expire", WORKTREE_EXPIRE,
                   *(["--dry-run"] if dry_run else [])])
        pruned += [f"{root.name}: {line.strip()}" for line in out.splitlines() if line.strip()]
    return {"items": len(pruned), "bytes": 0, "records": pruned[:20]}


_SIZE = re.compile(r"^\s*([0-9.]+)\s*([kKmMgGtT]?)B\s*$")


def _bytes(text: str) -> int:
    m = _SIZE.match(text or "")
    if not m:
        return 0
    return int(float(m.group(1)) * {"": 1, "k": 1e3, "m": 1e6, "g": 1e9, "t": 1e12}[
        m.group(2).lower()])


def build_cache(*, dry_run: bool, docker: Callable[[list[str]], str],
                cap_gb: Optional[float] = None, dedicated: Optional[bool] = None,
                cap_flag: Optional[str] = None) -> dict[str, Any]:
    """Docker's build cache above its cap: entries older than 72 h pruned down to the cap. On a
    shared machine (not BOSS_DEDICATED_HOST) the cache is other projects' too, so it is only
    reported unless BOSS_BUILD_CACHE_PRUNE=1."""
    if cap_gb is None:
        try:
            cap_gb = float(os.environ.get(BUILD_CACHE_CAP_GB_ENV) or BUILD_CACHE_CAP_GB)
        except ValueError:
            cap_gb = BUILD_CACHE_CAP_GB
    size = 0
    for line in docker(["system", "df", "--format", "{{.Type}}\t{{.Size}}"]).splitlines():
        kind, _, value = line.partition("\t")
        if kind.strip().lower() == "build cache":
            size = _bytes(value)
    cap = int(cap_gb * 1e9)
    report: dict[str, Any] = {"size_bytes": size, "cap_bytes": cap, "items": 0, "bytes": 0}
    if cap <= 0 or size <= cap:
        return report
    if dedicated is None:
        dedicated = _env_true("BOSS_DEDICATED_HOST") or _env_true("BOSS_BUILD_CACHE_PRUNE")
    report["over_by_bytes"] = size - cap
    if not dedicated:
        report["skipped"] = "shared machine: set BOSS_BUILD_CACHE_PRUNE=1 to prune"
        return report
    report.update(items=1, bytes=size - cap)
    if not dry_run:
        if cap_flag is None:
            from .build_cache_cap import cap_flag as _flag
            cap_flag = _flag(("docker", "builder", "prune"))
        docker(["builder", "prune", "-f", "--filter", "until=72h", cap_flag,
                f"{max(1, int(cap_gb))}gb"])
    return report


# ------------------------------------------------------------------------------------------ #
# the pass
# ------------------------------------------------------------------------------------------ #

def _docker(args: list[str]) -> str:
    from . import owned_process

    try:
        done = owned_process.run(["docker", *args], capture_output=True, text=True, timeout=600)
    except Exception:  # noqa: BLE001
        return ""
    return done.stdout if done.returncode == 0 else ""


def _git(args: list[str]) -> str:
    from . import owned_process

    try:
        done = owned_process.run(["git", *args], capture_output=True, text=True, timeout=120)
    except Exception:  # noqa: BLE001
        return ""
    return (done.stdout or "") + (done.stderr or "") if done.returncode == 0 else ""


def _live_preview_ids(engine: Any) -> set[str]:
    if engine is None:
        return {"*"}
    try:
        from sqlalchemy import text

        with engine.begin() as c:
            return {str(r[0]) for r in c.execute(text(
                "SELECT id FROM app_previews WHERE status IN ('starting', 'running')")).all()}
    except Exception:  # noqa: BLE001 — unknown: keep every log
        return {"*"}


def _safe(fn: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001 — one category failing never stops the others
        _log.debug("cleaner step failed", exc_info=True)
        return {"items": 0, "bytes": 0, "error": type(exc).__name__}


def run(engine: Any = None, *, dry_run: Optional[bool] = None,
        docker: Optional[Callable[[list[str]], str]] = None,
        git: Optional[Callable[[list[str]], str]] = None) -> dict[str, Any]:
    """One pass over every category; `dry_run` (default: BOSS_CLEANER_DRY_RUN) removes nothing."""
    dry = _env_true(DRY_RUN_ENV) if dry_run is None else bool(dry_run)
    claimed: set[str] = set()
    try:
        from .resource_ledger import claimed_dirs

        claimed = claimed_dirs(engine)
    except Exception:  # noqa: BLE001 — claims unknown: no temp tree is a leftover this pass
        claimed = {"/"}
    report: dict[str, Any] = {"at": time.time(), "dry_run": dry}
    report["temp_dirs"] = (_safe(lambda: temp_dirs(dry_run=dry, claimed=claimed))
                           if "/" not in claimed else {"items": 0, "bytes": 0,
                                                       "skipped": "claims unknown"})
    report["preview_logs"] = _safe(lambda: preview_logs(dry_run=dry,
                                                        live_ids=_live_preview_ids(engine)))
    report["worktrees"] = _safe(lambda: worktrees(dry_run=dry, roots=repo_roots(),
                                                  git=git or _git))
    from .resource_reaper import docker_available

    if docker is not None or docker_available():
        run_docker = docker or _docker
        install: Optional[str] = None
        if engine is not None:
            try:
                from .resource_ledger import install_id

                with engine.begin() as c:
                    install = install_id(c)
            except Exception:  # noqa: BLE001
                install = None
        report["volumes"] = _safe(lambda: volumes(dry_run=dry, install_id=install,
                                                  docker=run_docker))
        report["build_cache"] = _safe(lambda: build_cache(dry_run=dry, docker=run_docker))
    report["totals"] = {"items": sum(int((report.get(c) or {}).get("items") or 0)
                                     for c in CATEGORIES),
                        "bytes": sum(int((report.get(c) or {}).get("bytes") or 0)
                                     for c in CATEGORIES)}
    _count(report)
    _LAST.clear()
    _LAST.update(report)
    return report


def _count(report: dict[str, Any]) -> None:
    from . import self_telemetry

    m = self_telemetry.metrics()
    if m is None:
        return
    mode = "dry_run" if report.get("dry_run") else "removed"
    for category in CATEGORIES:
        got = report.get(category) or {}
        if got.get("items"):
            m.inc("boss_cleanup_items_total", int(got["items"]), category=category, mode=mode)
        if got.get("bytes"):
            m.inc("boss_cleanup_bytes_total", int(got["bytes"]), category=category, mode=mode)


#: The first pass waits a while after start, so it never competes with a boot's own work.
FIRST_PASS_AFTER_SECONDS = 600.0
_last_run = time.time() - EVERY_SECONDS + FIRST_PASS_AFTER_SECONDS


def tick(engine: Any) -> Optional[dict[str, Any]]:
    """The reaper's hook: a pass at most every EVERY_SECONDS; None when not due."""
    global _last_run
    if time.time() - _last_run < EVERY_SECONDS:
        return None
    _last_run = time.time()
    return run(engine)


def last_report() -> dict[str, Any]:
    return dict(_LAST)
