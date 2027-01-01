"""CONNECT CLAUDE: PASTE YOUR TOKEN (Setup › Models).

A first-time user (a student at a workshop, say) is often handed a Claude subscription token
that somebody else made with `claude setup-token`. Setup's Sign in runs that same command on the
BOSS server, which needs the subscriber at the keyboard; this is the door for a token minted
elsewhere. It is not the retired import, which stored the value before proving anything and so
could overwrite a working login with a bad paste. Here the order is:

  1. SHAPE. A setup token is a long `sk-ant-oat…` value. An API key (`sk-ant-api…`) or anything
     else is refused with a verdict word, never an echo, a length or any part of the value.
  2. A CHEAP AUTH CHECK. One GET of the provider's model list with the token as the bearer —
     no model turn, no tokens spent. 401 means expired or revoked: nothing is stored and the
     previous credential is untouched. No answer (offline, a proxy) stores the token as
     "not checked"; Setup's Check then proves it with the usual governed turn.
  3. THE VAULT. `claude_credential.store_long_lived_token` puts the value in the install's
     secret store under CLAUDE_CODE_OAUTH_TOKEN — the same name the server-side Sign in writes,
     so every reader (the coding agent, sandboxes, the guest VM lane, research, the chat
     adapter) passes it to `claude` as CLAUDE_CODE_OAUTH_TOKEN exactly as it does today. The
     database keeps a secret reference only, with origin `pasted_setup_token`.
  4. THE SOURCE. The Claude Code subscription source is recorded connected and, on a passed
     check, working — so Setup, `connected_basics` and workflow readiness count it as a model.

Stateless: everything lives in Postgres and the secret store; nothing is held in this process.
"""
from __future__ import annotations

import re
from typing import Any, Callable, Optional

from sqlalchemy import text

from .claude_credential import (
    ORIGIN_PASTED_TOKEN, SUBSCRIPTION_SOURCE_ID, TOKEN_NAME, forget_subscription_login,
    long_lived_token_info, store_long_lived_token,
)

PROVIDER = "claude_code"
#: What Setup's one field is called, everywhere it is named.
LABEL = "Connect Claude: paste your token"

#: A Claude subscription token `claude setup-token` prints: the allowed character set and a
#: length bound (the real ones are ~108 characters; 512 leaves room and stops a pasted file).
MAX_TOKEN_LENGTH = 512
_SETUP_TOKEN = re.compile(r"^(sk-ant-oat[0-9]{2}-)([A-Za-z0-9_\-]{40,490})$")
#: An Anthropic API key: a real credential, but metered, and connected under API key instead.
_API_KEY = re.compile(r"^sk-ant-api[0-9]{2}-")

VERDICT_OK = "ok"
VERDICT_EMPTY = "empty"
VERDICT_API_KEY = "api_key"
VERDICT_NOT_A_TOKEN = "not_a_token"

CHECK_VALID = "valid"
CHECK_REJECTED = "rejected"
CHECK_UNVERIFIED = "unverified"

STATE_ABSENT = "absent"
STATE_WORKING = "working"
STATE_NOT_CHECKED = "not_checked"
STATE_EXPIRED = "expired"

_UPSTREAM = "https://api.anthropic.com"
#: What the Claude CLI itself sends with a subscription token.
_OAUTH_BETA = "oauth-2025-04-20"


class PasteRefused(Exception):
    """A paste BOSS did not store: {state, headline, fix}, never any part of the value."""

    def __init__(self, status: int, state: str, headline: str, fix: str):
        super().__init__(headline)
        self.status = status
        self.detail = {"state": state, "headline": headline, "fix": fix}


def shape_verdict(value: Any) -> str:
    """ok | empty | api_key | not_a_token. Presence and shape only."""
    token = value.strip() if isinstance(value, str) else ""
    if not token:
        return VERDICT_EMPTY
    if len(token) > MAX_TOKEN_LENGTH:
        return VERDICT_NOT_A_TOKEN
    if _API_KEY.match(token):
        return VERDICT_API_KEY
    if _SETUP_TOKEN.fullmatch(token):
        return VERDICT_OK
    return VERDICT_NOT_A_TOKEN


def normalize_token(value: Any) -> str:
    """THE BOUNDARY: the pasted value, validated and rebuilt from the allowed pattern, or a
    PasteRefused. Nothing past this function ever sees the raw request value: the token that
    goes deeper is assembled from the pattern's own groups (prefix and body), so it holds only
    the allowed characters and is within the length bound."""
    verdict = shape_verdict(value)
    if verdict != VERDICT_OK:
        raise _refuse_shape(verdict)
    found = _SETUP_TOKEN.fullmatch(value.strip())
    if found is None:  # unreachable: shape_verdict said ok
        raise _refuse_shape(VERDICT_NOT_A_TOKEN)
    prefix, body = found.group(1), found.group(2)
    return "".join(ch for ch in prefix + body if ch in _TOKEN_CHARS)


