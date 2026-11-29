"""PIN A HOST'S KEY: every SSH connection talks only to the machine that was verified.

BOSSAPP-1529:
  * Never default to ``StrictHostKeyChecking=no``. Outside an explicit per-host pin, SSH uses
    ``StrictHostKeyChecking=accept-new``; with a host record, ``pinned(source, host_id)``
    enforces the host's own ``known_hosts`` file strictly.
  * Enrolment / Verify records the host's key (``known_hosts`` entry and SHA256 fingerprint,
    shown to the operator). Re-verifying replaces it when a host is legitimately rebuilt.
  * Every subsequent SSH session (governed deploys, ``run_on_host``, ``inspect_host``,
    provisioning, remote sandboxes) verifies strictly with ``StrictHostKeyChecking=yes``.
  * A changed host key refuses execution AND raises a blocking decision card
    (``action='host_key_changed'``) plus a ``host.key_changed`` audit event.
"""
from __future__ import annotations

import base64
import contextvars
import hashlib
import logging
import os
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Iterator, Optional

from sqlalchemy import text

_log = logging.getLogger(__name__)

CHANGED = "Host key changed — re-verify the host in Infra."
_MISMATCH_MARKERS = ("REMOTE HOST IDENTIFICATION HAS CHANGED", "Host key verification failed",
                     "host key for", "Offending ")


class HostKeyChangedError(PermissionError):
    """Raised when a host presents a different SSH host key than the pinned key."""

    def __init__(
        self,
        message: str = CHANGED,
        *,
        host_id: Optional[str] = None,
        decision_id: Optional[str] = None,
        expected_fingerprint: Optional[str] = None,
    ) -> None:
        super().__init__(message)
        self.host_id = host_id
        self.decision_id = decision_id
        self.expected_fingerprint = expected_fingerprint


@dataclass
class Pin:
    host_id: str
    path: str
    strict: bool
    changed: bool = False
    extra: dict[str, Any] = field(default_factory=dict)


_PIN: contextvars.ContextVar[Optional[Pin]] = contextvars.ContextVar("boss_host_key_pin",
                                                                     default=None)


def ssh_options() -> list[str]:
    """The host-key options for an ssh command line, under the current pin (if any).

    BOSSAPP-1529: NEVER return ``StrictHostKeyChecking=no``. When a host pin is active,
    enforce ``StrictHostKeyChecking=yes`` (or ``accept-new`` on first use when capturing).
    Outside a pin, default to ``StrictHostKeyChecking=accept-new``.
    """
    pin = _PIN.get()
    if pin is None:
        return ["-o", "StrictHostKeyChecking=accept-new"]
    return ["-o", f"UserKnownHostsFile={pin.path}", "-o", "GlobalKnownHostsFile=/dev/null",
            "-o", f"StrictHostKeyChecking={'yes' if pin.strict else 'accept-new'}"]


def note_result(returncode: int, stderr: str) -> Optional[str]:
    """After an ssh call: the refusal in words when the host's key did not match the pin."""
    pin = _PIN.get()
    if pin is None or not pin.strict or returncode == 0:
        return None
    if any(m in (stderr or "") for m in _MISMATCH_MARKERS):
        pin.changed = True
        pin.extra["observed_stderr"] = (stderr or "")[:400]
        return CHANGED
    return None


def fingerprint(known_hosts: str) -> Optional[str]:
    """SHA256 fingerprint (as ssh prints it) of the first key in a known_hosts text."""
    for line in (known_hosts or "").splitlines():
        parts = line.split()
        if len(parts) >= 3 and not line.startswith("#"):
            blob = parts[2] + "=" * (-len(parts[2]) % 4)
            try:
                raw = base64.b64decode(blob)
            except ValueError:
                raw = parts[2].encode()
            digest = base64.b64encode(hashlib.sha256(raw).digest()).decode().rstrip("=")
            return f"SHA256:{digest}"
    return None


def stored(connection, host_id: str) -> dict[str, Any]:
    row = connection.execute(
        text("SELECT project_id, name, address, host_key_known_hosts, host_key_fingerprint, "
             "host_key_pinned_at, host_key_pinned_by FROM deployment_hosts WHERE id = :i"),
        {"i": host_id}).mappings().first()
    return dict(row) if row else {}


def _save(connection, host_id: str, known_hosts: str, how: str) -> Optional[str]:
    fp = fingerprint(known_hosts)
    connection.execute(
        text("UPDATE deployment_hosts SET host_key_known_hosts = :k, host_key_fingerprint = :f, "
             "host_key_pinned_at = CURRENT_TIMESTAMP, host_key_pinned_by = :b, "
             "updated_at = CURRENT_TIMESTAMP WHERE id = :i"),
        {"k": known_hosts, "f": fp, "b": how, "i": host_id})
    return fp


def enroll_host_key(
    connection,
    host_id: str,
    known_hosts: str,
    *,
    how: str = "enrollment",
) -> dict[str, Any]:
    """Record a host's SSH public key at enrolment (TOFU) and return its SHA256 fingerprint."""
    clean = (known_hosts or "").strip()
    fp = fingerprint(clean)
    if not fp:
        raise ValueError("host_key_known_hosts must contain a valid known_hosts public key line.")
    _save(connection, host_id, clean + "\n", how)
    return {
        "host_id": host_id,
        "pinned": True,
        "fingerprint": fp,
        "pinned_by": how,
    }


