"""G24: a sandboxed build can install (or use) Playwright's Chromium.

Marquee Retail (crun_8fe4d3f0): the e2e step failed with
`EACCES: permission denied, mkdir '/var/lib/boss/toolchain-cache/playwright/__dirlock'`. Two
faults, one outcome:

* the run's PLAYWRIGHT_BROWSERS_PATH was BOSS's shared browser cache, read-only to every run
  uid by design — and `playwright install` takes its lock inside that directory before it checks
  anything, so every install failed, cached browser or not;
* the cache was never asked for the app's version: an npm workspace hoists @playwright/test to
  the root's node_modules, and project_version looked only in the app folder.

Now each run gets its own browsers directory (SandboxIdentity.browsers_env), holding links to
every browser the shared cache has, writable to that run only; and project_version reads the
hoisted package the way Node resolves it. The shared cache stays unwritable to runs.
"""
from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path

import pytest

from boss_engine.services import owned_process, playwright_cache, sandbox_identity


def _shared_cache(tmp_path: Path) -> Path:
    """BOSS's shared cache as a run sees it: chromium cached, the directory not writable."""
    shared = tmp_path / "toolchain-cache" / "playwright"
    browser = shared / "chromium-1223"
    browser.mkdir(parents=True)
    (browser / "INSTALLATION_COMPLETE").write_text("")
    (shared / "chromium_headless_shell-1223").mkdir()
    (shared / ".links").mkdir()
    (shared / ".boss-chromium-1.60.0.ok").write_text("1.60.0\n")
    (shared / ".install.lock").write_text("")
    return shared


def _ident(tmp_path: Path) -> sandbox_identity.SandboxIdentity:
    ident = sandbox_identity.SandboxIdentity(key="run-g24", uid=61424, run_dir=tmp_path / "run")
    ident.run_dir.mkdir()
    for sub in (ident.home, ident.tmp, ident.browsers):   # what acquire() makes
        sub.mkdir(mode=0o700)       # this process plays both BOSS and the run: owner-only is enough
    return ident


@pytest.fixture
def read_only(tmp_path):
    made: list[Path] = []

    def lock(path: Path) -> Path:
        os.chmod(path, 0o500)       # not writable, as the shared cache is to a run uid
        made.append(path)
        return path

    yield lock
    for path in made:
        os.chmod(path, 0o700)


def test_a_run_installs_into_its_own_browsers_directory_not_the_shared_cache(tmp_path, read_only):
    shared = read_only(_shared_cache(tmp_path))
    ident = _ident(tmp_path)

    env = ident.env({"PATH": os.defpath, "PLAYWRIGHT_BROWSERS_PATH": str(shared)})

    own = Path(env["PLAYWRIGHT_BROWSERS_PATH"])
    assert own == ident.browsers and own != shared
    # What `playwright install` does first, then what it records: both succeed here.
    (own / "__dirlock").mkdir()
    (own / ".links").mkdir()
    (own / ".links" / "a-project").write_text("/x/node_modules/playwright-core")
    # The cached browser is already installed, as Playwright checks it: no download.
    assert (own / "chromium-1223" / "INSTALLATION_COMPLETE").is_file()
    assert (own / "chromium-1223").resolve() == (shared / "chromium-1223").resolve()
    # BOSS's bookkeeping is not handed to the run.
    assert not (own / ".install.lock").exists()
    assert not (own / ".boss-chromium-1.60.0.ok").exists()


def test_the_shared_cache_stays_unwritable_to_a_run(tmp_path, read_only):
    if os.geteuid() == 0:
        pytest.skip("root writes anywhere; the fence is the run uid's")
    shared = read_only(_shared_cache(tmp_path))
    with pytest.raises(PermissionError):
        (shared / "__dirlock").mkdir()


def test_a_browser_cached_mid_run_is_seen_by_the_next_command(tmp_path):
    shared = _shared_cache(tmp_path)
    ident = _ident(tmp_path)
    ident.env({"PLAYWRIGHT_BROWSERS_PATH": str(shared)})
    (shared / "chromium-1255").mkdir()          # playwright_cache.ensure, during the run
    (shared / "chromium-1255" / "INSTALLATION_COMPLETE").write_text("")
    env = ident.env({"PLAYWRIGHT_BROWSERS_PATH": str(shared)})
    assert (Path(env["PLAYWRIGHT_BROWSERS_PATH"]) / "chromium-1255" / "INSTALLATION_COMPLETE").is_file()


def test_a_download_the_run_made_is_kept(tmp_path):
    shared = _shared_cache(tmp_path)
    ident = _ident(tmp_path)
    mine = ident.browsers / "chromium-1223"
    mine.mkdir()                                 # the run downloaded it itself
    ident.env({"PLAYWRIGHT_BROWSERS_PATH": str(shared)})
    assert mine.is_dir() and not mine.is_symlink()


