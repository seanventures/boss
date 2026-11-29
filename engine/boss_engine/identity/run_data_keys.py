"""Run data keys: one data key per run, wrapped by a master key, rotated without downtime
(BOSSAPP-1522, docs/design/RUN_DATA_ENCRYPTION.md).

ONLY THIS MODULE UNWRAPS A RUN DATA KEY. A test fails if any other module calls a provider's
`unwrap` or imports `_unwrap`. There is never a plaintext fallback.

How a run's data is protected
-----------------------------
    master key   held by a provider (key_providers.py): a file keyring by default, or Vault
                 Transit / AWS KMS / GCP KMS / Azure Key Vault. Named, per version, in
                 run_data_master_keys; exactly one is `active`.
    data key     32 random bytes per SCOPE (a workflow run, a code task run, an agent run, a
                 conversation), in run_data_keys: `wrapped` by the master key with
                 key_aad = "rdk" ‖ scope_kind ‖ scope_id ‖ project_id, plus
                 `binding` = HMAC-SHA256(data key, label ‖ key_aad)[:16], checked after every
                 unwrap — so a wrapped key copied to another run fails even on a provider that
                 has no AAD of its own (Azure Key Vault).
    a value      seal(): 0x01 ‖ nonce(12) ‖ AES-256-GCM(data key, value,
                 aad = table ‖ column ‖ row_id ‖ project_id) — a ciphertext moved to another
                 row, column or project fails to open.

Rotation (`rotate` → `rewrap_batch`… → `retire_drained`) re-wraps DATA KEYS only; the data
ciphertexts never change, so a rotation over millions of rows touches one small row per run.
Reads keep working throughout: a row names the master key version that wrapped it, and that
version stays usable until no row needs it.

Unwrapped data keys are cached in a BOUNDED, expiring LRU (CACHE_MAX entries, CACHE_TTL_S), so a
run's reads do not call the KMS per value and a short KMS outage does not stop a running build.
"""
from __future__ import annotations

import contextlib
import hashlib
import hmac
import logging
import os
import secrets
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Optional

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from . import key_providers as kp

log = logging.getLogger(__name__)

SEPARATOR = b"\x1f"
SCOPE_KINDS = ("workflow_run", "code_task_run", "agent_run", "conversation")
_BIND_LABEL = b"BOSS-RUNDATA-BIND-v1"
_SEALED_VERSION = b"\x01"

CACHE_MAX = 512          # 512 × ~200 bytes: a bounded few hundred KB at most
CACHE_TTL_S = 300.0
REWRAP_BATCH = 200


class RunDataKeyError(Exception):
    """A stable, secret-free `code`. Never carries a key, a value or a provider's response."""

    def __init__(self, code: str, *, transient: bool = False):
        super().__init__(code)
        self.code = code
        self.transient = transient


# ---- AAD ---------------------------------------------------------------------------------------------

def _join(*parts: str) -> bytes:
    for part in parts:
        if SEPARATOR.decode() in part:
            raise ValueError("AAD components cannot contain the separator")
    return SEPARATOR.join(p.encode("utf-8") for p in parts)


def key_aad(scope_kind: str, scope_id: str, project_id: str) -> bytes:
    if scope_kind not in SCOPE_KINDS:
        raise ValueError(f"unknown scope kind {scope_kind!r}")
    if not scope_id or not project_id:
        raise ValueError("a data key needs its scope id and project")
    return _join("rdk", scope_kind, scope_id, project_id)


def data_aad(table: str, column: str, row_id: str, project_id: str) -> bytes:
    if not (table and column and row_id and project_id):
        raise ValueError("a sealed value needs its table, column, row and project")
    return _join(table, column, row_id, project_id)


def _binding(dek: bytes, aad: bytes) -> bytes:
    return hmac.new(dek, _BIND_LABEL + aad, hashlib.sha256).digest()[:16]


# ---- the data key ------------------------------------------------------------------------------------

@dataclass(frozen=True)
class DataKey:
    id: str
    scope_kind: str
    scope_id: str
    project_id: str
    master_key_id: str
    _key: bytes = field(repr=False)


