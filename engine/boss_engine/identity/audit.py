"""The security event log: append-only, hash-chained per org. Owned by stream S5.

FROZEN IN PHASE 0: SecurityEvent, the event-type list, the canonical form and the chain hash. Bodies
marked NotImplementedError are S5's (IDENTITY_BUILD.md §3). IDENTITY.md §8.

`record` writes in the CALLER'S transaction: if the event cannot be written, the change it describes
fails too (D22, A76). There is no write API; events come only from code paths.
"""
from __future__ import annotations

import contextlib
import hashlib
import hmac
import ipaddress
import json
import re
import secrets
import threading
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
from typing import Any, Iterator, Mapping, Optional

from . import redaction
from .principal import AuthContext


class Stream(StrEnum):
    SECURITY = "security"
    LINEAGE = "lineage"


class Outcome(StrEnum):
    SUCCESS = "success"
    FAILURE = "failure"
    DENIED = "denied"
    INFO = "info"


#: Every event type (IDENTITY.md §8.2, plus the email sign-in and self sign-up events of
#: amendment A7). `record` refuses a type not listed here; adding one is a reviewed change.
EVENT_TYPES: frozenset[str] = frozenset({
    # sign-in
    "auth.login.succeeded", "auth.login.failed", "auth.mfa.succeeded", "auth.mfa.failed",
    "auth.passkey.succeeded", "auth.passkey.failed", "auth.locked_soft", "auth.new_device",
    "auth.step_up", "auth.logout",
    "auth.magic_link.requested", "auth.magic_link.used", "auth.magic_link.rejected",
    "auth.email_code.requested", "auth.email_code.succeeded", "auth.email_code.failed",
    "auth.signup.requested", "auth.signup.completed", "auth.signup.refused",
    # sessions
    "session.created", "session.rotated", "session.revoked",
    # credentials
    "password.changed", "password.reset_requested", "password.reset_completed", "mfa.enrolled",
    "mfa.removed", "recovery_codes.generated", "recovery_code.used", "passkey.added",
    "passkey.removed", "passkey.counter_regressed",
    # admin
    "user.invited", "user.invite_resent", "user.updated", "user.disabled", "user.enabled", "user.deleted",
    "user.mfa_reset", "user.email_verified", "group.created", "group.updated", "group.deleted", "group.member_added",
    "group.member_removed", "access_role.created", "access_role.updated", "access_role.deleted",
    "role_binding.added", "role_binding.removed", "owner.added", "owner.removed",
    # keys
    "api_key.created", "api_key.rotated", "api_key.revoked", "api_key.expired",
    "api_key.expiry_notice",
    "api_key.first_used", "api_key.used_from_new_ip", "service_account.created",
    "service_account.updated", "service_account.disabled", "service_account.orphaned",
    # SSO and SCIM
    "sso.login", "sso.link", "sso.unlink", "sso.provider.created", "sso.provider.updated",
    "sso.provider.deleted", "scim.user.created", "scim.user.updated", "scim.user.deactivated",
    "scim.group.created", "scim.group.updated", "scim.group.deleted",
    # BOSSAPP-1048: an opt-in auto-link by verified domain email, an IdP's back-channel logout,
    # a SCIM person adopted by domain, and a pushed password BOSS ignored
    "sso.link.auto", "sso.logout.backchannel", "scim.user.adopted", "scim.password_ignored",
    # agents (stream = lineage for passport/grant/token events)
    "agent.passport.born", "agent.passport.sealed", "agent.passport.ceiling_changed",
    "agent.passport.sponsor_changed", "agent.passport.suspended", "agent.passport.resumed",
    "agent.passport.revoked", "agent.passport.reissued", "agent.passport.rules_changed",
    "agent.passport.flagged",
    # BOSSAPP-1538: one identity per role per org — a default copy merged into its role's identity
    "agent.passport.merged", "agent.passport.merged_into", "agent.passport.unmerged",
    "delegation.created", "delegation.used_first", "delegation.narrowed", "delegation.revoked",
    "delegation.expired", "delegation.suspended", "delegation.extended",
    # fix_authority: the org default "agents fix failures with the starter's authority" widened
    # a person's fixer grant or moved a run onto it
    "delegation.org_default_applied",
    # consent_by_creation: creating a project through Add project is the person's consent to its
    # agents ("consent given by creating the project"), recorded beside the grant it made
    "delegation.consent_by_creation",
    "token.issued", "token.exchanged", "token.denied", "credential.handed_out",
    "egress.denied",
    # vault
    "vault.connection.linked", "vault.connection.refreshed", "vault.connection.needs_reauth",
    "vault.connection.revoked", "vault.decrypt_failed", "vault.master_key_rotated",
    # run data encryption (BOSSAPP-1522, identity/run_data_keys.py): a master key registered,
    # rotated (by BOSS or by the provider), retired once drained, and a data key that would not open
    "run_data.master_key_registered", "run_data.master_key_rotated", "run_data.master_key_retired",
    "run_data.decrypt_failed", "run_data.rewrap_retried", "run_data.keyring_exported", "run_data.decrypted",
    # Operation Vigil (BOSSAPP-1675): a run's files put on legal hold (never deleted by retention)
    # or released
    "vigil.legal_hold.set", "vigil.legal_hold.released",
    # ... and a run folder deleted (retention, an orphan, or its project deleted): org-level, so
    # the record outlives the project (vigil/store/retention.py audit_deletion)
    "vigil.run.deleted",
    # ... and every opening of a run's content (its manifest or a file) under run_content:read:
    # the run, the path and the size, never the content
    "vigil.content.read",
    # ... and a person's standing grant linked to a Vigil task's schedule (its scheduled runs'
    # agents act under it): who, which grant, which schedule
    "vigil.schedule.grant_linked",
   
    # authorization
    "authz.denied", "authz.shadow_deny", "authz.allowed_critical", "authz.mode_changed",
    "access.requested", "access.request_granted", "access.request_declined",
    # approvals and seats (§6.13)
    "decision.approval_recorded", "decision.approval_voided", "approval_seat.changed",
    # approval delegations (§6.15): the grant, and each answer a delegate gave or was refused
    "approval_delegation.created", "approval_delegation.revoked", "decision.approved_by_delegate",
    "decision.rejected_by_delegate", "decision.delegate_refused",
    # notices (who was told what; never the content)
    "notice.mfa_reset", "notice.grant_expiring", "notice.invitation",
    # policy and system
    "policy.changed", "bootstrap.claimed", "identity.setup_link_issued", "owner.recovered_by_host", "banner.acknowledged", "legacy.password_used",
    "legacy.api_key_used", "legacy.network_used", "legacy.claimed_actor_ignored",
    "legacy.path_retired", "legacy.path_restored", "catalogue.permission_removed", "audit.exported", "audit.verified",
    "audit.checkpoint",
    # cross-app links (APP_TEMPLATES_AND_SECURITY_LOOP.md §5.6, D9; stream S5 of the app platform)
    "app_link.created", "app_link.revoked", "app_link.test_users_revealed",
    # multi-repo apps (docs/product/MULTIREPO.md): the registry tick, an app's repositories, the
    # grant a change set runs under, its one approval, its merge as a set and its rollback
    "repository.allowed", "repository.disallowed", "app.components_set", "repo_grant.recorded",
    "change_set.approved", "change_set.merged", "change_set.reverted", "change_set.rolled_back",
    # BOSS as an OIDC provider for the apps it builds (APP_TEMPLATES_AND_SECURITY_LOOP.md §6.6
    # S6.8; amendment AP-4). Never logged: codes, tokens, secrets, passwords.
    "oidc.signin", "oidc.consent.granted", "oidc.consent.revoked", "oidc.token.issued",
    "oidc.token.refreshed", "oidc.token.revoked", "oidc.token.reuse_detected", "oidc.code.replayed",
    "oidc.logout", "oidc.client.created", "oidc.client.updated", "oidc.client.deleted",
    "oidc.client.secret_rotated", "oidc.client.auth_failed", "oidc.client.locked",
    "oidc.pool.created", "oidc.pool.updated", "oidc.pool.deleted", "oidc.pool_user.created",
    "oidc.pool_user.updated", "oidc.pool_user.disabled", "oidc.role.created", "oidc.role.assigned",
    "oidc.role.unassigned", "oidc.keys.provisioned", "oidc.keys.rotated",
    # customer pools (amendment AP-5): a pool user is never a principal; actor_kind = pool_user
    "oidc.pool_user.login_failed", "oidc.pool_user.locked", "oidc.pool_user.signed_up",
    "oidc.pool_user.email_verified", "oidc.pool_user.mfa_enrolled", "oidc.pool_user.mfa_failed",
    "oidc.pool_user.passkey_added", "oidc.pool_user.factor_removed", "oidc.pool_user.password_reset",
    "oidc.pool_user.signed_out",
    # BOSS fixes itself (docs/product/BOSS_FIXES_ITSELF.md §8.5): who started, refused,
    # approved, ticketed, installed, rolled back or removed a change to BOSS's own code, and who
    # switched the feature or its policy
    "self_fix.started", "self_fix.refused", "self_fix.approved", "self_fix.rejected",
    "self_fix.ticket_issued", "self_fix.installed", "self_fix.rolled_back", "self_fix.removed",
    "self_fix.upstream_sent", "self_fix.policy_changed", "self_fix.switch_changed",
    # projects (POST /v1/projects): who made a project in the org, and which
    "project.created",
    # projects archive (BOSSAPP-768 S5): who archived or restored a project
    "project.archived", "project.restored",
    # project delete (services/projects_delete.py): who deleted a project, with what it removed
    "project.deleted",
    # KG P6a: a bank's external agent's per-execution Knowledge-Graph token, minted and revoked
    "external_agent.token_minted", "external_agent.token_revoked",
    # an always-on squad's launch: the agent, for whom (a person's approval or the class level),
    # and the decision it stood on (identity/ambient_launch.py)
    "agent.ambient_launch",
    # a build an always-on squad decided, started on the project's Captain authority: the agent,
    # the sponsor it is OBO, the decision and who decided it (identity/captain_authority.py)
    "agent.captain_authority",
    # instance admins (BOSSAPP-872, identity/instance_admin.py): who named or removed one
    "instance_admin.granted", "instance_admin.revoked",
    # BOSSAPP-1248: one row per builder prompt, and the commit a publish put on the live URL.
    # A publish with no commit still uses publish.live; the details say so. No new hash step.
    "builder.prompt", "publish.live",
    # BOSSAPP-1519: a bulk purge of workflow runs by filter — the ids, counts, filter, reason and
    # who (services/run_bulk.py), appended at the commit that deleted them
    "workflow_run.purged",
    # the findings ledger (acceptance epic, BOSSAPP-1226): a person waived or re-opened a finding,
    # filed its ticket by hand, or sent a not-accepted build back (acceptance/console.py)
    "finding.waived", "finding.reopened", "finding.filed", "acceptance.sent_back",
    # Solution Pack apps (docs/packs/FORMAT.md): one generic type for a pack app's own audit
    # event mirrored into this log, so it rides in the signed evidence bundle (audit_export.py).
    # details = {pack_id, action, object_type, object_id, actor_role, pack_event_hash, fields}:
    # ids and enums only, never the pack event's before/after diffs or free text
    "pack.audit_event",
})

