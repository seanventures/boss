"""Keep one shard's part of a file that the P0 split cut by test (scripts/p0_shards.py).

Loaded with `-p pytest_p0_parts` (scripts/pytest_plugins/ on PYTHONPATH, a directory holding
only this module, so nothing else in scripts/ can shadow an import) when P0_PARTS names a parts.json:
    {"<repo-relative file>": {"of": m, "keep": [k, ...], "tests": {"<node id>": seconds}}}
Every shard collects the whole file and computes the same assignment of its node ids
(p0_shards.assign_nodes), then keeps only the parts it owns; the rest are deselected.
"""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path

_SPEC = importlib.util.spec_from_file_location(
    "_boss_p0_shards", Path(__file__).resolve().parents[1] / "p0_shards.py")
p0_shards = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(p0_shards)


def _key(item) -> tuple[str, str]:
    path = Path(str(item.path)).resolve()
    try:
        rel = path.relative_to(p0_shards.ROOT).as_posix()
    except ValueError:
        rel = path.as_posix()
    rest = item.nodeid.split("::", 1)[1] if "::" in item.nodeid else item.name
    return rel, f"{rel}::{rest}"


def pytest_collection_modifyitems(config, items):
    spec = os.environ.get("P0_PARTS")
    if not spec:
        return
    parts = json.loads(Path(spec).read_text(encoding="utf-8") or "{}")
    if not parts:
        return
    by_file: dict[str, list[str]] = {}
    keyed = []
    for item in items:
        f, node = _key(item)
        keyed.append((item, f, node))
        if f in parts:
            by_file.setdefault(f, []).append(node)
    assigned = {f: p0_shards.assign_nodes(nodes, int(parts[f]["of"]), parts[f].get("tests") or {})
                for f, nodes in by_file.items()}
    keep, drop = [], []
    for item, f, node in keyed:
        if f in assigned and assigned[f][node] not in parts[f]["keep"]:
            drop.append(item)
        else:
            keep.append(item)
    if drop:
        config.hook.pytest_deselected(items=drop)
        items[:] = keep