def raise_host_key_changed_decision(
    connection,
    *,
    project_id: str,
    host_id: str,
    host_name: str = "",
    address: str = "",
    expected_fingerprint: Optional[str] = None,
    observed_stderr: str = "",
    actor: str = "system",
) -> Optional[str]:
    """Raise (or reuse) a blocking decision card when a deploy host's SSH key changes (BOSSAPP-1529)."""
    from .core import create_blocking_decision, emit_event

    label = host_name or host_id
    where = f" ({address})" if address else ""
    question = (
        f"SSH host key changed for {label}{where} — verify before reconnecting?"
    )
    recommendation = {
        "action": "host_key_changed",
        "host_id": host_id,
        "host_name": host_name or host_id,
        "address": address,
        "expected_fingerprint": expected_fingerprint,
        "observed_stderr": (observed_stderr or "")[:400],
        "remedy": "Confirm whether the host was legitimately rebuilt, then re-verify it in Infra.",
    }
    decision_id = create_blocking_decision(
        connection,
        project_id,
        None,
        question,
        recommendation,
        {},
        "host_key_changed",
        risk_tier=3,
    )
    try:
        emit_event(
            connection,
            project_id,
            "host.key_changed",
            actor,
            "deployment_host",
            host_id,
            {
                "host": host_name or host_id,
                "address": address,
                "expected_fingerprint": expected_fingerprint,
                "decision_id": decision_id,
            },
        )
    except Exception:  # noqa: BLE001 — event emission must not drop the blocking decision card
        _log.debug("host.key_changed audit event skipped", exc_info=True)
    return decision_id


@contextmanager
def _db(source):
    """A connection from an engine/context (its own transaction) or the caller's connection."""
    if hasattr(source, "execute") and not hasattr(source, "connect"):
        yield source
        return
    if hasattr(source, "begin") and not hasattr(source, "connect"):
        with source.begin() as connection:
            yield connection
        return
    from ..db import begin

    with begin(source) as connection:
        yield connection


@contextmanager
def pinned(
    source,
    host_id: Optional[str],
    *,
    capture: bool = False,
    raise_card_on_mismatch: bool = True,
    actor: str = "system",
) -> Iterator[Optional[Pin]]:
    """Run SSH work against `host_id`'s pinned key.

    `capture=True` (Verify) records whatever key the authenticated session is shown and
    replaces any earlier pin. Otherwise the stored key is enforced strictly
    (``StrictHostKeyChecking=yes``); a host with none records the key on first use
    (``accept-new``) and is strict from then on. On mismatch, execution is refused and
    a ``host_key_changed`` blocking decision card is raised.
    """
    if not host_id:
        yield None
        return
    meta: dict[str, Any] = {}
    with _db(source) as connection:
        row = stored(connection, host_id)
        known = "" if capture else str(row.get("host_key_known_hosts") or "")
        meta = {
            "project_id": row.get("project_id"),
            "host_name": row.get("name") or host_id,
            "address": row.get("address") or "",
            "expected_fingerprint": row.get("host_key_fingerprint"),
        }
    fd, path = tempfile.mkstemp(suffix=".known_hosts")
    with os.fdopen(fd, "w") as handle:
        handle.write(known)
    os.chmod(path, 0o600)
    pin = Pin(host_id=host_id, path=path, strict=bool(known), extra=meta)
    token = _PIN.set(pin)
    try:
        yield pin
    finally:
        _PIN.reset(token)
        try:
            captured = open(path).read() if not pin.strict else ""
        except OSError:
            captured = ""
        try:
            os.unlink(path)
        except OSError:
            pass
        if pin.changed and raise_card_on_mismatch and pin.extra.get("project_id"):
            try:
                with _db(source) as connection:
                    pin.extra["decision_id"] = raise_host_key_changed_decision(
                        connection,
                        project_id=str(pin.extra["project_id"]),
                        host_id=host_id,
                        host_name=str(pin.extra.get("host_name") or host_id),
                        address=str(pin.extra.get("address") or ""),
                        expected_fingerprint=pin.extra.get("expected_fingerprint"),
                        observed_stderr=str(pin.extra.get("observed_stderr") or ""),
                        actor=actor,
                    )
            except Exception:  # noqa: BLE001 — refusal stands even on minimal test stubs
                _log.warning("could not raise host_key_changed decision card for %s", host_id,
                             exc_info=True)
        elif captured.strip() and not pin.changed:
            with _db(source) as connection:
                fp = _save(connection, host_id, captured, "verify" if capture else "first_deploy")
                pin.extra["captured_fingerprint"] = fp


def describe(row: dict[str, Any]) -> dict[str, Any]:
    """The host's key state, in words, for the host drawer."""
    fp = row.get("host_key_fingerprint")
    how = row.get("host_key_pinned_by")
    if not fp:
        return {"pinned": False, "fingerprint": None,
                "words": "Not pinned yet — BOSS records the host's key on the next Verify or "
                         "deploy, and refuses a different key after that."}
    when = {"verify": "when it was verified",
            "enrollment": "when it was enrolled",
            "first_deploy": "on its first deploy (it was verified before keys were pinned)"}
    return {"pinned": True, "fingerprint": fp,
            "words": f"Key pinned {when.get(str(how), '')}. A different key is refused until "
                     "the host is verified again."}