def test_a_browsers_directory_the_run_swapped_is_never_written(tmp_path):
    shared = _shared_cache(tmp_path)
    ident = _ident(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    shutil.rmtree(ident.browsers)
    ident.browsers.symlink_to(elsewhere)
    env = ident.env({"PLAYWRIGHT_BROWSERS_PATH": str(shared)})
    assert env["PLAYWRIGHT_BROWSERS_PATH"] == str(shared)
    assert list(elsewhere.iterdir()) == []


def test_hermetic_mode_and_a_path_inside_the_run_are_left_alone(tmp_path):
    ident = _ident(tmp_path)
    assert ident.env({"PLAYWRIGHT_BROWSERS_PATH": "0"})["PLAYWRIGHT_BROWSERS_PATH"] == "0"
    inside = str(ident.tmp / "pw")
    assert ident.env({"PLAYWRIGHT_BROWSERS_PATH": inside})["PLAYWRIGHT_BROWSERS_PATH"] == inside


@pytest.fixture()
def fake_helper(monkeypatch):
    """acquire() with a stand-in boss-sandbox-exec that runs the argv as this uid (as
    test_previews_run_in_the_sandbox does): the run's directories and the spawn path are real."""
    short = Path(tempfile.mkdtemp(prefix="g24sbx", dir="/tmp"))
    run_root, shim_root = short / "runs", short / "shim"
    run_root.mkdir()
    shim_root.mkdir()
    helper = short / "boss-sandbox-exec"
    helper.write_text("#!/bin/sh\nif [ \"$1\" = run ]; then shift 3; exec \"$@\"; fi\nexit 0\n")
    helper.chmod(0o755)
    monkeypatch.setenv(sandbox_identity.HELPER_ENV, str(helper))
    monkeypatch.setenv(sandbox_identity.RUN_ROOT_ENV, str(run_root))
    monkeypatch.setenv(sandbox_identity.MODE_ENV, "required")
    monkeypatch.setenv(sandbox_identity.NETWORK_ENV, "off")
    monkeypatch.setattr(sandbox_identity, "SHIM_ROOT", str(shim_root))
    yield short
    shutil.rmtree(short, ignore_errors=True)


def test_a_command_a_run_spawns_can_take_playwrights_lock(tmp_path, fake_helper, read_only):
    """The whole path: acquire() makes the run's browsers directory, and a command spawned for
    the run (owned_process) gets it in its environment and takes the lock in it."""
    shared = read_only(_shared_cache(tmp_path))
    ident = sandbox_identity.acquire("g24-run", seed_logins=False)
    try:
        assert ident.browsers.is_dir()
        proc = owned_process.run(
            ["sh", "-c", 'mkdir "$PLAYWRIGHT_BROWSERS_PATH/__dirlock" && '
                         'test -f "$PLAYWRIGHT_BROWSERS_PATH/chromium-1223/INSTALLATION_COMPLETE" '
                         '&& echo "$PLAYWRIGHT_BROWSERS_PATH"'],
            env={"PATH": os.defpath, "PLAYWRIGHT_BROWSERS_PATH": str(shared)},
            owner=owned_process.Owner("code_run", "g24-run", "proj_g24"),
            capture_output=True, text=True, timeout=30)
        assert proc.returncode == 0, proc.stderr
        assert Path(proc.stdout.strip()).resolve() == ident.browsers.resolve()
    finally:
        sandbox_identity.release("g24-run")


def test_a_hoisted_playwright_version_is_found(tmp_path):
    (tmp_path / ".git").mkdir()
    pkg = tmp_path / "node_modules" / "@playwright" / "test"
    pkg.mkdir(parents=True)
    (pkg / "package.json").write_text(json.dumps({"name": "@playwright/test", "version": "1.60.0"}))
    web = tmp_path / "apps" / "web"
    web.mkdir(parents=True)
    assert playwright_cache.project_version(web) == "1.60.0"


def test_the_version_search_stops_at_the_repository(tmp_path):
    pkg = tmp_path / "node_modules" / "playwright"
    pkg.mkdir(parents=True)
    (pkg / "package.json").write_text(json.dumps({"version": "1.50.0"}))
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "apps" / "web").mkdir(parents=True)
    assert playwright_cache.project_version(repo / "apps" / "web") is None


@pytest.mark.skipif(not sandbox_identity.available() or sandbox_identity.mode() == "off",
                    reason="needs boss-sandbox-exec and a run uid pool (the BOSS image)")
def test_a_real_run_uid_can_take_playwrights_lock(tmp_path):
    """Inside the BOSS image: a leased run uid takes the lock `playwright install` takes, and
    reads the cached browser, in the directory its environment names."""
    from boss_engine.services import playwright_cache as pc

    shared = pc.browsers_dir()
    if shared is None:
        pytest.skip("no shared browser cache in this process")
    ident = sandbox_identity.acquire("g24-playwright-proof")
    try:
        env = ident.env({"PATH": os.defpath, "PLAYWRIGHT_BROWSERS_PATH": str(shared)})
        argv = ident.wrap('mkdir "$PLAYWRIGHT_BROWSERS_PATH/__dirlock" && '
                          'rmdir "$PLAYWRIGHT_BROWSERS_PATH/__dirlock"', shell=True)
        proc = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=30)
        assert proc.returncode == 0, proc.stderr
        assert stat.S_IMODE(os.stat(shared).st_mode) & 0o002 == 0
    finally:
        sandbox_identity.release("g24-playwright-proof")