def seal(key: DataKey, plaintext: bytes, *, table: str, column: str, row_id: str) -> bytes:
    nonce = secrets.token_bytes(12)
    return _SEALED_VERSION + nonce + AESGCM(key._key).encrypt(
        nonce, plaintext, data_aad(table, column, row_id, key.project_id))


def open_sealed(key: DataKey, blob: bytes, *, table: str, column: str, row_id: str) -> bytes:
    blob = bytes(blob)
    if len(blob) < 29 or blob[:1] != _SEALED_VERSION:
        raise RunDataKeyError("not_sealed")
    try:
        return AESGCM(key._key).decrypt(blob[1:13], blob[13:], data_aad(table, column, row_id, key.project_id))
    except Exception:  # noqa: BLE001 — InvalidTag: a moved, tampered or foreign ciphertext
        raise RunDataKeyError("open_failed") from None


# ---- providers by registry row -----------------------------------------------------------------------

class Keyring:
    """The providers the registry's master keys need, built from configuration on first use.
    Holds no key material of its own (a file provider holds its keyring's keys, privately)."""

    def __init__(self, *, environ: Optional[Mapping[str, str]] = None,
                 factory: Optional[Callable[..., kp.MasterKeyProvider]] = None):
        self._environ = environ
        self._factory = factory or kp.build_provider
        self._providers: dict[tuple[str, str], kp.MasterKeyProvider] = {}
        self._lock = threading.Lock()

    def provider(self, kind: str, key_ref: Optional[str]) -> kp.MasterKeyProvider:
        k = (kind, key_ref or "")
        with self._lock:
            found = self._providers.get(k)
        if found is not None:
            return found
        built = self._factory(kind, key_ref, environ=self._environ)
        with self._lock:
            return self._providers.setdefault(k, built)

    def configured(self) -> kp.MasterKeyProvider:
        return self.provider(kp.configured_provider_kind(self._environ), None)


_default_keyring: Optional[Keyring] = None
_default_lock = threading.Lock()


def default_keyring() -> Keyring:
    global _default_keyring
    with _default_lock:
        if _default_keyring is None:
            _default_keyring = Keyring()
        return _default_keyring


# ---- the cache ---------------------------------------------------------------------------------------

_cache: "OrderedDict[tuple[str, str], tuple[float, DataKey]]" = OrderedDict()
_cache_lock = threading.Lock()


def _cache_get(scope: tuple[str, str]) -> Optional[DataKey]:
    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get(scope)
        if hit is None:
            return None
        if hit[0] < now:
            _cache.pop(scope, None)
            return None
        _cache.move_to_end(scope)
        return hit[1]


def _cache_put(key: DataKey) -> None:
    with _cache_lock:
        _cache[(key.scope_kind, key.scope_id)] = (time.monotonic() + CACHE_TTL_S, key)
        _cache.move_to_end((key.scope_kind, key.scope_id))
        while len(_cache) > CACHE_MAX:
            _cache.popitem(last=False)


def forget(scope_kind: Optional[str] = None, scope_id: Optional[str] = None) -> None:
    """Drop cached data keys: one scope (a deleted run), or all (tests, a retired key)."""
    with _cache_lock:
        if scope_kind is None:
            _cache.clear()
        else:
            _cache.pop((scope_kind, scope_id or ""), None)


def cache_size() -> int:
    with _cache_lock:
        return len(_cache)


# ---- the registry ------------------------------------------------------------------------------------

def _active(db: Any, *, for_update: bool = False) -> Optional[dict[str, Any]]:
    from sqlalchemy import text

    row = db.execute(text("SELECT master_key_id, provider, key_ref, status FROM run_data_master_keys "
                          "WHERE status = 'active'" + (" FOR UPDATE" if for_update else ""))).mappings().first()
    return dict(row) if row else None


def _master(db: Any, master_key_id: str) -> dict[str, Any]:
    from sqlalchemy import text

    row = db.execute(text("SELECT master_key_id, provider, key_ref, status FROM run_data_master_keys "
                          "WHERE master_key_id = :m"), {"m": master_key_id}).mappings().first()
    if row is None:
        raise RunDataKeyError("unknown_master_key")
    return dict(row)