#: hash of "no previous event" for the first row of an org's chain.
GENESIS_HASH = b"\x00" * 32

#: The columns that are hashed, in order (everything except id, prev_hash and hash).
HASHED_FIELDS = ("org_id", "seq", "ts", "stream", "event_type", "outcome", "actor_principal_id",
                 "actor_kind", "on_behalf_of", "grant_id", "chain", "token_jti", "credential_id",
                 "session_ref", "target_type", "target_id", "permission", "scope", "ip",
                 "user_agent", "request_id", "details")


@dataclass(frozen=True)
class SecurityEvent:
    org_id: str
    event_type: str
    outcome: Outcome
    stream: Stream = Stream.SECURITY
    actor_principal_id: Optional[str] = None
    actor_kind: Optional[str] = None
    on_behalf_of: Optional[str] = None
    grant_id: Optional[str] = None
    chain: Optional[list[str]] = None
    token_jti: Optional[str] = None
    credential_id: Optional[str] = None
    session_ref: Optional[str] = None
    target_type: Optional[str] = None
    target_id: Optional[str] = None
    permission: Optional[str] = None
    scope: Optional[str] = None
    ip: Optional[str] = None
    user_agent: Optional[str] = None
    request_id: Optional[str] = None
    details: Mapping[str, Any] = field(default_factory=dict)   # structured; never a secret

    @classmethod
    def from_context(cls, ctx: AuthContext, event_type: str, outcome: Outcome, **fields: Any
                     ) -> "SecurityEvent":
        """Fill the actor columns from a verified context (never from a request body)."""
        rt = ctx.run_token
        return cls(
            org_id=ctx.principal.org_id, event_type=event_type, outcome=outcome,
            actor_principal_id=ctx.principal.id, actor_kind=ctx.principal.kind.value,
            on_behalf_of=ctx.on_behalf_of, grant_id=rt.grant_id if rt else None,
            chain=ctx.chain.to_boss_chain() or None, token_jti=rt.jti if rt else None,
            credential_id=ctx.credential.id if ctx.credential else None,
            session_ref=ctx.session.id if ctx.session else None,
            ip=ctx.ip, user_agent=ctx.user_agent, request_id=ctx.request_id, **fields)


