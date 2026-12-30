"""SOAK MODE: the operator's real CLI logins are left exactly as they are while a soak runs.

The soak (tests/soak/soak.py) runs every build-executing container on the scripted engine with
each coding CLI's home masked by an empty, read-only tmpfs, so no build can reach a paid model.
Seen from inside those containers, every connected CLI login is "gone". Without this switch the
subscription keep-alive would conclude the operator had signed out (a red badge, a "sign in
again?" card), the credential restore would fail and be recorded, and the operator would have to
re-authenticate after the soak for no reason.

BOSS_SOAK_PAUSE_CLI_LOGINS=1 (set by the soak's overlay, gone again after `soak.py disable`)
pauses, with one "soak mode" log line per path:

  * subscription_keepalive.sweep / recheck / record_cli_sign_out_check: no look, no re-proof,
    no signed-out mark, no card;
  * codex_login.refresh_if_due and claude_login.refresh_if_due: no refresh;
  * cli_harness._authorise_from_file and sync_rotated_credential: nothing is written to the CLI's
    home or to the secret store;
  * setup_actions._record_model_check: no check result is written onto a source.

It only takes effect together with BOSS_SCRIPTED_ENGINE=1 (the overlay sets both): on an install
running a real engine the flag alone is ignored, loudly, so it can never hide a real sign-out.
"""
from __future__ import annotations

import logging
import os
import threading

FLAG = "BOSS_SOAK_PAUSE_CLI_LOGINS"
_TRUE = ("1", "true", "yes", "on")
_log = logging.getLogger("boss.soak_mode")
_said: set[str] = set()
_lock = threading.Lock()


def _on(name: str) -> bool:
    return (os.environ.get(name) or "").strip().lower() in _TRUE


def cli_logins_paused() -> bool:
    """True while a soak runs: the flag AND the scripted engine are both on."""
    if not _on(FLAG):
        return False
    if _on("BOSS_SCRIPTED_ENGINE"):
        return True
    _say("ignored", f"{FLAG}=1 is IGNORED: it applies only with BOSS_SCRIPTED_ENGINE=1 (a soak); "
                    "CLI logins are kept alive as usual", level=logging.WARNING)
    return False


def paused(path: str) -> bool:
    """Is `path` (a short name of the caller) paused? Logs once per path when it is."""
    if not cli_logins_paused():
        return False
    _say(path, f"soak mode: {path} paused ({FLAG}=1); the operator's CLI login is left untouched")
    return True


def _say(key: str, message: str, level: int = logging.INFO) -> None:
    with _lock:
        if key in _said:
            return
        _said.add(key)
    _log.log(level, message)


def reset() -> None:
    """Forget which paths have logged (tests)."""
    with _lock:
        _said.clear()