def _register(db: Any, master_key_id: str, provider: str, key_ref: str, status: str) -> None:
    from sqlalchemy import text

    db.execute(text("INSERT INTO run_data_master_keys (master_key_id, provider, key_ref, status) "
                    "VALUES (:m, :p, :r, :s) ON CONFLICT (master_key_id) DO UPDATE "
                    "SET status = EXCLUDED.status, retired_at = NULL"),
               {"m": master_key_id, "p": provider, "r": key_ref, "s": status})


def _lock_registry(db: Any) -> None:
    from sqlalchemy import text

    db.execute(text("SELECT pg_advisory_xact_lock(hashtext('run_data_master_keys'))"))


def _audit(db: Any, event_type: str, *, target_id: str, details: dict[str, Any],
           actor_principal_id: str = "sys_host_cli", failure: bool = False) -> None:
    from sqlalchemy import text

    from . import audit

    orgs = db.execute(text("SELECT id FROM orgs ORDER BY id LIMIT 1")).scalars().all()
    for org in orgs:
        audit.record(audit.SecurityEvent(
            org_id=org, event_type=event_type,
            outcome=audit.Outcome.FAILURE if failure else audit.Outcome.SUCCESS,
            actor_principal_id=actor_principal_id, actor_kind="system", target_type="run_data_key",
            target_id=target_id, details=details), db=db)


def ensure_active_master_key(db: Any, keyring: Optional[Keyring] = None) -> str:
    """The boot step: the active master key's id. On FIRST USE (no master key registered and no
    data key yet) registers the configured provider's current key — creating the first file key
    when the provider is the file keyring and it is empty — and audits it. Never switches an
    install that already has an active key to another one: that is `rotate`."""
    from sqlalchemy import text

    keyring = keyring or default_keyring()
    active = _active(db)
    if active is not None:
        provider = keyring.provider(active["provider"], active["key_ref"])
        if active["provider"] == "file" and active["master_key_id"] not in provider.key_ids():  # type: ignore[attr-defined]
            raise RunDataKeyError("master_key_file_missing")
        return active["master_key_id"]
    _lock_registry(db)
    active = _active(db)
    if active is not None:
        return active["master_key_id"]
    if int(db.execute(text("SELECT count(*) FROM run_data_keys")).scalar_one()):
        raise RunDataKeyError("data_keys_without_master_key")
    kind = kp.configured_provider_kind(keyring._environ)
    if kind == "file":
        directory = (keyring._environ if keyring._environ is not None else os.environ).get(
            kp.KEYRING_DIR_ENV) or kp.DEFAULT_KEYRING_DIR
        existing = kp.FileKeyProvider(directory)
        key_id = existing.key_ids()[0] if len(existing.key_ids()) == 1 else None
        if not existing.key_ids():
            key_id = kp.create_file_key(directory)
            log.warning("[run-data] FIRST USE: created the run data key file in %s. Back it up with "
                        "the database; without it no encrypted run data can be read.", directory)
        if key_id is None:
            raise RunDataKeyError("keyring_has_no_active_key")
        provider = keyring.provider("file", key_id)
    else:
        provider = keyring.configured()
    _canary(provider)
    master_key_id = provider.current_key_id()
    _register(db, master_key_id, provider.kind, provider.key_ref(), "active")
    _audit(db, "run_data.master_key_registered", target_id=master_key_id,
           details={"provider": provider.kind})
    return master_key_id


def _canary(provider: kp.MasterKeyProvider) -> None:
    """A wrap → unwrap round trip on a throwaway key, so a provider that cannot unwrap what it
    wraps (wrong permissions, a disabled key) is refused BEFORE it becomes the active key."""
    probe = secrets.token_bytes(32)
    probe_aad = _join("rdk", "canary", secrets.token_hex(8), "canary")
    try:
        if _unwrap(provider, provider.wrap(probe, probe_aad), probe_aad) != probe:
            raise RunDataKeyError("canary_mismatch")
    except kp.KeyProviderError as exc:
        raise RunDataKeyError(f"canary_failed:{exc.code}", transient=exc.transient) from None


def _unwrap(provider: kp.MasterKeyProvider, wrapped: kp.WrappedKey, aad: bytes) -> bytes:
    """Private. The ONE call site of a provider's unwrap (enforced by a test)."""
    return provider.unwrap(wrapped, aad)


# ---- getting a run's data key ------------------------------------------------------------------------