@dataclass(frozen=True)
class RecordedEvent:
    #: None while `deferred`: background work's event is appended at its transaction's commit,
    #: so its id, seq and hash are not known when `record` returns (see `record`).
    id: Optional[int]
    seq: Optional[int]
    hash: Optional[bytes]
    deferred: bool = False


@dataclass(frozen=True)
class ChainVerification:
    ok: bool
    org_id: str
    checked: int
    last_seq: int
    first_break_seq: Optional[int] = None
    verified_at: Optional[datetime] = None


def canonical_json(row: Mapping[str, Any]) -> bytes:
    """The bytes that are hashed: HASHED_FIELDS only, sorted keys, no whitespace, UTF-8,
    datetimes as ISO-8601 UTC with microseconds. Frozen: changing it breaks every chain."""
    def norm(v: Any) -> Any:
        if isinstance(v, datetime):
            return v.isoformat(timespec="microseconds")
        if isinstance(v, StrEnum):
            return v.value
        return v

    body = {k: norm(row.get(k)) for k in HASHED_FIELDS}
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      default=str).encode("utf-8")


#: hash_alg values: 1 = SHA-256 (rows from before the keyed chain), 2 = HMAC-SHA-256 keyed (#13).
ALG_SHA256 = 1
ALG_HMAC = 2


CHAIN_KEY_CONNECTION = "audit-chain-key"
_chain_keys: dict[str, bytes] = {}
_chain_key_guard = threading.local()


def reset_chain_key_cache() -> None:
    _chain_keys.clear()


def chain_key(org_id: Optional[str] = None, *, db: Any = None) -> Optional[bytes]:
    """The org's chain HMAC key (#13): 32 random bytes held IN THE VAULT (envelope-encrypted under
    the master key, which the database never holds), created on first use. So a row cannot be
    rewritten consistently by anyone who has only the database — and rotating the master key
    re-wraps it without changing it, so the chain stays verifiable. None when no master key is
    configured (a dev process without a vault): the chain is then unkeyed (hash_alg 1)."""
    if not org_id:
        return None
    if db is None or getattr(_chain_key_guard, "busy", False):
        return None
    from . import vault

    try:
        vault._kek()
    except vault.MasterKeyMissing:
        return None
    _chain_key_guard.busy = True
    created = False
    try:
        # In the CALLER's transaction, under a per-org lock: a key created here lives or dies with
        # the events hashed under it (a rollback takes both), and a concurrent writer waits on the
        # lock and then reads the committed key.
        db.execute(_sql("SELECT pg_advisory_xact_lock(:k)"), {"k": _lock_key(f"chain-key:{org_id}")})
        item = db.execute(_sql(
            "SELECT id FROM identity_vault_items WHERE org_id = :o AND owner_principal_id IS NULL AND "
            "provider = 'boss' AND connection_name = :n AND status = 'active' ORDER BY created_at LIMIT 1"),
            {"o": org_id, "n": CHAIN_KEY_CONNECTION}).scalar()
        if item is None:
            if not db.execute(_sql("SELECT 1 FROM orgs WHERE id = :o"), {"o": org_id}).first():
                return None
            raw = secrets.token_bytes(32).hex()
            vault.store(org_id=org_id, owner_principal_id=None, kind=vault.VaultItemKind.PROVIDER_CREDENTIAL,
                        provider="boss", secret=raw, db=db, connection_name=CHAIN_KEY_CONNECTION)
            created = True
        else:
            raw = vault.read_secret(item, db=db, kind=vault.VaultItemKind.PROVIDER_CREDENTIAL)
        key = bytes.fromhex(raw)
    finally:
        _chain_key_guard.busy = False
    del created          # never cached: a key read inside a transaction may yet be rolled back
    return key


def chain_hash(prev_hash: bytes, row: Mapping[str, Any], *, alg: Optional[int] = None,
               key: Optional[bytes] = None) -> bytes:
    """alg 2 (given a key): HMAC-SHA-256(chain key, prev_hash ‖ canonical_json(row)).
    alg 1 (the default without a key): SHA-256(prev_hash ‖ canonical_json(row))."""
    if alg is None:
        alg = ALG_HMAC if key else ALG_SHA256
    if alg == ALG_HMAC:
        if not key:
            raise AuditWriteRefused("the keyed audit chain needs its chain key")
        return hmac.new(key, prev_hash + canonical_json(row), hashlib.sha256).digest()
    return hashlib.sha256(prev_hash + canonical_json(row)).digest()


