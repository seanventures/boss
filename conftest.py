"""Repository-wide test setup: every pytest run from the repository root gets a temporary HOME
and the real-home guard (engine/boss_engine/dev/test_home.py)."""
from __future__ import annotations

# NO TEST TOUCHES THE REAL HOME (engine/boss_engine/dev/test_home.py; 2026-12-03 a test run
# deleted real backups from ~/boss-backups): a temporary HOME for the session and for each test,
# and a guard that fails the run on any path under the real home's BOSS entries. FIRST, before
# anything reads HOME.
import sys as _sys  # noqa: E402
from pathlib import Path as _Path  # noqa: E402

_REPO_ROOT = _Path(__file__).resolve().parents[0]
if str(_REPO_ROOT / "engine") not in _sys.path:
    _sys.path.insert(0, str(_REPO_ROOT / "engine"))
from boss_engine.dev import test_home as _test_home  # noqa: E402

_test_home.activate(_REPO_ROOT)
from boss_engine.dev.test_home import *  # noqa: E402,F401,F403

# A PROJECT MADE IN A TEST IS SEEDED WHOLE in the request: no worker runs the `project.seed` job
# here (bootstrap.seed_project_later). test_creating_a_project_is_fast.py asks for the split.
import os as _os  # noqa: E402

_os.environ.setdefault("BOSS_PROJECT_SEED_IN_BACKGROUND", "0")
