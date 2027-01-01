"""Internal service-to-service tokens: the secrets one BOSS container presents to another.

WHY A REGISTRY. BOSSAPP-1532 (35a42e529, 2026-11-29) made the bundled ``mcp-tools`` servers refuse
any caller without a credential, and the API attaches ``BOSS_MCP_TOOLS_TOKEN`` when it calls them.
No installer, upgrade or compose file ever provisioned that variable, so every install (fresh and
upgraded) showed all four built-in MCP servers as "Token rejected" and every skill as not ready.

Each token a BOSS service requires from ``.env`` is listed here once. A guard test
(scripts/tests/test_internal_service_tokens.py) holds the install paths to this list: install.sh's
rerun keeps it (restore_preserved_env.sh KEEP_PREVIOUS), reconcile_api_credentials.py mints it when
missing (fresh install, ``boss upgrade``, ``remote.sh update``), and community-compose.yml passes it
to every service named here. A token missing at run time is said by name, with the fix, in the
MCP check's error, Setup's next steps and the system doctor; never as a bare "Token rejected".

Standard library only; nothing here reads or returns a token's value.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Callable, Optional

#: The fix for any of these: both lifecycle paths mint a missing token and never rotate one.
FIX = ("Next: run `boss upgrade` (or re-run the installer, or `remote.sh update` for a remote host); "
       "it adds the missing value to .env without changing existing ones, then recreates the "
       "containers.")


def _mcp_tools_required() -> bool:
    from .mcp_auth import mcp_tools_auth_required

    return mcp_tools_auth_required()


@dataclass(frozen=True)
class InternalToken:
    #: The variable in .env (what reconcile_api_credentials.py mints).
    env: str
    #: Compose services that must receive it, and the variable name each reads it as.
    services: tuple[tuple[str, str], ...]
    #: The services in THIS registry that present it (callers); they check it at run time.
    callers: tuple[str, ...]
    purpose: str
    #: When the token is required at all; None means always.
    required: Optional[Callable[[], bool]] = None

    def is_required(self) -> bool:
        return True if self.required is None else bool(self.required())


INTERNAL_TOKENS: tuple[InternalToken, ...] = (
    InternalToken(
        env="BOSS_MCP_TOOLS_TOKEN",
        services=(("api", "BOSS_MCP_TOOLS_TOKEN"), ("worker", "BOSS_MCP_TOOLS_TOKEN"),
                  ("mcp-tools", "BOSS_MCP_TOOLS_TOKEN")),
        callers=("api", "worker"),
        purpose="BOSS's sign-in to its built-in MCP servers (mcp-tools)",
        required=_mcp_tools_required,
    ),
    InternalToken(
        env="BOSS_KG_MCP_HTTP_TOKEN",
        services=(("kg-mcp", "BOSS_MCP_HTTP_TOKEN"),),
        callers=(),
        purpose="the knowledge-graph MCP server's transport token (kg-mcp refuses to start without it)",
    ),
)

BY_ENV = {t.env: t for t in INTERNAL_TOKENS}


def is_set(env: str) -> bool:
    from ..secret_env import get as _secret

    return bool(_secret(env))


def missing(role: str = "") -> list[InternalToken]:
    """Required tokens this process should hold and does not. ``role`` narrows to tokens a
    given compose service presents (``api``/``worker``); empty means any token this process
    presents as a caller, which is what the API and the worker check."""
    out = []
    for token in INTERNAL_TOKENS:
        if not token.callers:
            continue
        if role and role not in token.callers:
            continue
        if token.is_required() and not is_set(token.env):
            out.append(token)
    return out


def missing_message(env: str) -> str:
    """One sentence naming the variable, what it is for, and the fix. Never the value."""
    token = BY_ENV.get(env)
    purpose = f" ({token.purpose})" if token else ""
    return f"{env} is not set on this install{purpose}. {FIX}"
