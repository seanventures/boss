"""Which engine and model Vigil's agents run on (BUILD decision 8).

The validator and the root-cause agent each name an ``engine`` and a ``model`` in Vigil settings,
set apart from BOSS's global routing: a customer that runs Codex picks ``codex`` and one of the
models Codex lists, and Vigil uses exactly that for root cause.

An engine is a harness BOSS can drive (``services.harness_registry``: ``claude_code``, ``codex``,
``gemini_cli``, the provider lanes, a ``remote:<profile>``). A model is checked against what that
engine lists for the signed-in account (``services.cli_harness.offered_models``, the same list the
Setup model pickers show), and a model another engine lists but this one does not (``opus`` on
``codex``) is refused (``project_settings.model_is_compatible_with_harness``). When the engine
cannot list its models (its CLI is not installed here, or it has no catalogue command) the name
is accepted and marked ``unverified``: it is checked again when the agent runs.

Nothing here calls a model.
"""
from __future__ import annotations

import contextvars as _cv

from typing import Any, Callable, Mapping, Optional, Sequence

ROLES = ("validator", "root_cause")


def _registered(engine: str) -> bool:
    from ..services.harness_registry import is_registered_harness

    return is_registered_harness(engine)


def _offered(engine: str) -> tuple[str, ...]:
    from ..services.cli_harness import offered_models
    from ..services.harness_registry import resolve_name

    return tuple(offered_models(resolve_name(engine)))


def _compatible(model: str, engine: str) -> bool:
    from ..services.harness_registry import resolve_name
    from ..services.project_settings import model_is_compatible_with_harness

    return model_is_compatible_with_harness(model, resolve_name(engine))


def check(engine: str, model: str, *, registered: Optional[Callable[[str], bool]] = None,
          offered: Optional[Callable[[str], Sequence[str]]] = None,
          compatible: Optional[Callable[[str, str], bool]] = None) -> dict[str, Any]:
    """{ok, engine, model, verified, problems, offered} for one engine and model."""
    registered = registered or _registered
    offered = offered or _offered
    compatible = compatible or _compatible
    engine = str(engine or "").strip().lower()
    model = str(model or "").strip()
    problems: list[str] = []
    listed: tuple[str, ...] = ()
    if not engine:
        problems.append("name an engine")
    elif not registered(engine):
        problems.append(f"{engine!r} is not an engine this install can run (see "
                        "GET /v1/vigil/engines)")
    else:
        try:
            listed = tuple(offered(engine))
        except Exception:  # noqa: BLE001 — a listing that fails is an unverified model, not a refusal
            listed = ()
        if model:
            if listed and model.lower() not in {m.lower() for m in listed}:
                problems.append(f"{engine} lists {', '.join(listed[:12])}"
                                f"{'…' if len(listed) > 12 else ''}; {model!r} is not one of them")
            elif not listed and not compatible(model, engine):
                problems.append(f"{model!r} is another engine's model; {engine} cannot run it")
    return {"ok": not problems, "engine": engine, "model": model,
            "verified": bool(model and listed and not problems), "offered": list(listed),
            "problems": problems}


def problems_in(settings: Mapping[str, Any], **kw: Any) -> list[str]:
    """Every engine/model problem in a (partial or whole) settings dict, as ``role.field: why``."""
    out: list[str] = []
    for role in ROLES:
        cfg = settings.get(role) if isinstance(settings, Mapping) else None
        if not isinstance(cfg, Mapping) or ("engine" not in cfg and "model" not in cfg):
            continue
        engine = cfg.get("engine")
        if engine is None:
            continue
        got = check(str(engine), str(cfg.get("model") or ""), **kw)
        out += [f"{role}: {p}" for p in got["problems"]]
    return out