_TOKEN_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-")


def _base_url() -> str:
    """The install's Anthropic gateway when it set one (model_proxy.CLAUDE_SUBSCRIPTION follows
    the same variable), else the provider."""
    import os

    return (os.environ.get("ANTHROPIC_BASE_URL") or _UPSTREAM).rstrip("/")


def auth_check(token: str, *, http: Optional[Callable[..., Any]] = None) -> dict[str, Any]:
    """{verdict: valid | rejected | unverified, status}: is this token accepted at all?

    One GET of the model list. It reads the account's models and runs nothing, so it costs no
    tokens and needs no budget. The answer carries the HTTP status only, never a body (a body
    could quote a header back)."""
    from . import setup_checks

    send = http or setup_checks.model_http
    answer = send("GET", f"{_base_url()}/v1/models", headers={
        "authorization": f"Bearer {token.strip()}",
        "anthropic-version": "2023-06-01",
        "anthropic-beta": _OAUTH_BETA,
    }, timeout=10.0)
    status = int(getattr(answer, "status", 0) or 0)
    if 200 <= status < 300 or status == 429:
        # 429: the token authenticated; the account is only busy.
        return {"verdict": CHECK_VALID, "status": status}
    if status == 401:
        return {"verdict": CHECK_REJECTED, "status": status}
    if status == 403:
        body = getattr(answer, "body", None)
        kind = (body.get("error") or {}).get("type") if isinstance(body, dict) else None
        # A permission error names an account that authenticated; anything else is a refusal.
        return {"verdict": CHECK_VALID if kind == "permission_error" else CHECK_REJECTED,
                "status": status}
    return {"verdict": CHECK_UNVERIFIED, "status": status}


def _refuse_shape(verdict: str) -> PasteRefused:
    if verdict == VERDICT_EMPTY:
        return PasteRefused(422, "failed", "Paste your token",
                            "The field is empty. Paste the token you were given. Nothing was stored.")
    if verdict == VERDICT_API_KEY:
        return PasteRefused(422, "failed", "That is an API key",
                            "An Anthropic API key starts with sk-ant-api. Add it under Add model › "
                            "API key › Anthropic instead. Nothing was stored.")
    return PasteRefused(422, "failed", "Not a Claude token",
                        "A Claude token from `claude setup-token` is one long value starting "
                        "with sk-ant-oat. Copy the whole value and paste it again. Nothing was "
                        "stored.")


#: A project id as BOSS makes them; anything else is never looked up.
_PROJECT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:\-]{0,127}")


def known_project_id(connection: Any, value: Any) -> Optional[str]:
    """The id of the project `value` names, AS THE DATABASE HOLDS IT, or None. The request's
    string is held to the id shape and used only as a lookup key; callers carry the returned
    id, so no request value reaches a secret key, a store path or a log."""
    if not isinstance(value, str) or not _PROJECT_ID.fullmatch(value.strip()):
        return None
    row = connection.execute(text("SELECT id FROM projects WHERE id = :p"),
                             {"p": value.strip()}).first()
    return str(row[0]) if row else None


def _mark_source(connection: Any, settings: Any, project_id: str, *, actor: str,
                 checked: dict[str, Any]) -> None:
    """The Claude Code subscription source, connected (the same record Connect writes), and
    its check: working on a passed auth check, not checked when nothing answered."""
    from .core import emit_event
    from .entitlements import WORKSPACE_OPERATOR_ID, EntitlementBrokerService
    from .setup_actions import _record_model_check
    from .setup_checks import iso, now_utc

    EntitlementBrokerService(settings).upsert_source(connection, {
        "project_id": project_id, "provider": "anthropic", "source_id": SUBSCRIPTION_SOURCE_ID,
        "source_kind": "official_cli", "entitlement_kind": "subscription",
        "owner_type": "workspace_operator", "owner_id": WORKSPACE_OPERATOR_ID,
        "multi_tenant_allowed": False, "auth_method": "official_cli_oauth",
        "connection_status": "connected", "connection_ref": "claude:setup-token",
        "cost_mode": "subscription", "runtime_supported": True,
        "observed_capacity": {"credential_present": True},
        "notes": "Claude subscription token pasted in Setup (claude setup-token).",
    }, actor=actor)
    if checked["verdict"] == CHECK_VALID:
        _record_model_check(connection, project_id, SUBSCRIPTION_SOURCE_ID,
                            {"ok": True, "state": "working", "checked_at": iso(now_utc()),
                             "latency_ms": checked.get("latency_ms")}, actor, settings)
    emit_event(connection, project_id, "entitlement.subscription_token_pasted", actor,
               "entitlement_source", SUBSCRIPTION_SOURCE_ID,
               {"provider": PROVIDER, "check": checked["verdict"],
                "status": checked.get("status")})


