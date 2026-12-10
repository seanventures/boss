"""The API keeps no source of truth in a process's memory (BOSSAPP-1640, 2026-12-09).

The operator: "ephemeral states are fine, but I'm not comfortable even the rate limits are in
memory … save intermediate states in database rather keeping in memory, I'd expect the APIs are
stateless so when we distribute we can achieve better performance."

So every module-level container the API's code changes at run time (a dict, set, list, deque …
assigned at module level and written to inside a function) is in the inventory,
process_state_inventory.STATE, as one of:

  cache     a rebuildable copy of the database, a file or a remote answer (TTL or invalidation);
  registry  filled from code at import or start-up, the same in every process;
  process   a handle to THIS process's own threads, children, sockets, pools, or its own
            log-once / telemetry counters: per process by nature, needed by no other;
  truth     state another request or process decides on (a limit, a dedupe, "is it running",
            job progress a later request polls). Each names how it moves to the database and
            its size (S / M / L), and is tracked by BOSSAPP-1640.

What breaks here:
  * a NEW module-level container written at run time that the inventory does not classify;
  * an inventory entry that no longer exists (the list only describes the code as it is);
  * serve.MULTI_WORKER_READY turned on while any `truth` entry (or truth-holding singleton) is
    left: the API runs one worker until the last one has moved.

Static: parses the source, imports nothing of the app.
"""
from __future__ import annotations

import ast
from collections import Counter
from pathlib import Path

from apps.api.tests.process_state_inventory import KINDS, SINGLETONS, SIZES, STATE

ROOT = Path(__file__).resolve().parents[3]
SCANNED = (ROOT / "apps/api/app", ROOT / "engine/boss_engine")

_CONTAINER_CALLS = {"dict", "set", "list", "OrderedDict", "defaultdict", "deque", "Counter",
                    "WeakValueDictionary", "WeakKeyDictionary", "WeakSet"}
_MUTATORS = {"add", "append", "pop", "popitem", "update", "clear", "setdefault", "discard",
             "remove", "appendleft", "extend", "insert", "move_to_end", "__setitem__"}


def module_state() -> set[str]:
    """`path:NAME` of every module-level container a function in the same module writes to."""
    found: set[str] = set()
    for root in SCANNED:
        for path in sorted(root.rglob("*.py")):
            if "/tests/" in path.as_posix() or path.name.startswith("test_"):
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            containers: set[str] = set()
            for node in tree.body:
                target = value = None
                if (isinstance(node, ast.Assign) and len(node.targets) == 1
                        and isinstance(node.targets[0], ast.Name)):
                    target, value = node.targets[0].id, node.value
                elif (isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name)
                      and node.value is not None):
                    target, value = node.target.id, node.value
                if target is None:
                    continue
                if isinstance(value, (ast.Dict, ast.Set, ast.List)) or (
                        isinstance(value, ast.Call)
                        and ast.unparse(value.func).split(".")[-1] in _CONTAINER_CALLS):
                    containers.add(target)
            if not containers:
                continue
            written: set[str] = set()
            for fn in ast.walk(tree):
                if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                for n in ast.walk(fn):
                    if isinstance(n, (ast.Assign, ast.AugAssign, ast.Delete)):
                        targets = n.targets if isinstance(n, (ast.Assign, ast.Delete)) else [n.target]
                        for t in targets:
                            if (isinstance(t, ast.Subscript) and isinstance(t.value, ast.Name)
                                    and t.value.id in containers):
                                written.add(t.value.id)
                    if (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                            and isinstance(n.func.value, ast.Name)
                            and n.func.value.id in containers and n.func.attr in _MUTATORS):
                        written.add(n.func.value.id)
            rel = path.relative_to(ROOT).as_posix()
            found.update(f"{rel}:{name}" for name in written)
    return found


def test_every_piece_of_module_state_is_classified():
    now = module_state()
    new = sorted(now - set(STATE))
    assert not new, (
        "module-level state the API changes at run time, not in "
        "apps/api/tests/process_state_inventory.py. If it is a source of truth (a limit, a "
        "dedupe, 'is it running', progress a later request reads), keep it in the database "
        "instead; otherwise classify it there as cache / registry / process with one line why: "
        f"{new}")


def test_the_inventory_describes_the_code_as_it_is():
    gone = sorted(set(STATE) - module_state())
    assert not gone, f"no longer module state: take them out of the inventory: {gone}"
    missing_singletons = [k for k in SINGLETONS
                          if k.split(":")[1] not in (ROOT / k.split(":")[0]).read_text()]
    assert not missing_singletons, f"singletons that no longer exist: {missing_singletons}"


def test_every_entry_is_well_formed():
    for key, (kind, size, what, how) in {**STATE, **SINGLETONS}.items():
        assert kind in KINDS, key
        assert what.strip(), key
        if kind == "truth":
            assert size in SIZES and how.strip(), f"{key}: a truth entry needs a size and a way to the database"
        else:
            assert not size, f"{key}: only truth entries carry a size"


def test_one_worker_until_no_truth_is_left_in_memory():
    from apps.api import serve

    truth = sorted(k for k, v in {**STATE, **SINGLETONS}.items() if v[0] == "truth")
    if serve.MULTI_WORKER_READY:
        assert not truth, (
            "serve.MULTI_WORKER_READY is on, but these still keep a source of truth in one "
            f"process's memory; a second worker would disagree with the first: {truth}")
    assert truth or serve.MULTI_WORKER_READY, (
        "every source of truth has moved to the database: turn serve.MULTI_WORKER_READY on")


def test_rate_limits_and_throttles_are_never_in_memory():
    """The operator's first example, held on its own: no limiter, throttle or window may be a
    `truth` entry once moved; the ones still waiting are named here, so the list only shrinks."""
    waiting = sorted(k for k, v in {**STATE, **SINGLETONS}.items()
                     if v[0] == "truth" and any(w in (k + v[2]).lower()
                                                for w in ("limit", "throttle", "window")))
    assert set(waiting) <= LIMITS_STILL_IN_MEMORY, (
        f"a rate limit or throttle kept in memory: count it in identity_rate_limits "
        f"(identity/ratelimit.hit) instead: {sorted(set(waiting) - LIMITS_STILL_IN_MEMORY)}")
    moved = sorted(LIMITS_STILL_IN_MEMORY - set(waiting))
    assert not moved, f"moved to the database: take them off LIMITS_STILL_IN_MEMORY: {moved}"


#: Limits still counted in memory, each a BOSSAPP-1640 follow-up. Shrink only.
LIMITS_STILL_IN_MEMORY: set[str] = {
    'engine/boss_engine/multirepo/registry.py:_FILL_TRIED',
    'engine/boss_engine/services/cleared_causes.py:_last_read',
    'engine/boss_engine/services/engine_policy.py:_RECHECKED',
    'engine/boss_engine/services/environment_blockers.py:_LAST_TURN',
    'engine/boss_engine/services/improve_collector.py:INSTALL_LIMIT',
    'engine/boss_engine/services/improve_collector.py:IP_LIMIT',
    'engine/boss_engine/services/improve_collector.py:NEW_INSTALL_LIMIT',
    'engine/boss_engine/services/model_rate_limiter.py:_singleton',
    'engine/boss_engine/services/pr_merge.py:_ASKED',
}


def test_the_inventory_summary():
    """Not a check: the counts, printed with -s, for the report."""
    kinds = Counter(v[0] for v in STATE.values())
    sizes = Counter(v[1] for v in {**STATE, **SINGLETONS}.values() if v[0] == "truth")
    print(f"\nmodule state: {dict(kinds)}; truth by size: {dict(sizes)}")
