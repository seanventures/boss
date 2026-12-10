"""A stand-in API worker process for the multi-process tests (BOSSAPP-1643).

Spawned (never forked) by multiprocessing: a fresh interpreter on the test's own database (it
inherits DATABASE_URL, already confined to the run's schema by conftest), with its own pid and so
its own api_processes id. It does only what a real worker process does for the job under test,
then answers commands from the test until it is told to stop or killed.
"""
from __future__ import annotations

import time
from typing import Any


def _engine() -> Any:
    from boss_engine.db import get_engine

    return get_engine()


def worker(commands: Any, answers: Any) -> None:
    """Beat like an API process, then run each command the test sends:
      ("id",)                              -> this process's api_processes id
      ("holds", family, ttl)               -> api_processes.holds(...)
      ("own_tree", handle)                 -> open an owned process_group row as this process
      ("own_dir", path)                    -> claim a directory as this process
      ("stamp_deploy", deployment_run_id)  -> record this process as the deploy's executor
      ("call", "module:function", *args)   -> import and call it here with (engine, *args):
                                              a test's own step in a real sibling process
      ("call", "module:function", *args)   -> import and call it here with (engine, *args):
                                              a test's own step in a real sibling process
      ("stop",)                            -> forget this process and exit
    """
    from boss_engine.services import api_processes, owned_process
    from boss_engine.services.resource_ledger import DbLedger, claim_dir

    engine = _engine()
    api_processes.start(engine, interval=3600.0)   # one beat; the tests age it themselves
    owned_process.set_ledger(DbLedger(engine))
    while True:
        cmd = commands.get()
        try:
            if cmd[0] == "id":
                answers.put(api_processes.current_id())
            elif cmd[0] == "holds":
                answers.put(api_processes.holds(engine, cmd[1], ttl_seconds=cmd[2]))
            elif cmd[0] == "own_tree":
                answers.put(owned_process.ledger().open(
                    owner=owned_process.Owner(kind="code_run", id="crun_child"),
                    resource_kind="process_group", handle=cmd[1]))
            elif cmd[0] == "own_dir":
                claim_dir(cmd[1])
                answers.put(True)
            elif cmd[0] == "stamp_deploy":
                from sqlalchemy import text

                with engine.begin() as c:
                    c.execute(text("UPDATE deployment_runs SET executor_process = :p WHERE id = :i"),
                              {"p": api_processes.current_id(), "i": cmd[1]})
                answers.put(True)
            elif cmd[0] == "call":
                import importlib

                module, _, name = str(cmd[1]).partition(":")
                answers.put(getattr(importlib.import_module(module), name)(engine, *cmd[2:]))
            elif cmd[0] == "call":
                import importlib

                module, _, name = str(cmd[1]).partition(":")
                answers.put(getattr(importlib.import_module(module), name)(engine, *cmd[2:]))
            elif cmd[0] == "stop":
                api_processes.forget(engine)
                answers.put(True)
                return
        except Exception as error:  # noqa: BLE001 — the test reads it
            answers.put(f"error: {type(error).__name__}: {error}")
        time.sleep(0)
