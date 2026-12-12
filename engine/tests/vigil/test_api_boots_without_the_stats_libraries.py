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
            "boss_engine.services.workflow_capabilities",
            # S5: the router's config paths, the health-skill schema, the agents, feedback,
            # impact, root cause and change feed import without the statistics libraries.
            "apps.api.app.routers.vigil", "boss_engine.vigil.skills", "boss_engine.vigil.agents",
            "boss_engine.vigil.engines", "boss_engine.vigil.feedback",
            "boss_engine.vigil.impact", "boss_engine.vigil.rootcause",
            "boss_engine.vigil.validator", "boss_engine.vigil.changes",
            "boss_engine.vigil.logs", "boss_engine.vigil.redact", "boss_engine.vigil.scripted",
            "boss_engine.tools.vigil_tools", "boss_engine.services.skill_sources"):
    importlib.import_module(mod)
# S5's config path, exercised: the demo health skill parsed, normalised, validated (schema
# and secrets) and turned into the model a task scope carries.
from boss_engine.vigil import skills as hs
doc = hs.normalise(hs.parse(hs.demo_skill_text()))
assert hs.validate(doc) == [], hs.validate(doc)
hs.to_model(doc, skill_key="health_demo_fleet", version=1)
print("BOOTED")
'''


def test_the_api_and_worker_import_without_the_stats_libraries():
    env = {**os.environ, "PYTHONPATH": f"{ROOT}{os.pathsep}{ROOT / 'engine'}",
           "DATABASE_URL": os.environ.get("DATABASE_URL")
           or "postgresql://boss@127.0.0.1:1/boss_test_boot_probe"}
    got = subprocess.run([sys.executable, "-c", PROBE], cwd=ROOT, env=env, capture_output=True,
                         text=True, timeout=300)
    assert "BOOTED" in got.stdout, (got.stdout[-2000:], got.stderr[-4000:])
