"""The hourly control-plane-only keep-alive: catch a dying model subscription login within the
hour instead of a person noticing the Models screen said "Working" long after it stopped being
true ([L:kgn_2b552c5e148b444f825c] — a dead Codex login showed green on Setup until a build hit
a 401 with no warning).

For each connected subscription source this does a no-cost authenticated call (never an
inference call), refreshes the login first when it is near expiry, records the result on the
source, and raises exactly one ask when a login that was working just stopped.
"""
from __future__ import annotations

import logging
import shutil
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import text

from . import codex_login, core, model_failures, subscription_sign_in

_log = logging.getLogger("boss.subscription_keepalive")

#: Each occurrence gets its own card — a card raised for an earlier rejection that recovered and
#: died again is a NEW ask, not a repeat of the one still sitting unanswered. The timestamp (not
#: just the provider) is what keeps `core.create_blocking_decision`'s own same-question merge
#: from folding a fresh occurrence into a stale pending one.
_CARD_QUESTION = "The {provider} subscription login stopped working at {at} — sign in again?"
#: What the card asks a person to do (decision_words.card_problems: a recommended answer).
CARD_ACTION = "sign_in_to_subscription_again"


def _ping_codex(binary: Optional[str], spec: Any) -> tuple[bool, str]:
    """The no-cost authenticated call Codex's CLI makes to list the account's models."""
    from .cli_harness import _run_probe

    if not binary:
        return False, "codex CLI is not installed"
    exclude_env = getattr(spec, "env_exclude", ()) if spec is not None else ()
    code, output = _run_probe(binary, ("debug", "models"), timeout=20, exclude_env=exclude_env)
    return code == 0, output


def _ping_claude_code(binary: Optional[str], spec: Any) -> tuple[bool, str]:
    """BOSSAPP-777: check `claude auth status` — when CLI auth reports `loggedIn: false`,
    return (False, output) immediately so status goes red and the operator is told once."""
    import json
    from .cli_harness import _run_probe

    if not binary:
        return False, "claude CLI is not installed"
    args = getattr(spec, "auth_check_args", ("auth", "status")) if spec is not None else ("auth", "status")
    exclude_env = getattr(spec, "env_exclude", ()) if spec is not None else ()
    code, output = _run_probe(binary, args, timeout=20, exclude_env=exclude_env)
    try:
        parsed = json.loads(output or "")
    except (TypeError, ValueError):
        parsed = None
    if isinstance(parsed, dict) and parsed.get("loggedIn") is False:
        return False, output or '{"loggedIn": false}'
    if code == 0 and isinstance(parsed, dict) and parsed.get("loggedIn") is True:
        return True, output
    return False, output or ""


#: provider name (subscription_sign_in.LOGINS key) -> the name of the no-cost ping for it, looked
#: up dynamically (by name, not by binding the function object) so tests can monkeypatch it.
_PING_FUNCS = {"codex": "_ping_codex", "claude_code": "_ping_claude_code"}


def _connection_status(conn, project_id: str, source_id: str) -> Optional[str]:
    row = conn.execute(text(
        "SELECT connection_status FROM entitlement_sources"
        " WHERE project_id = :p AND source_id = :s"),
        {"p": project_id, "s": source_id}).fetchone()
    return row[0] if row else None


def _credential_state(conn, project_id: str, source_id: str) -> Optional[str]:
    import json

    dialect = getattr(getattr(conn, "dialect", None), "name", "")
    if dialect == "postgresql":
        row = conn.execute(text(
            "SELECT observed_capacity->>'credential_state' FROM entitlement_sources"
            " WHERE project_id = :p AND source_id = :s"),
            {"p": project_id, "s": source_id}).fetchone()
        return row[0] if row else None
    raw = conn.execute(text(
        "SELECT observed_capacity FROM entitlement_sources"
        " WHERE project_id = :p AND source_id = :s"),
        {"p": project_id, "s": source_id}).scalar()
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = {}
    return raw.get("credential_state") if isinstance(raw, dict) else None


