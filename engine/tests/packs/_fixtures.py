"""The hello pack, loaded once per test from the shipped example (examples/packs/hello-pack).

Tests deep-copy it and break ONE thing each, asserting the named finding — the same style as
the template validator's suite."""
from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

from boss_engine.packs import load_manifest_yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
HELLO_PACK_PATH = REPO_ROOT / "examples" / "packs" / "hello-pack" / "boss-pack.yaml"
HELLO_OVERLAY_PATH = REPO_ROOT / "examples" / "packs" / "hello-pack" / "overlay.example.yaml"

_CACHE: dict[str, Any] = {}


def hello_pack() -> dict[str, Any]:
    """A fresh deep copy of the sealed hello pack manifest."""
    if "manifest" not in _CACHE:
        _CACHE["manifest"] = load_manifest_yaml(HELLO_PACK_PATH.read_text())
    return copy.deepcopy(_CACHE["manifest"])


def hello_overlay() -> dict[str, Any]:
    """A fresh deep copy of the example customer overlay."""
    import yaml

    if "overlay" not in _CACHE:
        _CACHE["overlay"] = yaml.safe_load(HELLO_OVERLAY_PATH.read_text())
    return copy.deepcopy(_CACHE["overlay"])