def connect(connection: Any, settings: Any, project_id: str, token: str, *, actor: str,
            http: Optional[Callable[..., Any]] = None) -> dict[str, Any]:
    """Check the pasted token, then store it in the vault and record the source. Metadata only
    comes back; a refusal raises PasteRefused before anything is written."""
    import time

    token = normalize_token(token)
    try:
        from ..identity.redaction import register_secrets

        register_secrets([token])
    except Exception:  # noqa: BLE001 — redaction never blocks a connect
        pass
    started = time.monotonic()
    checked = auth_check(token, http=http)
    checked["latency_ms"] = int((time.monotonic() - started) * 1000)
    if checked["verdict"] == CHECK_REJECTED:
        raise PasteRefused(409, "login_expired", "Token expired or revoked",
                           "Claude refused this token: it has expired or been revoked. Ask for "
                           "a new one (`claude setup-token`) and paste it. Nothing was stored; "
                           "any token BOSS already had is unchanged.")
    from .setup_service import SetupError

    try:
        stored = store_long_lived_token(connection, settings, project_id, token, actor=actor,
                                        origin=ORIGIN_PASTED_TOKEN)
    except SetupError as exc:
        # BOSS's own words (e.g. a database store whose key lives in the database).
        raise PasteRefused(409, "failed", "Token not stored", str(exc)) from None
    _mark_source(connection, settings, project_id, actor=actor, checked=checked)
    return {"ok": True, "check": checked["verdict"], "expires_at": stored.get("expires_at"),
            "backend": stored.get("backend")}


def remove(connection: Any, settings: Any, project_id: str, *, actor: str) -> int:
    """Forget the stored token everywhere it is stored, and mark the source revoked (the same
    as Disconnect). Returns how many references were revoked."""
    from .core import emit_event

    revoked = forget_subscription_login(connection, settings, project_id, actor=actor)
    connection.execute(text(
        "UPDATE entitlement_sources SET connection_status = 'revoked', updated_at = now() "
        "WHERE project_id = :p AND source_id = :s"),
        {"p": project_id, "s": SUBSCRIPTION_SOURCE_ID})
    emit_event(connection, project_id, "entitlement.subscription_token_removed", actor,
               "entitlement_source", SUBSCRIPTION_SOURCE_ID,
               {"provider": PROVIDER, "references_revoked": revoked})
    return revoked


def _obj(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value:
        import json

        try:
            loaded = json.loads(value)
        except ValueError:
            return {}
        return loaded if isinstance(loaded, dict) else {}
    return {}


def status(connection: Any, project_id: str) -> dict[str, Any]:
    """What Setup's Connect Claude field shows. Reads references and the source row, never
    the value: {state, label, origin, expires_at, checked_at, fix}."""
    from datetime import datetime, timezone

    out: dict[str, Any] = {"label": LABEL, "permission": "model_provider:manage",
                           "state": STATE_ABSENT, "origin": None, "expires_at": None,
                           "checked_at": None, "fix": None}
    info = long_lived_token_info(connection, project_id)
    if info is None:
        return out
    out.update(origin=info.get("origin"), expires_at=info.get("expires_at"))
    try:
        from .org_models import home_for

        with connection.begin_nested():
            home = home_for(connection, project_id) or project_id
            row = connection.execute(text(
                "SELECT connection_status, connection_metadata, observed_capacity "
                "FROM entitlement_sources WHERE project_id IN (:p, :h) AND source_id = :s "
                "ORDER BY (project_id = :p) DESC LIMIT 1"),
                {"p": project_id, "h": home, "s": SUBSCRIPTION_SOURCE_ID}).mappings().first()
    except Exception:  # noqa: BLE001 — unknown is "not checked"
        row = None
    last = _obj(_obj(row["connection_metadata"]).get("last_check")) if row else {}
    capacity = _obj(row["observed_capacity"]) if row else {}
    out["checked_at"] = last.get("at")
    expires = None
    try:
        expires = datetime.fromisoformat(str(info.get("expires_at") or ""))
    except ValueError:
        pass
    if (capacity.get("credential_state") == "rejected"
            or str(last.get("state") or "") in ("login_expired", "key_rejected")
            or (expires is not None and expires <= datetime.now(timezone.utc))
            or (row is not None and row["connection_status"] == "revoked")):
        out["state"] = STATE_EXPIRED
        out["fix"] = "Expired or revoked. Paste a new one."
    elif last.get("ok") and last.get("state") == "working":
        out["state"] = STATE_WORKING
    else:
        out["state"] = STATE_NOT_CHECKED
        out["fix"] = "Not checked yet. Press Check to prove it with one test turn."
    return out


__all__ = ["LABEL", "PasteRefused", "auth_check", "connect", "normalize_token", "remove",
           "shape_verdict",
           "status", "TOKEN_NAME"]