def _raise_login_card(conn, project_id: str, source_id: str, provider: str) -> None:
    # The moment it stopped keeps a later rejection (after a recovery) its own card.
    question = _CARD_QUESTION.format(provider=model_failures.provider_name(provider),
                                     at=datetime.now(timezone.utc).isoformat())
    core.create_blocking_decision(
        conn, project_id, None, question,
        {"action": CARD_ACTION, "source_id": source_id,
         "recommended": "Sign in again in Setup; agent turns on this "
                        "subscription wait until you do.",
         "why_a_person": "Only the account's owner can sign in to it."},
        {},
        reason=f"the hourly keep-alive got a rejected login from {provider} source {source_id}",
        risk_tier=2,
    )


def _mark_signed_out_on_source(conn, project_id: str, source_id: str, detail: str = "Not signed in.") -> None:
    """Update both observed_capacity and connection_metadata.last_check so EVERY surface
    immediately reflects red / signed-out (`login_expired`, never `working`)."""
    import json

    dialect = getattr(getattr(conn, "dialect", None), "name", "")
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    if dialect == "postgresql":
        model_failures.mark_login(conn, project_id, source_id, rejected=True)
    else:
        raw_cap = conn.execute(
            text("SELECT observed_capacity FROM entitlement_sources "
                 "WHERE project_id = :p AND source_id = :s"),
            {"p": project_id, "s": source_id},
        ).scalar()
        if isinstance(raw_cap, str):
            try:
                cap = json.loads(raw_cap)
            except ValueError:
                cap = {}
        elif isinstance(raw_cap, dict):
            cap = dict(raw_cap)
        else:
            cap = {}
        cap["credential_state"] = "rejected"
        cap["credential_checked_at"] = now_iso
        conn.execute(
            text("UPDATE entitlement_sources SET observed_capacity = :c, updated_at = :now "
                 "WHERE project_id = :p AND source_id = :s"),
            {"c": json.dumps(cap), "now": now, "p": project_id, "s": source_id},
        )
    last_check = {"ok": False, "state": "login_expired", "at": now_iso, "detail": detail[:240]}
    row = conn.execute(
        text("SELECT connection_metadata FROM entitlement_sources "
             "WHERE project_id = :p AND source_id = :s"),
        {"p": project_id, "s": source_id},
    ).scalar()
    if isinstance(row, str):
        try:
            meta = json.loads(row)
        except ValueError:
            meta = {}
    elif isinstance(row, dict):
        meta = dict(row)
    else:
        meta = {}
    meta["last_check"] = last_check
    meta.pop("reproof", None)
    cast = "CAST(:m AS JSONB)" if dialect == "postgresql" else ":m"
    conn.execute(
        text(f"UPDATE entitlement_sources SET connection_metadata = {cast}, updated_at = :now "
             "WHERE project_id = :p AND source_id = :s"),
        {"m": json.dumps(meta), "now": now, "p": project_id, "s": source_id},
    )


def _cli_reports_signed_out(output: str) -> bool:
    import json

    try:
        parsed = json.loads(output or "")
        if isinstance(parsed, dict) and parsed.get("loggedIn") is False:
            return True
    except (TypeError, ValueError):
        pass
    return model_failures.is_login_rejected(output)


