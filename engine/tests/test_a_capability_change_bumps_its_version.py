"""A CHANGE TO WHAT A CAPABILITY DOES BUMPS ITS VERSION (BOSSAPP-1518).

Runs are pinned to the handler versions they started on (services/run_code_pins.py). A change to
a capability's declared shape or to the tool handler that performs it, shipped without a version
bump, would reach every in-flight run silently — the thing pinning exists to stop. This holds
each capability's code fingerprint next to its version (engine/tests/fixtures/
capability_versions.json, written by scripts/record-capability-versions.py):

  * fingerprint changed, version not bumped: FAILS. Bump `Capability.version`; if a run that
    started on the old version may simply go on, also list it in `compatible_with`.
  * version bumped: the fixture must be re-recorded with the new fingerprint.
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _script():
    spec = importlib.util.spec_from_file_location(
        "record_capability_versions", ROOT / "scripts/record-capability-versions.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_no_capability_changed_without_a_version_bump():
    script = _script()
    recorded = json.loads(script.FIXTURE.read_text(encoding="utf-8"))
    now = script.fingerprints()
    unbumped, unrecorded = [], []
    for key, current in now.items():
        before = recorded.get(key)
        if before is None:
            unrecorded.append(key)
            continue
        if current["fingerprint"] != before["fingerprint"]:
            if current["version"] <= before["version"]:
                unbumped.append(f"{key} (v{current['version']})")
            else:
                unrecorded.append(key)
        elif current["version"] != before["version"]:
            unrecorded.append(key)
    assert not unbumped, (
        f"{', '.join(unbumped)}: the capability's shape or its tool handler changed, but its "
        "version did not. Runs in flight are pinned to that version and would run the new code "
        "silently. Bump Capability.version in services/workflow_capabilities.py — and, when a run "
        "started on the old version may go on unchanged, list it in compatible_with — then run "
        "python3 scripts/record-capability-versions.py and commit the result.")
    assert not unrecorded, (
        f"{', '.join(sorted(unrecorded))}: new or re-versioned capabilities are not recorded — "
        "run python3 scripts/record-capability-versions.py and commit the result.")
    assert set(recorded) <= set(now), "a removed capability is still recorded: re-record"


def test_every_compatible_with_names_an_older_recorded_version():
    from boss_engine.services.workflow_capabilities import CAPABILITIES

    for key, capability in CAPABILITIES.items():
        assert all(1 <= v < capability.version for v in capability.compatible_with), key
