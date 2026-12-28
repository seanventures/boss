"""No build process outlives the command that started it (WS1 memory, 2026-12-28).

Measured on the laptop install: after a build's e2e command ended, Playwright's `webServer`
trees (`npm run dev -w apps/api`, `npm run start -w apps/web`: ts-node and next-server, ~300 MB)
lived on as the run's sandbox uid, reparented to PID 1, until the whole run ended. Playwright
starts them detached (a session of their own), so `boss-sandbox-exec`'s group kill missed them;
their ownership token sits in an environment only the run's uid may read, and the API's uid may
not signal them, so OwnedPopen.end() reported a clean tree.

The rule (sandbox_identity.orphaned_processes): a sandbox-pool process whose parent is neither
the helper nor another pool process has lost its launcher; it is ended as its own uid.
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from boss_engine.services import owned_process, resource_reaper, sandbox_identity
from boss_engine.services.owned_process import ProcInfo

POOL_UID = sandbox_identity.UID_BASE + 500


def _p(pid, ppid, comm="node", state="S"):
    return ProcInfo(pid=pid, ppid=ppid, pgid=pid, state=state, comm=comm)


def test_a_pool_process_whose_launcher_is_gone_is_an_orphan_with_its_descendants():
    census = [
        _p(1, 0, "docker-init"),
        _p(8, 1, "python"),                       # the API's supervisor (not the pool)
        _p(130, 8, "python"),                     # an API worker
        _p(200, 130, sandbox_identity.HELPER_COMM),  # a live launcher
        _p(201, 200, "sh"),                       # its command
        _p(202, 201, "node"),                     # below the command: fine
        _p(300, 1, "sh"),                         # setsid'd webServer, reparented to PID 1
        _p(301, 300, "node"),
        _p(302, 301, "next-server"),
        _p(400, 1, "sleep"),                      # not a pool uid: never touched
        _p(500, 1, "node", state="Z"),            # a zombie: init's to reap, nothing to kill
    ]
    pool = {201, 202, 300, 301, 302, 500}
    found = sandbox_identity.orphaned_processes(
        census, uid_of=lambda pid: POOL_UID if pid in pool else None)
    assert found == {POOL_UID: [300, 301, 302]}


def test_a_process_of_another_run_uid_below_an_orphan_is_judged_on_its_own():
    census = [_p(1, 0, "init"), _p(10, 1, "sh"), _p(11, 10, sandbox_identity.HELPER_COMM),
              _p(12, 11, "sh")]
    uids = {10: POOL_UID, 12: POOL_UID + 1}
    found = sandbox_identity.orphaned_processes(census, uid_of=uids.get)
    assert found == {POOL_UID: [10]}


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True,
                           text=True).stdout.strip()
    return bool(state) and not state.startswith("Z")


class _FakeIdentity:
    """The parts of SandboxIdentity a spawn uses, with a helper that behaves like the real one
    (a new session for the command, the command's group SIGKILLed when it exits) minus the uid."""

    def __init__(self, helper: Path):
        self.uid = POOL_UID
        self.helper = helper

    def wrap(self, args, *, shell=False):
        argv = ["/bin/sh", "-c", args] if isinstance(args, str) else [str(a) for a in args]
        return [str(self.helper), "run", str(self.uid), "--", *argv]

    def env(self, env):
        return dict(os.environ if env is None else env)

    def cwd(self, cwd):
        return cwd


FAKE_HELPER = textwrap.dedent("""\
    #!{python}
    import os, signal, sys
    assert sys.argv[1] == "run" and sys.argv[3] == "--", sys.argv
    argv = sys.argv[4:]
    child = os.fork()
    if child == 0:
        os.setsid()
        os.execvp(argv[0], argv)
    _, status = os.waitpid(child, 0)
    try:
        os.killpg(child, signal.SIGKILL)     # the real helper ends the command's GROUP only
    except (ProcessLookupError, PermissionError):
        pass
    sys.exit(os.waitstatus_to_exitcode(status) if hasattr(os, "waitstatus_to_exitcode") else 0)
    """)


@pytest.fixture
def fake_helper(tmp_path, monkeypatch):
    helper = tmp_path / "boss-sandbox-exec"      # its comm is the helper's, as on an install
    helper.write_text(FAKE_HELPER.format(python=sys.executable))
    helper.chmod(0o755)
    monkeypatch.setenv(sandbox_identity.HELPER_ENV, str(helper))
    ident = _FakeIdentity(helper)
    monkeypatch.setattr(sandbox_identity, "for_owner", lambda owner: ident)
    return ident


def test_what_a_sandboxed_command_started_in_its_own_session_ends_with_it(tmp_path, fake_helper,
                                                                          monkeypatch):
    """Playwright's webServer, as a real process: the command starts a detached child and exits.
    The helper's group kill misses it; OwnedPopen.end() must not."""
    pids_file = tmp_path / "pids"
    script = textwrap.dedent(f"""\
        import os, subprocess
        server = subprocess.Popen(["sleep", "300"], start_new_session=True)
        open({str(pids_file)!r}, "w").write(f"{{os.getpid()}} {{server.pid}}")
        """)

    def pool_uid(pid):        # the run's uid, as the kernel would report it, for its processes
        try:
            mine = {int(p) for p in pids_file.read_text().split()}
        except (OSError, ValueError):
            return None
        return POOL_UID if pid in mine else None

    monkeypatch.setattr(sandbox_identity, "_pool_uid", pool_uid)
    owner = owned_process.Owner(kind="ws1_test", id="crun_ws1_orphan")
    proc = owned_process.OwnedPopen([sys.executable, "-c", script], owner=owner, record=False)
    try:
        assert proc.wait(timeout=60) == 0
        server = int(pids_file.read_text().split()[1])
        deadline = time.monotonic() + 10
        while _alive(server) and time.monotonic() < deadline:
            time.sleep(0.1)
        assert not _alive(server), "the detached server outlived the command that started it"
    finally:
        try:
            os.kill(int(pids_file.read_text().split()[1]), signal.SIGKILL)
        except (OSError, ValueError, IndexError):
            pass


def test_every_reaper_pass_ends_sandbox_orphans(monkeypatch):
    calls = []
    monkeypatch.setattr(sandbox_identity, "reap_orphans",
                        lambda **kw: calls.append(kw) or {"processes": 2, "uids": [POOL_UID]})
    report = resource_reaper.reap_processes(None, ledger=False)
    assert calls and report["sandbox_orphans"] == 2


def test_the_reaper_sweeps_orphans_when_the_api_starts():
    import inspect

    source = inspect.getsource(resource_reaper.start)
    loop = source.split("def _loop", 1)[1]
    assert loop.index("reap_orphans") < loop.index("time.sleep(interval)"), \
        "a previous API process's leftovers must go at start, not a minute later"
