"""Some worker tests import the package as `boss_worker` (how the worker image runs it), others as
`apps.worker.boss_worker` (from the repository root). Put apps/worker on the path so both work
under the same PYTHONPATH=.:engine every other suite uses (scripts/test-tier.sh, CI)."""
from __future__ import annotations

# NO TEST TOUCHES THE REAL HOME (engine/boss_engine/dev/test_home.py; 2026-12-03 a test run
# deleted real backups from ~/boss-backups): a temporary HOME for the session and for each test,
# and a guard that fails the run on any path under the real home's BOSS entries. FIRST, before
# anything reads HOME.
import sys as _sys  # noqa: E402
from pathlib import Path as _Path  # noqa: E402

_REPO_ROOT = _Path(__file__).resolve().parents[3]
if str(_REPO_ROOT / "engine") not in _sys.path:
    _sys.path.insert(0, str(_REPO_ROOT / "engine"))
from boss_engine.dev import test_home as _test_home  # noqa: E402

_test_home.activate(_REPO_ROOT)
from boss_engine.dev.test_home import *  # noqa: E402,F401,F403

import sys
from pathlib import Path

WORKER = str(Path(__file__).resolve().parents[1])
if WORKER not in sys.path:
    sys.path.insert(0, WORKER)