def catalogue(*, names: Optional[Sequence[str]] = None, connection: Any = None,
              app_settings: Any = None, project_id: str = "") -> list[dict[str, Any]]:
    """The engines a person can pick for Vigil's agents, each with the models it lists and
    whether it is READY here (acceptance D-13): connected for the Operations project (a
    subscription, a stored key, or the install's own credential — setup_service.
    connected_engines), or its CLI lists models for a signed-in account. ``verified`` is the
    harness registry's own flag (BOSS has verified the harness), not readiness."""
    from ..services.harness_registry import available_harnesses, resolve_name

    connected: dict[str, Any] = {}
    if connection is not None and project_id:
        try:
            from ..services.setup_service import connected_engines

            with connection.begin_nested():
                connected = dict(connected_engines(connection, app_settings, project_id))
        except Exception:  # noqa: BLE001 — readiness unknown is not "not set up"
            connected = {}
    rows = []
    for h in available_harnesses():
        if names is not None and h["name"] not in names:
            continue
        try:
            models = list(_offered(h["name"]))
        except Exception:  # noqa: BLE001
            models = []
        name = h["name"]
        why = connected.get(name) or connected.get(resolve_name(name))
        ready = bool(why) or bool(models) or name in NO_MODEL_ENGINES
        rows.append({"engine": name, "kind": h["kind"], "verified": h["verified"],
                     "ready": ready,
                     "ready_why": (str((why or {}).get("why") or "connected") if why else
                                   "its CLI lists models for the signed-in account" if models
                                   else "not connected or signed in on this install"),
                     "description": h["description"], "models": models,
                     "models_listed": bool(models)})
    return rows


# ── tests never reach a real model ──────────────────────────────────────────────────────────

#: Engines that never call a model (the scripted conformance engine).
NO_MODEL_ENGINES = frozenset({"scripted"})
#: Set to 1 to let a test run a Vigil agent on a real engine on purpose (a paid, manual check).
REAL_ENGINE_OPT_IN = "BOSS_VIGIL_TESTS_REAL_ENGINE"


class RealEngineInTests(RuntimeError):
    """A Vigil agent step under pytest resolved to an engine that calls a real model."""


def agent_engine(role: str, settings: Any) -> tuple[str, str]:
    """The (engine, model) a Vigil agent step runs on, from Vigil settings (``validator`` or
    ``root_cause``). Under pytest an engine that calls a real model is refused, unless
    BOSS_VIGIL_TESTS_REAL_ENGINE=1: a test pins the scripted conformance engine instead. Every
    agent step (S5's validator and root-cause agents) resolves its engine here."""
    import os

    if role not in ROLES:
        raise ValueError(f"no Vigil agent role {role!r} (known: {', '.join(ROLES)})")
    cfg = getattr(settings, role)
    engine = str(cfg.engine or "").strip().lower()
    model = str(cfg.model or "")
    refuse_real_in_tests(engine, role)
    return engine, model


def _in_tests() -> bool:
    import os
    import sys

    return bool(os.environ.get("PYTEST_CURRENT_TEST")) or "pytest" in sys.modules


def refuse_real_in_tests(engine: str, role: str = "agent") -> None:
    """Under pytest, any engine but the scripted conformance engine is refused — a CLI (Claude
    Code, Codex, Gemini ...), an HTTP SDK provider (OpenAI, Anthropic API, Azure, Bedrock ...),
    a local model — whatever keys the environment holds, unless REAL_ENGINE_OPT_IN=1."""
    import os

    engine = str(engine or "").strip().lower()
    if _in_tests() and engine not in NO_MODEL_ENGINES \
            and os.environ.get(REAL_ENGINE_OPT_IN) != "1":
        raise RealEngineInTests(
            f"Vigil's {role} agent would run on {engine!r} (a real model) inside a test. Pin "
            f"the scripted conformance engine ({role}.engine = scripted, "
            f"BOSS_SCRIPTED_ENGINE=1), or set {REAL_ENGINE_OPT_IN}=1 to call a real model on "
            "purpose.")


#: Set while a Vigil agent runs (vigil.agents.run_agent): the harness boundary
#: (model_routing.adapter_for) then refuses, under pytest, to build any real engine's adapter —
#: including one a failover would move the run to.
IN_VIGIL_AGENT: _cv.ContextVar = _cv.ContextVar("vigil_agent_role", default=None)


def check_adapter(engine: str) -> None:
    """model_routing.adapter_for's guard: inside a Vigil agent run under pytest, only the
    scripted engine is built."""
    role = IN_VIGIL_AGENT.get()
    if role:
        refuse_real_in_tests(engine, role)