def record_cli_sign_out_check(
    conn,
    *,
    project_id: str,
    source_id: str,
    provider: str,
    output: str,
) -> dict[str, Any]:
    """BOSSAPP-777: evaluate one CLI auth status check output (`{"loggedIn": false}` etc.).

    When signed out:
      - immediately marks the source red (`login_expired` / `credential_state = 'rejected'`,
        never `"Working"`) within one check;
      - triggers a SINGLE immediate operator escalation (idempotent while already signed out).
    """
    from . import soak_mode

    if soak_mode.paused("subscription_keepalive.record_cli_sign_out_check"):
        return {"signed_out": False, "escalated": False, "status": "soak_mode"}
    if _connection_status(conn, project_id, source_id) != "connected":
        return {"signed_out": False, "escalated": False, "status": "not_connected"}
    if not _cli_reports_signed_out(output):
        return {"signed_out": False, "escalated": False, "status": "ok"}

    was_rejected = _credential_state(conn, project_id, source_id) == "rejected"
    _mark_signed_out_on_source(conn, project_id, source_id, detail="Not signed in (loggedIn: false).")
    escalated = False
    escalation_id = None
    if not was_rejected:
        _raise_login_card(conn, project_id, source_id, provider)
        try:
            from .shepherd_service import open_question

            with conn.begin_nested():
                escalation_id = open_question(
                    conn,
                    project_id=project_id,
                    task_ref=f"model_auth:{source_id}",
                    question=(
                        f"{model_failures.provider_name(provider)} is signed out "
                        f"(loggedIn: false). Sign in again in Setup or run "
                        f"`boss connect {provider}`."
                    ),
                    options=["sign in again"],
                    evidence={
                        "reason": "model_cli_signed_out",
                        "provider": provider,
                        "source_id": source_id,
                        "loggedIn": False,
                        "owner_role": "ceo",
                    },
                )
        except Exception:  # noqa: BLE001 — shepherd_escalations may be absent in minimal fixtures
            pass
        escalated = True
    return {
        "signed_out": True,
        "state": "login_expired",
        "tone": "red",
        "escalated": escalated,
        "escalation_id": escalation_id,
    }


def _boss_token_held(provider: str, settings: Any) -> bool:
    """THE LOGIN BUILDS RUN ON IS BOSS'S OWN LONG-LIVED TOKEN (claude_credential: `claude
    setup-token` on this server), passed to every `claude` child in its environment — not the
    CLI's own login, which `claude auth status` reads. On the laptop the CLI's own login was
    absent ("loggedIn": false) while every build ran on the token, so this check said "signed
    out" every hour (video 2, 2026-12-03). The same rule as cli_harness.detect: a held token is
    the answer; whether it still works is the real proof's question (`_reprove`)."""
    if provider != "claude_code" or settings is None:
        return False
    try:
        from .claude_credential import boss_obtained_token_stored

        return bool(boss_obtained_token_stored(settings))
    except Exception:  # noqa: BLE001 — cannot tell: the CLI's own status is read
        return False


def _look(engine, settings: Any, project_id: str, source_id: str, provider: str) -> Optional[str]:
    """ONE LOOK at a login: the CLI's signed-out words when it says signed out, "" when it does
    not (or BOSS holds the token builds run on), None when the look cannot tell or does not
    apply (not connected, CLI missing, a network blip)."""
    ping_name = _PING_FUNCS.get(provider)
    if ping_name is None:
        return None
    ping = globals()[ping_name]
    with engine.begin() as conn:
        if _connection_status(conn, project_id, source_id) != "connected":
            return None
    if _boss_token_held(provider, settings):
        return ""
    if provider == "codex":
        try:
            codex_login.refresh_if_due()
        except Exception:  # noqa: BLE001 — a refresh failure must not stop the ping
            _log.warning("codex_login refresh_if_due failed", exc_info=True)
    binary = None
    spec = None
    try:
        from .cli_harness import load_specs

        spec = load_specs(settings).get(provider)
        if spec is not None:
            binary = shutil.which(spec.binary)
    except Exception:  # noqa: BLE001
        spec, binary = None, None
    ok, output = ping(binary, spec)
    if ok:
        # NOT PROOF OF A WORKING LOGIN. `codex debug models` answered from its cache while
        # the login was revoked (boss-1, 2026-10-30: every real request 401 "invalidated
        # oauth token", the badge said Working). Only a real question (`_reprove`) clears a
        # login a real call refused.
        return ""
    if not _cli_reports_signed_out(output):
        return None  # a transient failure (CLI missing, network blip) — leave state untouched
    return output or "signed out"


