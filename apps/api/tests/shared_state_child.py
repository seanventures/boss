"""A stand-in API worker process for the shared-state tests (BOSSAPP-1641).

Spawned (never forked): a fresh interpreter with its own memory, on the test's own database
(it inherits DATABASE_URL, already confined to the run's schema by conftest). It waits for the
start signal with its siblings, runs ONE of the calls below, and hands back what it returned.
"""
from __future__ import annotations

from typing import Any


def _call(name: str, args: tuple) -> Any:
    from boss_engine import shared_state

    if name == "turn":
        return shared_state.turn(*args)
    if name == "take_slot":
        key, limit, times = args
        return [shared_state.take_slot(key, limit, ttl=600) for _ in range(times)]
    if name == "cool":
        shared_state.Cooldown(*args).start()
        return True
    if name == "cooling":
        return shared_state.Cooldown(*args).cooling()
    if name == "first_press":
        from boss_engine.services.setup_actions import first_press
        return first_press(*args)
    if name == "claim_ask":
        import time

        from boss_engine.services import pr_merge
        return pr_merge._claim_ask(tuple(args), time.monotonic())  # noqa: SLF001
    if name == "collector_ip":
        from boss_engine.services import improve_collector
        key, times = args
        return [improve_collector.IP_LIMIT.allow(key) for _ in range(times)]
    if name == "hygiene_due":
        from boss_engine.identity import hygiene
        return hygiene.due(*args)
    if name == "remember_shared":
        from boss_engine.services import code_agent
        code_agent._remember_shared(*args)  # noqa: SLF001
        return True
    if name == "shared_for":
        from boss_engine.services import code_agent
        return code_agent._shared_for(*args)[0]  # noqa: SLF001
    if name == "simulate":
        from boss_engine.services.branch_protection_gate import store_simulated_checklist
        owner, repo, branch = args
        return store_simulated_checklist(owner=owner, repo=repo, branch=branch,
                                         checks={"protected": True})["id"]
    if name == "simulated":
        from boss_engine.services.branch_protection_gate import get_simulated
        got = get_simulated(*args)
        return got["id"] if got else None
    if name == "draft_open":
        from boss_engine.services.named_draft import open_named_draft, press_for
        project, app, url, commits, draft = args
        return open_named_draft(press_for(project, app, url, commits), draft).as_dict()
    if name == "draft_chat":
        from boss_engine.services.named_draft import peek_press, post_draft_chat
        project, app, draft, line = args
        return post_draft_chat(peek_press(project, app), draft, line).as_dict()
    if name == "probe_take":
        from boss_engine.services.mcp_registry import take_remembered_probe
        return take_remembered_probe(*args)
    if name == "probe_keep":
        from boss_engine.services.mcp_registry import remember_probe
        project, url, found = args
        remember_probe(project, url, None, found)
        return True
    if name == "mutate_append":
        key, item = args
        return shared_state.mutate(key, lambda cur: [*(cur or []), item])
    raise ValueError(f"no call {name}")


def run(name: str, args: tuple, start: Any, out: Any) -> None:
    try:
        from boss_engine.db import get_engine

        get_engine()             # connect before the start signal, so the calls race for real
        start.wait(120)
        out.put(("ok", _call(name, args)))
    except BaseException as error:  # noqa: BLE001 — the test reads it
        out.put(("error", f"{type(error).__name__}: {error}"))