def event_row(event: SecurityEvent, *, seq: int, ts: datetime) -> dict[str, Any]:
    """The row for `event` at position `seq` (what canonical_json hashes)."""
    row = asdict(event)
    row["details"] = dict(event.details)
    row.update(seq=seq, ts=ts)
    return row




# ==== stream S5: the write path, verification, prune, export ======================================

class AuditWriteRefused(ValueError):
    """`record` refused an event: an unknown type, a credential-named detail key, or a plaintext
    identifier on a sign-in failure (A79). The caller's change fails with it (D22)."""


#: Events about a sign-in attempt whose identifier may be someone's typo'd password (A79): the
#: identifier is stored only as `identifier_hmac(...)`.
IDENTIFIER_EVENTS = frozenset({
    "auth.login.failed", "auth.mfa.failed", "auth.passkey.failed", "auth.locked_soft",
    "auth.magic_link.requested", "auth.magic_link.rejected", "auth.email_code.requested",
    "auth.email_code.failed", "auth.signup.requested", "auth.signup.refused",
    "password.reset_requested",
})
IDENTIFIER_KEYS = frozenset({"identifier", "email", "username", "user_name", "login", "user",
                             "account", "principal_name"})
HMAC_PREFIX = "hmac:"

#: Rows a prune never deletes: the last-Owner trigger reads `bootstrap.claimed` (A9), and earlier
#: checkpoints carry the hashes that keep older retained rows verifiable.
KEEP_ON_PRUNE = frozenset({"bootstrap.claimed", "audit.checkpoint", "owner.recovered_by_host"})

_PROCESS_HMAC_KEY = secrets.token_bytes(32)
_INSERT_COLUMNS = HASHED_FIELDS + ("prev_hash", "hash")
_TEXT_COLUMNS_TO_REDACT = ("user_agent", "target_type", "target_id", "request_id", "scope",
                           "permission", "session_ref", "credential_id", "token_jti")


def _sql(statement: str):
    from sqlalchemy import text
    return text(statement)


def _hmac_key() -> bytes:
    """BOSS_IDENTITY_HMAC_KEY, else a key derived from S1's server key (itself from
    BOSS_IDENTITY_SERVER_KEY or the vault master key), so a failed sign-in's identifier hash is
    stable across restarts and processes; a per-process key only when neither exists."""
    try:
        from ..config import get_settings
        configured = get_settings().identity_hmac_key
    except Exception:  # noqa: BLE001
        configured = ""
    if configured:
        return configured.encode("utf-8")
    try:
        from .authn_support import server_key
        return hmac.new(server_key(), b"boss identity audit identifier v1", hashlib.sha256).digest()
    except Exception:  # noqa: BLE001
        return _PROCESS_HMAC_KEY


def identifier_hmac(identifier: str) -> str:
    """The only form in which a sign-in identifier for a failed or unknown attempt is stored
    (IDENTITY.md §8.3, A79): HMAC-SHA-256 of the trimmed, lowercased value."""
    digest = hmac.new(_hmac_key(), (identifier or "").strip().lower().encode("utf-8"),
                      hashlib.sha256).hexdigest()
    return HMAC_PREFIX + digest


def _lock_key(org_id: str) -> int:
    raw = hashlib.sha256(f"identity_security_events:{org_id}".encode()).digest()[:8]
    return int.from_bytes(raw, "big", signed=True)


def _json_roundtrip(value: Any) -> Any:
    """What JSONB will give back, so the hashed form equals the stored form."""
    return json.loads(json.dumps(value, default=str, ensure_ascii=False))


def _norm_ip(ip: Optional[str]) -> Optional[str]:
    if not ip:
        return None
    try:
        return str(ipaddress.ip_address(str(ip).strip()))
    except ValueError:
        return None


def prepare(event: SecurityEvent) -> SecurityEvent:
    """Validate and redact an event before it is hashed. Raises AuditWriteRefused."""
    if not isinstance(event, SecurityEvent):
        raise AuditWriteRefused("not a SecurityEvent")
    if event.event_type not in EVENT_TYPES:
        raise AuditWriteRefused(f"unknown security event type {event.event_type!r}")
    if not event.org_id:
        raise AuditWriteRefused("a security event needs an org")
    try:
        outcome, stream = Outcome(event.outcome), Stream(event.stream)
    except ValueError as exc:
        raise AuditWriteRefused(str(exc)) from None
    details = dict(event.details or {})
    named = redaction.sensitive_keys_in(details)
    if named:
        raise AuditWriteRefused(f"details may not carry credential-named keys: {named}")
    if event.event_type in IDENTIFIER_EVENTS:
        for key, value in details.items():
            if (str(key).lower() in IDENTIFIER_KEYS and value is not None
                    and not (isinstance(value, str) and value.startswith(HMAC_PREFIX))):
                raise AuditWriteRefused(
                    f"{event.event_type}: {key!r} must be stored as identifier_hmac(...) (A79)")
    details = _json_roundtrip(redaction.redact(details))
    fields: dict[str, Any] = {name: getattr(event, name) for name in event.__dataclass_fields__}
    fields.update(outcome=outcome, stream=stream, details=details, ip=_norm_ip(event.ip),
                  chain=list(event.chain) if event.chain else None)
    if not fields.get("request_id"):
        from .request_ids import current_request_id
        fields["request_id"] = current_request_id.get()
    for column in _TEXT_COLUMNS_TO_REDACT:
        value = fields.get(column)
        if isinstance(value, str):
            fields[column] = redaction.redact_text(value)[:1000]
    return SecurityEvent(**fields)


def clock() -> datetime:
    """When an event is written (one seam: tests that need old rows move it, not the rows)."""
    return datetime.now(timezone.utc)