def _judge_look(engine, settings: Any, project_id: str, source_id: str, provider: str) -> None:
    """A look, then what it means. "Signed out" is a SUSPICION in the environment-blocker
    registry (environment_blockers.suspect_login_loss); only a second look, minutes later and
    past the start-up grace, confirms it and raises the card. A look that works clears it."""
    from . import environment_blockers

    output = _look(engine, settings, project_id, source_id, provider)
    if output is None:
        return
    with engine.begin() as conn:
        if output == "":
            environment_blockers.clear_login_suspicion(
                conn, source_id=source_id, project_id=project_id, by="keep-alive look worked")
            return
        if environment_blockers.suspect_login_loss(conn, project_id=project_id,
                                                   source_id=source_id, provider=provider,
                                                   detail=output):
            record_cli_sign_out_check(conn, project_id=project_id, source_id=source_id,
                                      provider=provider, output=output)


def _sweep_one(engine, settings: Any, project_id: str, source_id: str, provider: str) -> None:
    _judge_look(engine, settings, project_id, source_id, provider)


def recheck(engine, entry: Any, settings: Any = None) -> None:
    """The environment-blocker watcher's second look at a suspected login (its tick)."""
    from . import soak_mode

    if soak_mode.paused("subscription_keepalive.recheck"):
        return
    if settings is None:
        from ..config import get_settings

        settings = get_settings()
    _judge_look(engine, settings, str(entry.get("project_id") or ""),
                str(entry.get("source_id") or ""), str(entry.get("provider") or ""))


def _reprove(engine, settings: Any, project_id: str, *, now: Optional[datetime] = None) -> int:
    """Ask each connected subscription one real question when its schedule says so.

    THE BADGE IS THE LAST REAL ANSWER (setup_view.source_state). Nothing re-asked it: Claude
    Code read "Check failed" all day on a check made while its weekly limit was spent, with 40
    successful calls since; Codex read "Working" on a day-old check while revoked. Subscriptions
    only (a question costs nothing extra there); a metered key is never asked on a timer.

    WHEN is proof_schedule's one policy, not an hourly beat: a green proof is cached until its
    TTL, a failing one backs off (1 h, 2 h, 4 h … 24 h) — re-proving every non-green row every
    sweep burnt 391 engine sessions in a month, 314 of them dying at the engine's 420 s review
    timeout (BOSSAPP-1008). A fresh sign-in or a live-traffic rejection clears the schedule
    (model_failures), so those are still caught within the hour."""
    from . import proof_schedule, setup_actions, setup_view

    now = now or datetime.now(timezone.utc)
    try:
        with engine.begin() as conn:
            view = setup_view.build(conn, settings, project_id)
    except Exception:  # noqa: BLE001 — no view, nothing to re-ask; the ping above still ran
        _log.warning("keep-alive could not read the models of %s", project_id, exc_info=True)
        return 0
    asked = 0
    for model in view.get("models") or []:
        if model.get("kind") != "subscription" or model.get("source") != "connected":
            continue
        if not proof_schedule.entry_due(model, now, settings):
            continue
        try:
            setup_actions.check_model(None, settings, project_id, str(model["source_id"]),
                                      actor="system", db_engine=engine)
            asked += 1
        except Exception:  # noqa: BLE001 — one source must not stop the others
            _log.warning("keep-alive re-proof of %s failed", model.get("source_id"), exc_info=True)
    return asked


def sweep(engine, settings: Any, project_id: str) -> dict[str, Any]:
    """Keep every connected subscription login alive, and its badge true."""
    from . import soak_mode

    if soak_mode.paused("subscription_keepalive.sweep"):
        return {"checked": 0, "reproved": 0, "paused": "soak_mode"}
    sources = subscription_sign_in.sign_in_sources(settings)
    checked = 0
    for source_id, provider in sources.items():
        if provider not in _PING_FUNCS:
            continue
        _sweep_one(engine, settings, project_id, source_id, provider)
        checked += 1
    return {"checked": checked, "reproved": _reprove(engine, settings, project_id)}
