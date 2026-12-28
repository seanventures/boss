"""Every cache the API keeps in a process's memory stays bounded (WS1 memory, 2026-12-28).

An API worker process holds ~600 MB on the laptop install, and an 8 GB Docker VM has no room for
it to grow. The inventory (process_state_inventory.STATE) already names every module-level
container the code writes at run time; this holds each `cache` to a bound:

  * EVICTS: the module removes entries (pop / popitem / del / clear / discard / remove /
    move_to_end, a len() check, a maxlen, rebinding the name, or handing it to a prune / evict /
    trim helper); or
  * BOUNDED_BY_KEYS: its keys come from a small, fixed set (a provider, a project, a single
    slot), with the reason written here.

A new cache keyed by something that grows (a run, a request, an ETag, a URL) with neither fails
here: give it an eviction, or say why its keys cannot grow.

Static: parses the source, imports nothing of the app.
"""
from __future__ import annotations

import re
from pathlib import Path

from apps.api.tests.process_state_inventory import STATE

ROOT = Path(__file__).resolve().parents[3]

BOUNDED_BY_KEYS = {
    "apps/api/app/main.py:_db_health_cache": "one slot: the database's reachability",
    "engine/boss_engine/connectors/intake/gmail/adapter.py:_JWKS_CACHE": "one key set (Google's)",
    "engine/boss_engine/identity/agent_merge.py:_ALIASES_SEEN": "one entry per database URL",
    "engine/boss_engine/oidc_provider/pools.py:_SUBJECT_KEYS": "one entry per configured pool",
    "engine/boss_engine/services/acceptance/verdict.py:_TOKENS": "one regex per (bool, bool) flag pair: 4",
    "engine/boss_engine/services/activity_log.py:_COMPLETE": "one entry per database URL",
    "engine/boss_engine/services/app_alerts.py:_BUNDLED_CHECK": "one slot: the bundled Prometheus",
    "engine/boss_engine/services/cli_harness.py:_catalog_cache": "one entry per CLI harness",
    "engine/boss_engine/services/code_agent.py:_SANDBOX_FACTS": "one slot",
    "engine/boss_engine/services/command_center_view.py:_DELIVERY_MEMO": "one entry per project",
    "engine/boss_engine/services/connector_catalog.py:_CACHE": "one entry per shipped catalog file",
    "engine/boss_engine/services/fleet_ca.py:_CA_CACHE": "one slot: the fleet CA",
    "engine/boss_engine/services/host_jobs.py:_SEED_CACHE": "one slot: the signing seed",
    "engine/boss_engine/services/kit.py:_FILES": "one entry per shipped kit file",
    "engine/boss_engine/services/model_router/store.py:_GENERATION": "one counter",
    "engine/boss_engine/services/model_router/store.py:_SHIPPED_POLICIES": "one entry per shipped policy file",
    "engine/boss_engine/services/openai_adapter.py:_price_overrides_cache": "one slot: the current setting",
    "engine/boss_engine/services/openrouter_catalog.py:_CACHE": "one slot: the catalog",
    "engine/boss_engine/services/production.py:_ORIGIN_CACHE": "one slot: the public origin",
    "engine/boss_engine/services/scoped_budgets.py:_ANY": "one slot",
    "engine/boss_engine/services/setup_actions.py:_LISTS": "one entry per model source",
    "engine/boss_engine/services/setup_actions.py:_LIST_PRICES": "one entry per model source",
    "engine/boss_engine/services/step_agents.py:_PERSON_ONLY_CACHE": "one entry per capability",
    "engine/boss_engine/services/storage_watch.py:_SANDBOX_DU": "one slot: the sandbox tree",
    "engine/boss_engine/services/work_hold.py:_CACHE": "one slot: the hold state",
    "engine/boss_engine/vigil/sources/table.py:_BOSS_FINGERPRINTS": "one entry per database URL",
}


def evicts(source: str, name: str) -> bool:
    """Does the module ever remove entries from `name`, or replace it inside a function?"""
    n = re.escape(name)
    return bool(re.search(
        rf"{n}\.(pop|popitem|clear|discard|remove|move_to_end)\(|del {n}\[|len\({n}\)|maxlen"
        rf"|\w*(prune|evict|trim)\w*\(\s*{n}\b|^[ \t]+(global\s+)?{n}\s*=[^=]",
        source, re.M))


def test_every_cache_evicts_or_has_a_fixed_key_set():
    unbounded = []
    for key, (kind, *_rest) in STATE.items():
        if kind != "cache" or key in BOUNDED_BY_KEYS:
            continue
        path, name = key.rsplit(":", 1)
        if not evicts((ROOT / path).read_text(encoding="utf-8"), name):
            unbounded.append(key)
    assert not unbounded, (
        "caches with no eviction and no fixed key set (add one, or a reason to BOUNDED_BY_KEYS):\n  "
        + "\n  ".join(unbounded))


def test_the_allowlist_names_only_caches_that_exist():
    stale = [k for k in BOUNDED_BY_KEYS if STATE.get(k, ("",))[0] != "cache"]
    assert not stale, stale


def test_an_unbounded_cache_would_be_caught():
    grows = "_SEEN: dict = {}\n\ndef f(k):\n    _SEEN[k] = 1\n"
    assert not evicts(grows, "_SEEN")
    pruned = grows + "\ndef g(at):\n    _prune(_SEEN, at)\n"
    assert evicts(pruned, "_SEEN")
    popped = grows + "\ndef g(k):\n    _SEEN.pop(k, None)\n"
    assert evicts(popped, "_SEEN")