def _new_data_key_id() -> str:
    return "rdk_" + secrets.token_hex(13)


def _open_row(db: Any, row: Mapping[str, Any], keyring: Keyring) -> DataKey:
    master = _master(db, row["master_key_id"])
    provider = keyring.provider(master["provider"], master["key_ref"])
    aad = key_aad(row["scope_kind"], row["scope_id"], row["project_id"])
    try:
        dek = _unwrap(provider, kp.WrappedKey(master["provider"], row["master_key_id"], bytes(row["wrapped"])), aad)
    except kp.KeyProviderError as exc:
        raise RunDataKeyError(f"unwrap_failed:{exc.code}", transient=exc.transient) from None
    if len(dek) != 32 or not hmac.compare_digest(_binding(dek, aad), bytes(row["binding"])):
        raise RunDataKeyError("binding_mismatch")
    return DataKey(row["id"], row["scope_kind"], row["scope_id"], row["project_id"], row["master_key_id"], dek)


_ROW = "id, project_id, scope_kind, scope_id, master_key_id, wrapped, binding"


def data_key(db: Any, *, scope_kind: str, scope_id: str, project_id: str, create: bool = True,
             keyring: Optional[Keyring] = None) -> Optional[DataKey]:
    """The scope's data key, created on first write (`create`). Two writers racing for a new run
    both end with the SAME key: the insert is ON CONFLICT DO NOTHING and the loser re-reads.
    Returns None only when `create` is False and the scope has no key (nothing was sealed)."""
    from sqlalchemy import text

    keyring = keyring or default_keyring()
    aad = key_aad(scope_kind, scope_id, project_id)
    cached = _cache_get((scope_kind, scope_id))
    if cached is not None and cached.project_id == project_id:
        return cached
    row = db.execute(text(f"SELECT {_ROW} FROM run_data_keys WHERE scope_kind = :k AND scope_id = :s"),
                     {"k": scope_kind, "s": scope_id}).mappings().first()
    if row is None:
        if not create:
            return None
        active = _active(db)
        if active is None:
            ensure_active_master_key(db, keyring)
            active = _active(db)
        provider = keyring.provider(active["provider"], active["key_ref"])
        dek = secrets.token_bytes(32)
        try:
            wrapped = provider.wrap(dek, aad)
        except kp.KeyProviderError as exc:
            raise RunDataKeyError(f"wrap_failed:{exc.code}", transient=exc.transient) from None
        if wrapped.master_key_id != active["master_key_id"]:
            _follow_provider_version(db, active, wrapped.master_key_id)
        db.execute(text("INSERT INTO run_data_keys (id, project_id, scope_kind, scope_id, master_key_id, "
                        "wrapped, binding) VALUES (:id, :p, :k, :s, :m, :w, :b) "
                        "ON CONFLICT (scope_kind, scope_id) DO NOTHING"),
                   {"id": _new_data_key_id(), "p": project_id, "k": scope_kind, "s": scope_id,
                    "m": wrapped.master_key_id, "w": wrapped.blob, "b": _binding(dek, aad)})
        row = db.execute(text(f"SELECT {_ROW} FROM run_data_keys WHERE scope_kind = :k AND scope_id = :s"),
                         {"k": scope_kind, "s": scope_id}).mappings().first()
    if row["project_id"] != project_id:
        raise RunDataKeyError("scope_in_another_project")
    key = _open_row(db, row, keyring)
    _cache_put(key)
    return key


def _follow_provider_version(db: Any, active: Mapping[str, Any], new_id: str) -> None:
    """The provider wrapped under a NEWER version of the same key than the registry's active one
    (Transit `rotate`, a GCP primary version or an Azure key version changed in the provider's
    own console). Register it as active and the old one as retiring: the re-wrap then moves
    the older rows, exactly as a rotation started from BOSS would."""
    _lock_registry(db)
    current = _active(db, for_update=True)
    if current is None or current["master_key_id"] == new_id:
        return
    from sqlalchemy import text

    db.execute(text("UPDATE run_data_master_keys SET status = 'retiring' WHERE master_key_id = :m"),
               {"m": current["master_key_id"]})
    _register(db, new_id, active["provider"], active["key_ref"], "active")
    _audit(db, "run_data.master_key_rotated", target_id=new_id,
           details={"from": current["master_key_id"], "to": new_id, "provider": active["provider"],
                    "by": "provider"})


