"""No route handler blocks the API's event loop with a synchronous database call (API capacity,
2026-12-09).

The API serves every request from ONE event loop. A `def` handler runs on the threadpool; an
`async def` handler runs ON the loop, so a synchronous database call inside one (`with
begin(engine)`, `engine.connect()`) stops every other request for as long as the database takes.
Under the console's burst that is exactly "reads that take 10 ms alone take seconds".

The perf re-test of 2026-12-09 suspected this; it was not the cause (every console read is a
`def` handler), and this keeps it that way:

  * a GET or HEAD handler that is `async def` must not open a database connection on the loop:
    none does today, and none may;
  * the async handlers and middleware that do so today (webhooks, SCIM, SAML, the worker poll and
    the transport middleware's shadow-mode and SAML paths) are listed below by name. A new one fails here;
    one that moves its database work to the threadpool (`run_in_threadpool`, `to_thread`)
    must be taken off the list.

Static: reads the source, imports nothing.
"""
from __future__ import annotations

import ast
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / "app"

#: A synchronous connection or transaction opened in the code itself.
_DB_CALLS = ("begin", "connect", "begin_nested")
_DB_RECEIVERS = ("engine", "_engine", "self.engine", "self._engine")

#: Async functions that open a synchronous connection ON the loop today (file: name): webhooks,
#: SCIM, SAML and the middleware's shadow-mode / SAML / voice-intent paths, never a console read
#: on an enforce install (the default). Shrink this list; never grow it.
KNOWN = {
    "main.py:lifespan",
    "main.py:_deny_missing_grant_before_mcp_hold",
    "main.py:one_effect_per_idempotency_key",
    "main.py:_identity_confirmed_replay",
    "main.py:require_transport_auth_for_v1",
    "main.py:saml_acs",
    "main.py:reliability_alert_webhook",
    "main.py:scim_create_group",
    "main.py:scim_replace_group",
    "main.py:scim_create_user",
    "main.py:scim_replace_user",
    "main.py:receive_inbound_webhook",
    "main.py:receive_bitbucket_webhook",
    "main.py:receive_gitlab_webhook",
    "main.py:receive_azure_devops_webhook",
    "main.py:receive_plane_webhook",
    "routers/agent_platform.py:receive_agent_webhook",
    "routers/local_git.py:_serve",
    "routers/monitoring.py:ingest_otlp",
    "routers/monitoring.py:ingest_remote_write",
}

_OFFLOADS = ("run_in_threadpool", "to_thread", "run_sync")


def _name(node: ast.AST) -> str:
    try:
        return ast.unparse(node)
    except Exception:  # noqa: BLE001
        return ""


def _opens_db(call: ast.Call) -> bool:
    fn = call.func
    if isinstance(fn, ast.Name):
        # begin(engine), begin() — the app's own helper; connect(engine)
        return fn.id in ("begin", "connect") and (
            not call.args or any(_name(a) in _DB_RECEIVERS for a in call.args))
    if isinstance(fn, ast.Attribute) and fn.attr in _DB_CALLS:
        return _name(fn.value) in _DB_RECEIVERS
    return False


def _blocking_calls(fn: ast.AsyncFunctionDef) -> list[int]:
    """Lines where `fn` itself (not a nested def, not an argument handed to the threadpool) opens
    a synchronous connection."""
    found: list[int] = []

    def visit(node: ast.AST) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                continue
            if isinstance(child, ast.Call):
                callee = _name(child.func).split(".")[-1]
                if callee in _OFFLOADS:
                    continue
                if _opens_db(child):
                    found.append(child.lineno)
            visit(child)
    visit(fn)
    return found


def _route_methods(fn: ast.AsyncFunctionDef) -> set[str]:
    methods: set[str] = set()
    for deco in fn.decorator_list:
        text = _name(deco)
        for verb in ("get", "head", "post", "put", "patch", "delete"):
            if f".{verb}(" in text:
                methods.add(verb.upper())
        if ".api_route(" in text:
            for verb in ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"):
                if f"'{verb}'" in text or f'"{verb}"' in text:
                    methods.add(verb)
    return methods


def _async_functions():
    for path in sorted(APP.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        rel = path.relative_to(APP).as_posix()
        for node in ast.walk(tree):
            if isinstance(node, ast.AsyncFunctionDef):
                yield rel, node


def test_no_async_get_handler_opens_a_database_connection_on_the_loop():
    offenders = []
    for rel, fn in _async_functions():
        if _route_methods(fn) & {"GET", "HEAD"} and _blocking_calls(fn):
            offenders.append(f"{rel}:{fn.name} (lines {_blocking_calls(fn)})")
    assert not offenders, (
        "an async GET handler runs on the event loop and opens a synchronous database connection "
        "there, stalling every other request: make it `def` (the threadpool runs it) or move the "
        f"database work into run_in_threadpool: {offenders}")


def test_no_new_async_function_blocks_the_loop_and_the_list_only_shrinks():
    now = {f"{rel}:{fn.name}" for rel, fn in _async_functions() if _blocking_calls(fn)}
    new = sorted(now - KNOWN)
    gone = sorted(KNOWN - now)
    assert not new, (
        "these async functions open a synchronous database connection on the API's one event loop, "
        "stopping every other request while the database answers. Make them `def`, or move the "
        f"database work into run_in_threadpool / asyncio.to_thread: {new}")
    assert not gone, f"no longer blocking the loop: take them off KNOWN in this file: {gone}"


def test_the_guard_sees_a_blocking_async_handler():
    """The detector itself: a connection opened on the loop is found; one handed to the
    threadpool, or opened in a nested def, is not."""
    tree = ast.parse(
        "@router.get('/x')\n"
        "async def bad():\n"
        "    with begin(engine) as c:\n"
        "        return c\n"
        "@router.get('/y')\n"
        "async def good():\n"
        "    def work():\n"
        "        with begin(engine) as c:\n"
        "            return c\n"
        "    return await run_in_threadpool(work)\n")
    bad, good = [n for n in tree.body if isinstance(n, ast.AsyncFunctionDef)]
    assert _route_methods(bad) == {"GET"} and _blocking_calls(bad) == [3]
    assert _blocking_calls(good) == []