def record(event: SecurityEvent, *, db: Any) -> RecordedEvent:
    """Append one event in the caller's transaction (per-org advisory lock for seq). Refuses an
    event type not in EVENT_TYPES and any `details` key matching the redaction pattern.

    Nothing here is caught: if the event cannot be written the caller's transaction fails, and
    with it the change the event describes (D22, A76)."""
    if db is None:
        raise AuditWriteRefused("audit.record writes in the caller's transaction: pass db=")
    clean = prepare(event)
    if _deferred(db, clean):
        # BACKGROUND WORK APPENDS AT ITS COMMIT (BOSSAPP-1456). The org's chain lock below is the
        # one every sign-in takes to write its own event, and it is held until the writer's
        # transaction ends. A tick that wrote an event and then asked a model for minutes, or
        # waited on a row, held every sign-in of the org that long: on 2026-11-24 nobody could
        # sign in until a session was killed by hand. In background work the event is appended
        # in the same transaction, right before it commits (db.at_commit), so the lock is held
        # for the instant of the commit only. Same transaction: still kept or rolled back with
        # what it records (D22).
        from .. import db as _db

        _db.at_commit(db, lambda conn: _append(clean, db=conn))
        return RecordedEvent(id=None, seq=None, hash=None, deferred=True)
    return _append(clean, db=db)


def _deferred(db: Any, clean: SecurityEvent) -> bool:
    """Append at commit: background work, on a Connection in an open transaction. A checkpoint
    (whose seq its caller needs at once) is never deferred."""
    from sqlalchemy.engine import Connection
    from sqlalchemy.engine.base import TwoPhaseTransaction

    from .. import db as _db

    return (_db.in_background() and isinstance(db, Connection) and db.in_transaction()
            and not isinstance(db.get_transaction(), TwoPhaseTransaction)
            and clean.event_type != "audit.checkpoint")


def _append(clean: SecurityEvent, *, db: Any) -> RecordedEvent:
    """Chain one prepared event onto its org's log, under the org's lock."""
    # The chain key BEFORE the org's lock: fetching it may itself write an event (a vault decrypt
    # failure, in a side transaction) that needs that lock.
    key = chain_key(clean.org_id, db=db)
    db.execute(_sql("SELECT pg_advisory_xact_lock(:k)"), {"k": _lock_key(clean.org_id)})
    last = db.execute(_sql(
        "SELECT seq, hash FROM identity_security_events WHERE org_id = :o "
        "ORDER BY seq DESC LIMIT 1"), {"o": clean.org_id}).first()
    seq = int(last[0]) + 1 if last else 1
    prev_hash = bytes(last[1]) if last else GENESIS_HASH
    ts = clock()
    row = event_row(clean, seq=seq, ts=ts)
    row["details"] = clean.details
    alg = ALG_HMAC if key else ALG_SHA256
    digest = chain_hash(prev_hash, row, alg=alg, key=key)
    params = {k: row.get(k) for k in HASHED_FIELDS}
    params.update(outcome=clean.outcome.value, stream=clean.stream.value,
                  chain=None if row.get("chain") is None else json.dumps(row["chain"]),
                  details=json.dumps(row["details"], ensure_ascii=False),
                  prev_hash=prev_hash, hash=digest, hash_alg=alg)
    if clean.event_type == "audit.checkpoint":
        # N3: a checkpoint licenses a prune, so it is written ONLY through the SECURITY DEFINER
        # function, which checks it extends the chain and names a range old enough to prune (the
        # table refuses a checkpoint INSERT from any other role).
        row_json = {k: (v.isoformat() if isinstance(v, datetime) else v)
                    for k, v in params.items() if k not in ("prev_hash", "hash", "chain", "details")}
        row_json["chain"] = row.get("chain")
        row_json["details"] = row["details"]
        row_json["hash_alg"] = alg
        inserted = db.execute(_sql(
            "SELECT identity_audit_checkpoint(CAST(:row AS JSONB), :prev, :hash)"),
            {"row": json.dumps(row_json, ensure_ascii=False, default=str), "prev": prev_hash,
             "hash": digest}).first()
        return RecordedEvent(id=int(inserted[0]), seq=seq, hash=digest)
    inserted = db.execute(_sql(
        "INSERT INTO identity_security_events (" + ", ".join(_INSERT_COLUMNS) + ", hash_alg) VALUES ("
        + ", ".join(f"CAST(:{c} AS JSONB)" if c in ("chain", "details")
                    else f"CAST(:{c} AS INET)" if c == "ip" else f":{c}"
                    for c in _INSERT_COLUMNS) + ", :hash_alg) RETURNING id"), params).first()
    return RecordedEvent(id=int(inserted[0]), seq=seq, hash=digest)


# ---- reading rows back -------------------------------------------------------------------------

_SELECT = ("SELECT id, " + ", ".join(HASHED_FIELDS) + ", prev_hash, hash, hash_alg "
           "FROM identity_security_events")


def row_from_db(raw: Mapping[str, Any]) -> dict[str, Any]:
    """A stored row in the shape `canonical_json` hashed it."""
    row = dict(raw)
    ts = row.get("ts")
    if isinstance(ts, datetime):
        row["ts"] = ts.astimezone(timezone.utc)
    ip = row.get("ip")
    row["ip"] = None if ip is None else str(ip).split("/")[0]
    for key in ("chain", "details"):
        if isinstance(row.get(key), str):
            row[key] = json.loads(row[key])
    if row.get("details") is None:
        row["details"] = {}
    for key in ("prev_hash", "hash"):
        if row.get(key) is not None:
            row[key] = bytes(row[key])
    return row


def _iter_rows(db: Any, org_id: str, *, from_seq: int = 0, batch: int = 2000
               ) -> Iterator[dict[str, Any]]:
    after = from_seq - 1
    while True:
        rows = db.execute(_sql(_SELECT + " WHERE org_id = :o AND seq > :after ORDER BY seq "
                               "LIMIT :n"), {"o": org_id, "after": after, "n": batch}
                          ).mappings().all()
        if not rows:
            return
        for raw in rows:
            yield row_from_db(raw)
        after = int(rows[-1]["seq"])


_HEX64 = re.compile(r"[0-9a-f]{64}")