# ---- rotation ----------------------------------------------------------------------------------------

def rotate(db: Any, *, to_provider: Optional[str] = None, to_key_ref: Optional[str] = None,
           mint: bool = False, keyring: Optional[Keyring] = None,
           actor_principal_id: str = "sys_host_cli") -> str:
    """Make a new master key the active one; returns its id. Nothing is re-wrapped here (that is
    `rewrap_batch`, in the background, resumable), so this is quick and needs no downtime:
    new data keys are wrapped under the new key at once and old ones keep unwrapping under
    theirs. `mint` asks the provider for a new key (file: a new key file in the keyring;
    vault-transit: Transit `rotate`); otherwise `to_key_ref` names the target key. The new key
    must pass a wrap/unwrap round trip first."""
    from sqlalchemy import text

    keyring = keyring or default_keyring()
    _lock_registry(db)
    old = _active(db, for_update=True)
    if old is None:
        raise RunDataKeyError("no_active_master_key")
    kind = to_provider or old["provider"]
    if kind not in kp.PROVIDERS:
        raise RunDataKeyError("unknown_provider")
    if mint:
        if kind == "file":
            directory = (keyring._environ if keyring._environ is not None else os.environ).get(
                kp.KEYRING_DIR_ENV) or kp.DEFAULT_KEYRING_DIR
            target = keyring.provider("file", kp.create_file_key(directory))
        elif kind == "vault-transit":
            target = keyring.provider(kind, to_key_ref or (old["key_ref"] if old["provider"] == kind else None))
            try:
                target.rotate()  # type: ignore[attr-defined]
            except kp.KeyProviderError as exc:
                raise RunDataKeyError(f"mint_failed:{exc.code}", transient=exc.transient) from None
        else:
            raise RunDataKeyError("mint_not_supported")
    else:
        target = keyring.provider(kind, to_key_ref)
    _canary(target)
    try:
        new_id = target.current_key_id()
    except kp.KeyProviderError as exc:
        raise RunDataKeyError(f"target_unavailable:{exc.code}", transient=exc.transient) from None
    if new_id == old["master_key_id"]:
        raise RunDataKeyError("same_key")
    db.execute(text("UPDATE run_data_master_keys SET status = 'retiring' WHERE master_key_id = :m"),
               {"m": old["master_key_id"]})
    _register(db, new_id, target.kind, target.key_ref(), "active")
    pending = int(db.execute(text("SELECT count(*) FROM run_data_keys WHERE master_key_id <> :m"),
                             {"m": new_id}).scalar_one())
    _audit(db, "run_data.master_key_rotated", target_id=new_id, actor_principal_id=actor_principal_id,
           details={"from": old["master_key_id"], "to": new_id, "provider": target.kind,
                    "data_keys_to_rewrap": pending})
    return new_id


@dataclass
class RewrapResult:
    rewrapped: int = 0
    failed: int = 0
    stalled: Optional[str] = None     # a transient provider failure stopped this batch


def rewrap_batch(db: Any, *, limit: int = REWRAP_BATCH, keyring: Optional[Keyring] = None) -> RewrapResult:
    """Re-wrap up to `limit` data keys that are not under the active master key, in the caller's
    transaction. SKIP LOCKED: two workers never take the same rows, and a run creating its key
    is never blocked. Resumable by construction — the rows that still need it are the state. A
    row the old key cannot unwrap (tampered, its key file gone) is marked `rewrap_error` and
    audited, never retried in a loop; an unreachable provider stops the batch (`stalled`)."""
    from sqlalchemy import text

    keyring = keyring or default_keyring()
    active = _active(db)
    if active is None:
        return RewrapResult()
    target = keyring.provider(active["provider"], active["key_ref"])
    rows = db.execute(text(f"SELECT {_ROW} FROM run_data_keys WHERE master_key_id <> :m "
                           "AND rewrap_error IS NULL ORDER BY id LIMIT :n FOR UPDATE SKIP LOCKED"),
                      {"m": active["master_key_id"], "n": int(limit)}).mappings().all()
    result = RewrapResult()
    for row in rows:
        try:
            key = _open_row(db, row, keyring)
            aad = key_aad(row["scope_kind"], row["scope_id"], row["project_id"])
            try:
                wrapped = target.wrap(key._key, aad)
            except kp.KeyProviderError as exc:
                raise RunDataKeyError(f"wrap_failed:{exc.code}", transient=exc.transient) from None
        except RunDataKeyError as exc:
            if exc.transient:
                result.stalled = exc.code
                break
            db.execute(text("UPDATE run_data_keys SET rewrap_error = :e WHERE id = :id"),
                       {"e": exc.code, "id": row["id"]})
            _audit(db, "run_data.decrypt_failed", target_id=row["id"], failure=True,
                   details={"reason": exc.code, "master_key_id": row["master_key_id"], "critical": True})
            result.failed += 1
            continue
        db.execute(text("UPDATE run_data_keys SET wrapped = :w, master_key_id = :m, rewrapped_at = now() "
                        "WHERE id = :id"), {"w": wrapped.blob, "m": wrapped.master_key_id, "id": row["id"]})
        result.rewrapped += 1
    return result


