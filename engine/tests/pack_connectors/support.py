"""Shared helpers for the pack-connector tests (G12): one place that knows how to build a
working instance of every registered mock, so the conformance and determinism suites run over
whatever the registry holds — a mock added later is tested with no change here."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from boss_engine.connectors.packs import REGISTRY, create_connector

#: Config each mock needs to come up in a test. A key with no entry needs none.
CONFIGS: dict[str, Any] = {
    "mock_file_drop": lambda tmp: {"drop_dir": str(Path(tmp) / "drops")},
    "mock_rest": lambda tmp: {"endpoints": {"GET /ping": {"status": 200, "body": "pong"}}},
}


def make(key: str, tmp_path, *, seed: int = 0):
    factory = CONFIGS.get(key)
    config = factory(tmp_path) if factory else None
    return create_connector(key, config, seed=seed)


def all_keys() -> list[str]:
    keys = REGISTRY.keys()
    assert keys, "the built-in mocks register on import"
    return keys