def _checkpoint_fields(seq: int, d: Any) -> Optional[dict[str, Any]]:
    """A checkpoint's fields, validated (D3), or None when malformed: pruned_through_seq an int in
    [1, seq), last_pruned_hash 64 hex digits, retained {int <= pruned_through: 64 hex}."""
    if not isinstance(d, dict):
        return None
    upper, last, kept = d.get("pruned_through_seq"), d.get("last_pruned_hash"), d.get("retained") or {}
    if isinstance(upper, bool) or not isinstance(upper, int) or not 1 <= upper < seq:
        return None
    if not isinstance(last, str) or not _HEX64.fullmatch(last) or not isinstance(kept, dict):
        return None
    retained: dict[int, str] = {}
    for k, v in kept.items():
        if not (isinstance(k, str) and k.isdigit() and 1 <= int(k) <= upper
                and isinstance(v, str) and _HEX64.fullmatch(v)):
            return None
        retained[int(k)] = v
    return {"seq": seq, "pruned_through_seq": upper, "last_pruned_hash": last, "retained": retained}


def _checkpoints(db: Any, org_id: str, key: Optional[bytes]) -> tuple[list[dict[str, Any]], Optional[int]]:
    """(the org's checkpoints, the seq of the first BAD one or None). A checkpoint licenses a
    prune, so its own hash (the HMAC under a keyed chain) is verified BEFORE any field of it is
    read, and a malformed one is a break at its seq (D3) — never an exception, never a 500."""
    rows = db.execute(_sql(_SELECT + " WHERE org_id = :o AND event_type = 'audit.checkpoint' ORDER BY seq"),
                      {"o": org_id}).mappings().all()
    out = []
    for raw in rows:
        row = row_from_db(raw)
        seq = int(row["seq"])
        alg = int(row.get("hash_alg") or ALG_SHA256)
        try:
            genuine = not (key is not None and alg != ALG_HMAC) and \
                chain_hash(row["prev_hash"], row, alg=alg, key=key) == row["hash"]
        except Exception:  # noqa: BLE001 — a row that cannot even be hashed is not genuine
            genuine = False
        fields = _checkpoint_fields(seq, row.get("details")) if genuine else None
        if fields is None:
            return out, seq
        out.append(fields)
    return out, None


def verify_chain(org_id: str, *, db: Any, from_seq: Optional[int] = None) -> ChainVerification:
    """Walk the chain and report the first break (A75). Checkpoints from pruning are honoured —
    once their own hash is verified; a forged or malformed one is the break (D3)."""
    key = chain_key(org_id, db=db)
    checkpoints, bad = _checkpoints(db, org_id, key)
    if bad is not None:
        return ChainVerification(False, org_id, 0, bad, first_break_seq=bad,
                                 verified_at=datetime.now(timezone.utc))
    pruned_through = max((c["pruned_through_seq"] for c in checkpoints), default=0)
    anchor_hash: dict[int, bytes] = {}
    retained: dict[int, str] = {}
    for c in checkpoints:
        anchor_hash[c["pruned_through_seq"]] = bytes.fromhex(c["last_pruned_hash"])
        retained.update(c["retained"])

    expected_seq: Optional[int] = None
    expected_prev: Optional[bytes] = None
    if from_seq and from_seq > 1:
        before = db.execute(_sql("SELECT hash FROM identity_security_events WHERE org_id = :o "
                                 "AND seq = :s"), {"o": org_id, "s": from_seq - 1}).first()
        if before is not None:
            expected_seq, expected_prev = from_seq, bytes(before[0])
        elif from_seq - 1 in anchor_hash:
            expected_seq, expected_prev = from_seq, anchor_hash[from_seq - 1]

    checked = 0
    last_seq = 0
    for row in _iter_rows(db, org_id, from_seq=from_seq or 0):
        seq = int(row["seq"])
        last_seq = seq
        checked += 1
        alg = int(row.get("hash_alg") or ALG_SHA256)
        if key is not None and alg != ALG_HMAC:
            broken = True                 # an unkeyed row in a keyed chain: never accepted (#13)
        else:
            broken = chain_hash(row["prev_hash"], row, alg=alg, key=key) != row["hash"]
        if not broken and seq <= pruned_through and expected_prev is None:
            # a row kept by a prune: it must be exactly the one the checkpoint recorded
            broken = retained.get(seq) != row["hash"].hex()
            if not broken:
                continue
        elif not broken:
            if expected_prev is None:
                if seq == 1:
                    broken = row["prev_hash"] != GENESIS_HASH
                else:
                    broken = anchor_hash.get(seq - 1) != row["prev_hash"]
            else:
                broken = seq != expected_seq or row["prev_hash"] != expected_prev
        if broken:
            return ChainVerification(False, org_id, checked, seq, first_break_seq=seq,
                                     verified_at=datetime.now(timezone.utc))
        expected_seq, expected_prev = seq + 1, row["hash"]
    # THE ANCHORS (#13): every published daily anchor must still be in the chain — a row with that
    # seq and that hash, or a pruned range a checkpoint accounts for. A chain cut back to before
    # an anchor (rows deleted from the end) breaks here even though what is left links up.
    for anchor_seq, anchor_hex in _anchors(db, org_id):
        if from_seq and anchor_seq < from_seq:
            continue
        if anchor_seq > last_seq:
            return ChainVerification(False, org_id, checked, last_seq, first_break_seq=last_seq + 1,
                                     verified_at=datetime.now(timezone.utc))
        if anchor_seq <= pruned_through and anchor_seq not in retained:
            if anchor_seq in anchor_hash and anchor_hash[anchor_seq].hex() != anchor_hex:
                return ChainVerification(False, org_id, checked, last_seq, first_break_seq=anchor_seq,
                                         verified_at=datetime.now(timezone.utc))
            continue
        stored = db.execute(_sql("SELECT hash FROM identity_security_events WHERE org_id = :o AND seq = :s"),
                            {"o": org_id, "s": anchor_seq}).first()
        if stored is None or bytes(stored[0]).hex() != anchor_hex:
            return ChainVerification(False, org_id, checked, last_seq, first_break_seq=anchor_seq,
                                     verified_at=datetime.now(timezone.utc))
    return ChainVerification(True, org_id, checked, last_seq,
                             verified_at=datetime.now(timezone.utc))


