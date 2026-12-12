"""The API and the worker boot without numpy, scipy, statsmodels, ruptures, pyarrow, pandas and
patsy (#542 gate: an installed image that predates them could not start the API, because the
settings store imported the series contract at boot). Vigil loads the statistics libraries only
when a step computes something; configuration (settings, the run index, the /v1/vigil router)
must import without them."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]

PROBE = r'''
import importlib, importlib.abc, sys
BLOCK = {"numpy", "scipy", "statsmodels", "ruptures", "pyarrow", "pandas", "patsy"}
class Block(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path, target=None):
        if name.split(".")[0] in BLOCK:
            raise ModuleNotFoundError(f"No module named {name!r} (blocked by the test)")
sys.meta_path.insert(0, Block())
for mod in ("apps.api.app.main", "apps.worker.boss_worker.main",
            "boss_engine.vigil.settings_store", "boss_engine.vigil.runs",
            "boss_engine.vigil.tasks", "boss_engine.vigil.capabilities",
            "boss_engine.services.workflow_capabilities"):
    importlib.import_module(mod)
print("BOOTED")
'''


def test_the_api_and_worker_import_without_the_stats_libraries():
    env = {**os.environ, "PYTHONPATH": f"{ROOT}{os.pathsep}{ROOT / 'engine'}",
           "DATABASE_URL": os.environ.get("DATABASE_URL")
           or "postgresql://boss@127.0.0.1:1/boss_test_boot_probe"}
    got = subprocess.run([sys.executable, "-c", PROBE], cwd=ROOT, env=env, capture_output=True,
                         text=True, timeout=300)
    assert "BOOTED" in got.stdout, (got.stdout[-2000:], got.stderr[-4000:])
