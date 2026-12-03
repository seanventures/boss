"""THE RUN'S GIT CAN READ ITS OWN .git/info/exclude (video 2, laptop run 4, 2026-12-03).

Every git the agent ran in the corrected Lumen Pay build said "warning: unable to access
'.git/info/exclude': Permission denied", and the step log showed it raw. BOSS writes the exclude
(its build-artifact ignores) while the checkout still sits in BOSS's PRIVATE staging, where
workspace_perms.shared_mode rightly gives it 0600, BOSS's — and the checkout is then moved into
the run's directory with the file unchanged, unreadable to the run's uid. Once published there,
the exclude is written again with the mode its place gives it (0666 inside the run's own 2770
directory).
"""
from __future__ import annotations

import inspect
import os
import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace

from boss_engine.services import sandbox

OTHER = os.geteuid() + 1


def _repo(path: Path) -> Path:
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    return path


def _box(ws: Path, ident):
    box = sandbox.EphemeralSandbox(SimpleNamespace(sandbox_validation_timeout_seconds=60,
                                                   sandbox_validation_output_limit_chars=10000),
                                   task_id="crun_test")
    box.path = ws
    box._sandbox = ident
    return box


def test_an_exclude_written_in_staging_is_readable_once_the_checkout_is_published(tmp_path):
    root = tmp_path.resolve()
    run_dir = root / "runs" / "owner-1"
    run_dir.mkdir(parents=True)
    os.chmod(run_dir.parent, 0o711)
    os.chmod(run_dir, 0o2770)
    ident = SimpleNamespace(uid=OTHER, run_dir=run_dir)
    staging = _repo(root / "staging" / "checkout")
    box = _box(staging, ident)
    box._write_local_excludes()                       # in staging: private, as it must be
    exclude = staging / ".git/info/exclude"
    assert stat.S_IMODE(os.stat(exclude).st_mode) == 0o600
    published = run_dir / "crun_test-x"
    os.replace(staging, published)                    # what provision() does
    box.path = published
    box._share_local_excludes()
    moved = published / ".git/info/exclude"
    assert stat.S_IMODE(os.stat(moved).st_mode) == 0o666
    assert "# BOSS sandbox artifact ignores" in moved.read_text()


def test_provision_shares_the_exclude_after_publishing_the_checkout():
    src = inspect.getsource(sandbox.EphemeralSandbox.provision)
    assert src.index("self.path = destination") < src.index("self._share_local_excludes()")