def rewrap_all(begin: Callable[[], contextlib.AbstractContextManager], *, batch: int = REWRAP_BATCH,
               keyring: Optional[Keyring] = None, max_batches: Optional[int] = None) -> RewrapResult:
    """Run batches, each in its OWN transaction (`begin()` yields a connection), until nothing is
    left, a batch stalls, or `max_batches`. A crash loses at most the batch in flight."""
    total = RewrapResult()
    batches = 0
    while max_batches is None or batches < max_batches:
        with begin() as db:
            step = rewrap_batch(db, limit=batch, keyring=keyring)
        batches += 1
        total.rewrapped += step.rewrapped
        total.failed += step.failed
        if step.stalled:
            total.stalled = step.stalled
            break
        if step.rewrapped + step.failed == 0:
            break
    return total


def retire_drained(db: Any, *, actor_principal_id: str = "sys_host_cli") -> list[str]:
    """Mark `retiring` master keys that no data key needs any more as `retired`; returns them. A
    key some rows still need (unwrap errors included) stays `retiring` and readable."""
    from sqlalchemy import text

    _lock_registry(db)
    done = db.execute(text(
        "UPDATE run_data_master_keys m SET status = 'retired', retired_at = now() "
        "WHERE m.status = 'retiring' AND NOT EXISTS "
        "(SELECT 1 FROM run_data_keys k WHERE k.master_key_id = m.master_key_id) "
        "RETURNING m.master_key_id")).scalars().all()
    for master_key_id in done:
        _audit(db, "run_data.master_key_retired", target_id=master_key_id,
               actor_principal_id=actor_principal_id, details={})
    return list(done)


def status(db: Any) -> dict[str, Any]:
    """What `boss identity run-data-keys status` prints: per master key, its provider, state and
    how many data keys it wraps, and how many could not be re-wrapped. Ids only, no material."""
    from sqlalchemy import text

    rows = db.execute(text(
        "SELECT m.master_key_id, m.provider, m.status, m.created_at, m.retired_at, "
        "count(k.id) AS data_keys, count(k.id) FILTER (WHERE k.rewrap_error IS NOT NULL) AS errors "
        "FROM run_data_master_keys m LEFT JOIN run_data_keys k ON k.master_key_id = m.master_key_id "
        "GROUP BY m.master_key_id ORDER BY m.created_at")).mappings().all()
    keys = [dict(r) for r in rows]
    active = next((k["master_key_id"] for k in keys if k["status"] == "active"), None)
    pending = sum(k["data_keys"] for k in keys if k["master_key_id"] != active)
    return {"active": active, "master_keys": keys, "to_rewrap": pending,
            "rotation_in_progress": any(k["status"] == "retiring" for k in keys)}


__all__ = [
    "CACHE_MAX", "CACHE_TTL_S", "SCOPE_KINDS", "DataKey", "Keyring", "RewrapResult", "RunDataKeyError",
    "cache_size", "data_aad", "data_key", "default_keyring", "ensure_active_master_key", "forget",
    "key_aad", "open_sealed", "retire_drained", "rewrap_all", "rewrap_batch", "rotate", "seal", "status",
]