def _anchors(db: Any, org_id: str) -> list[tuple[int, str]]:
    """(seq, hash hex) of every daily anchor published for this org (the activity log)."""
    if not db.execute(_sql("SELECT to_regclass('events') IS NOT NULL")).scalar():
        return []
    rows = db.execute(_sql("SELECT data FROM events WHERE event_type = 'identity.audit_anchor' "
                           "AND data->>'org_id' = :o"), {"o": org_id}).scalars().all()
    out = []
    for data in rows:
        d = data if isinstance(data, dict) else json.loads(data or "{}")
        try:
            out.append((int(d["seq"]), str(d["hash"])))
        except (KeyError, TypeError, ValueError):
            continue
    return sorted(out)


def rekey(org_id: str, *, db: Any) -> int:
    """Once, at boot: re-hash the rows written before the keyed chain (hash_alg 1) with the chain
    key, IF their old chain verifies. Only their hash columns change (the table's trigger checks
    it), through identity_audit_rekey. Returns the number of rows re-keyed."""
    key = chain_key(org_id, db=db)
    if key is None:
        return 0
    if not db.execute(_sql("SELECT 1 FROM identity_security_events WHERE org_id = :o AND hash_alg = 1 LIMIT 1"),
                      {"o": org_id}).first():
        return 0
    db.execute(_sql("SELECT pg_advisory_xact_lock(:k)"), {"k": _lock_key(org_id)})
    rows = list(_iter_rows(db, org_id))
    prev = GENESIS_HASH
    seqs, prevs, hashes = [], [], []
    for row in rows:
        alg = int(row.get("hash_alg") or ALG_SHA256)
        if alg != ALG_SHA256:
            return 0                              # a mixed chain is not re-keyed: verify reports it
        if chain_hash(row["prev_hash"], row, alg=ALG_SHA256) != row["hash"]:
            return 0                              # a broken old chain is never laundered into a keyed one
        new = chain_hash(prev, row, alg=ALG_HMAC, key=key)
        seqs.append(int(row["seq"]))
        prevs.append(prev)
        hashes.append(new)
        prev = new
    if not seqs or seqs[0] != 1:
        return 0                                  # pruned history: left for an operator decision
    db.execute(_sql("SELECT identity_audit_rekey(:o, :s, :p, :h)"),
               {"o": org_id, "s": seqs, "p": prevs, "h": hashes})
    return len(seqs)


def head(org_id: str, *, db: Any) -> Optional[tuple[int, bytes]]:
    """The chain head (seq, hash): what a daily anchor publishes."""
    row = db.execute(_sql("SELECT seq, hash FROM identity_security_events WHERE org_id = :o "
                          "ORDER BY seq DESC LIMIT 1"), {"o": org_id}).first()
    return (int(row[0]), bytes(row[1])) if row else None


# ---- prune (Owner only, step-up; §8.1, A78) ----------------------------------------------------

@dataclass(frozen=True)
class PruneResult:
    pruned: int
    pruned_through_seq: Optional[int]
    checkpoint_seq: Optional[int]
    retained: int


def prune(org_id: str, *, before: datetime, db: Any, actor_principal_id: str,
          actor_kind: Optional[str] = None, ctx: Optional[AuthContext] = None) -> PruneResult:
    """Delete the events older than `before`, after writing an `audit.checkpoint` that holds the
    hash of the pruned range, so the chain still verifies. `bootstrap.claimed` and earlier
    checkpoints are kept (KEEP_ON_PRUNE). The DELETE happens only inside identity_audit_prune."""
    db.execute(_sql("SELECT pg_advisory_xact_lock(:k)"), {"k": _lock_key(org_id)})
    newest_kept = db.execute(_sql(
        "SELECT min(seq) FROM identity_security_events WHERE org_id = :o AND ts >= :b"),
        {"o": org_id, "b": before}).scalar()
    upper = db.execute(_sql(
        "SELECT max(seq) FROM identity_security_events WHERE org_id = :o"
        + (" AND seq < :n" if newest_kept is not None else "")),
        {"o": org_id, "n": newest_kept}).scalar()
    if upper is None:
        return PruneResult(0, None, None, 0)
    rows = db.execute(_sql(
        "SELECT seq, hash, event_type FROM identity_security_events WHERE org_id = :o "
        "AND seq <= :u ORDER BY seq"), {"o": org_id, "u": upper}).all()
    doomed = [r for r in rows if r[2] not in KEEP_ON_PRUNE]
    if not doomed:
        return PruneResult(0, None, None, len(rows))
    digest = hashlib.sha256(b"".join(bytes(r[1]) for r in rows)).hexdigest()
    last_hash = bytes(rows[-1][1]).hex()
    retained = {str(r[0]): bytes(r[1]).hex() for r in rows if r[2] in KEEP_ON_PRUNE}
    details = {"pruned_from_seq": int(rows[0][0]), "pruned_through_seq": int(upper),
               "pruned_count": len(doomed), "last_pruned_hash": last_hash,
               "range_digest": digest, "retained": retained,
               "before": before.astimezone(timezone.utc).isoformat()}
    if ctx is not None:
        event = SecurityEvent.from_context(ctx, "audit.checkpoint", Outcome.INFO, details=details)
    else:
        event = SecurityEvent(org_id=org_id, event_type="audit.checkpoint", outcome=Outcome.INFO,
                              actor_principal_id=actor_principal_id, actor_kind=actor_kind,
                              details=details)
    checkpoint = record(event, db=db)
    # The DELETE runs inside identity_audit_prune, as boss_audit_owner: it deletes only the range
    # the checkpoint just written names. No session switch exists for an app session to set (#13).
    db.execute(_sql("SELECT identity_audit_prune(:o, :u, :keep)"),
               {"o": org_id, "u": upper, "keep": sorted(KEEP_ON_PRUNE)})
    return PruneResult(len(doomed), int(upper), checkpoint.seq, len(retained))


# ---- read API and export -------------------------------------------------------------------------

def to_public(row: Mapping[str, Any]) -> dict[str, Any]:
    """A row as the API and export show it (hashes in hex, ts ISO)."""
    out = {k: row.get(k) for k in ("id",) + HASHED_FIELDS}
    ts = row.get("ts")
    out["ts"] = ts.isoformat() if isinstance(ts, datetime) else ts
    for key in ("prev_hash", "hash"):
        value = row.get(key)
        out[key] = bytes(value).hex() if value is not None else None
    out["hash_alg"] = int(row.get("hash_alg") or ALG_SHA256)
    return out


def export(org_id: str, *, db: Any, ctx: Optional[AuthContext] = None,
           actor_principal_id: Optional[str] = None, actor_kind: Optional[str] = None,
           since: Optional[datetime] = None, until: Optional[datetime] = None,
           limit: int = 100_000) -> dict[str, Any]:
    """The export bundle: events in range, oldest first, at most `limit` (default 100_000).

    `truncated` is true when that query returned `limit` rows. A truncated bundle is not a
    proof the range was whole: the cap may have cut it. The chain verification and the head
    anchor describe the stored chain, which can extend past the rows in the bundle. Writes
    `audit.exported` in the same transaction (no export without its record). That new row is
    not one of the exported events."""
    verification = verify_chain(org_id, db=db)
    where = ["org_id = :o"]
    params: dict[str, Any] = {"o": org_id, "n": int(limit)}
    if since:
        where.append("ts >= :since")
        params["since"] = since
    if until:
        where.append("ts < :until")
        params["until"] = until
    rows = db.execute(_sql(_SELECT + " WHERE " + " AND ".join(where) + " ORDER BY seq LIMIT :n"),
                      params).mappings().all()
    events = [to_public(row_from_db(r)) for r in rows]
    # Hitting the cap is not proof nothing followed it. Exactly `limit` rows and "more existed"
    # look the same from this query, so the bundle says it was cut.
    truncated = len(rows) == int(limit)
    top = head(org_id, db=db)
    details = {"count": len(events), "since": since.isoformat() if since else None,
               "until": until.isoformat() if until else None, "chain_ok": verification.ok,
               "head_seq": top[0] if top else None}
    event = (SecurityEvent.from_context(ctx, "audit.exported", Outcome.SUCCESS, details=details)
             if ctx is not None else
             SecurityEvent(org_id=org_id, event_type="audit.exported", outcome=Outcome.SUCCESS,
                           actor_principal_id=actor_principal_id, actor_kind=actor_kind,
                           details=details))
    record(event, db=db)
    return {
        "org_id": org_id,
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "format": "boss-identity-audit/1",
        "hash": "hash_alg 2: hmac_sha256(org chain key, prev_hash || canonical_json(row)) — re-verify with "
                "the chain key (vault); hash_alg 1: sha256(prev_hash || canonical_json(row)); canonical_json = "
                "HASHED_FIELDS, sorted keys, no whitespace, UTF-8, ts ISO-8601 UTC with microseconds",
        "verification": {"ok": verification.ok, "checked": verification.checked,
                         "last_seq": verification.last_seq,
                         "first_break_seq": verification.first_break_seq},
        "anchor": {"seq": top[0], "hash": top[1].hex()} if top else None,
        "truncated": truncated,
        "notice": (
            "A truncated bundle is not a proof the range was whole."
            if truncated else
            "This bundle returned fewer rows than the limit, so the cap did not cut the range."
        ),
        "events": events,
    }


def daily_anchor(org_id: str, *, db: Any, project_id: Optional[str] = None,
                 now: Optional[datetime] = None) -> Optional[dict[str, Any]]:
    """Publish today's chain head into the activity log (`events`), once per day (§8.1). A later
    truncation of the chain is visible against the anchors."""
    top = head(org_id, db=db)
    if top is None:
        return None
    now = now or datetime.now(timezone.utc)
    day = now.date().isoformat()
    if project_id is None:
        try:
            from ..config import get_settings
            project_id = get_settings().default_project_id
        except Exception:  # noqa: BLE001
            return None
    exists = db.execute(_sql("SELECT 1 FROM projects WHERE id = :p"), {"p": project_id}).first()
    if not exists:
        return None
    already = db.execute(_sql(
        "SELECT 1 FROM events WHERE project_id = :p AND event_type = 'identity.audit_anchor' "
        "AND data->>'day' = :d AND data->>'org_id' = :o"),
        {"p": project_id, "d": day, "o": org_id}).first()
    anchor = {"org_id": org_id, "day": day, "seq": top[0], "hash": top[1].hex()}
    if already:
        return anchor
    from .ids import new_id
    db.execute(_sql(
        "INSERT INTO events (id, project_id, event_type, actor, entity_type, entity_id, data) "
        "VALUES (:id, :p, 'identity.audit_anchor', 'sys_identity', 'identity_security_events', "
        ":o, CAST(:data AS JSONB))"),
        {"id": new_id("evt"), "p": project_id, "o": org_id, "data": json.dumps(anchor)})
    return anchor


def last_verified(org_id: str, *, db: Any) -> Optional[dict[str, Any]]:
    """The most recent `audit.verified` event (posture: "the audit chain verified at")."""
    row = db.execute(_sql(
        "SELECT ts, outcome, details FROM identity_security_events WHERE org_id = :o "
        "AND event_type = 'audit.verified' ORDER BY seq DESC LIMIT 1"), {"o": org_id}
    ).mappings().first()
    if not row:
        return None
    return {"at": row["ts"], "ok": row["outcome"] == Outcome.SUCCESS.value,
            "details": row["details"]}


def redact(value: Any) -> Any:
    """The ONE redaction filter (IDENTITY.md §8.3), also installed at the logging root: drops
    Authorization/Cookie/X-Boss-CSRF, keys matching token|secret|password|code|assertion|credential,
    BOSS key shapes and JWT shapes (A80). Implementation: identity/redaction.py."""
    return redaction.redact(value)


# Any process that can write a security event redacts its logs too.
redaction.install()
