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

Lock order (one order everywhere, so nothing deadlocks):
    writers of data keys (create, re-wrap)   active master row FOR SHARE
    registry changes (rotate, promote)        advisory lock → active row FOR UPDATE → others
    retire                                    advisory lock → retiring rows FOR UPDATE → check
A data key is only ever written under a master row its writer holds FOR SHARE while active, and
a rotation cannot mark that row `retiring` until the writer commits — so a key cannot be retired
while a row is being written under it. A newer provider-side version a writer meets (Transit
`rotate`, a new GCP primary, a retargeted AWS alias) is registered `pending` and promoted by the
next registry change, never switched inside the writer's transaction.

Failures, as key_providers.py classes them: only a ROW-SPECIFIC refusal (a wrong binding, a
blob the provider will not open under this AAD) marks a row `rewrap_error`. A provider-wide
refusal or an unreachable provider STALLS the re-wrap with nothing marked.

Unwrapped data keys are cached in a BOUNDED, expiring LRU (CACHE_MAX entries, CACHE_TTL_S), so a
run's reads do not call the KMS per value and a short KMS outage does not stop a running build.
Python cannot zero a `bytes` object; a data key lives in memory until the cache drops it and the
garbage collector frees it (design §6).
"""
from __future__ import annotations

import contextlib
import hashlib
import hmac
import logging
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
SCOPE_KINDS = ("workflow_run", "code_task_run", "agent_run", "conversation", "install")
#: The project a per-install key (scope `install`) is filed under: no real project has this id.
INSTALL_PROJECT = "_install"
_BIND_LABEL = b"BOSS-RUNDATA-BIND-v1"
_SEALED_VERSION = b"\x01"

#: Seal the columns that are wired (services/build_files.py, trace_payloads.py) and run the
#: background migration. Off: nothing is sealed; a row sealed earlier stays readable.
ENCRYPTION_ENV = "BOSS_RUN_DATA_ENCRYPTION"
#: The recovery flag (design §14 Q5): start without the run data key — every content read and
#: every sealed write is refused, never answered from plaintext — so an operator can see the runs
#: while restoring the key. Set it only for that.
METADATA_ONLY_ENV = "BOSS_RUN_DATA_METADATA_ONLY"


def _truthy(value: Optional[str]) -> bool:
    return (value or "").strip().lower() in ("1", "on", "true", "yes")


def encryption_on(environ: Optional[Mapping[str, str]] = None) -> bool:
    import os

    return _truthy((os.environ if environ is None else environ).get(ENCRYPTION_ENV))


def metadata_only(environ: Optional[Mapping[str, str]] = None) -> bool:
    import os

    return _truthy((os.environ if environ is None else environ).get(METADATA_ONLY_ENV))


CACHE_MAX = 512          # 512 × ~200 bytes: a bounded few hundred KB at most
CACHE_TTL_S = 300.0
REWRAP_BATCH = 200


class RunDataKeyError(Exception):
    """A stable, secret-free `code`. Never carries a key, a value or a provider's response.
    `transient`: asking again may work. `row_specific`: this one row is unreadable (and only
    then may a re-wrap mark it); otherwise the provider or configuration is at fault."""

    def __init__(self, code: str, *, transient: bool = False, row_specific: bool = False):
        super().__init__(code)
        self.code = code
        self.transient = transient
        self.row_specific = row_specific


def _from_provider(prefix: str, exc: kp.KeyProviderError) -> RunDataKeyError:
    return RunDataKeyError(f"{prefix}:{exc.code}", transient=exc.transient, row_specific=exc.row_specific)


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
        raise RunDataKeyError("not_sealed", row_specific=True)
    try:
        return AESGCM(key._key).decrypt(blob[1:13], blob[13:], data_aad(table, column, row_id, key.project_id))
    except Exception:  # noqa: BLE001 — InvalidTag: a moved, tampered or foreign ciphertext
        raise RunDataKeyError("open_failed", row_specific=True) from None


# ---- providers by registry row -----------------------------------------------------------------------

class Keyring:
    """The providers the registry's master keys need, built from configuration on first use.
    Holds no key material of its own (a file provider holds its keyring's keys, privately)."""

    def __init__(self, *, environ: Optional[Mapping[str, str]] = None,
                 factory: Optional[Callable[..., kp.MasterKeyProvider]] = None):
        self.environ = environ
        self._factory = factory or kp.build_provider
        self._providers: dict[tuple[str, str], kp.MasterKeyProvider] = {}
        self._lock = threading.Lock()

    def provider(self, kind: str, key_ref: Optional[str]) -> kp.MasterKeyProvider:
        """Raises RunDataKeyError (never a provider error): a misconfigured or disallowed key is
        a provider-wide failure, not a row's."""
        k = (kind, key_ref or "")
        with self._lock:
            found = self._providers.get(k)
        if found is not None:
            return found
        try:
            built = self._factory(kind, key_ref, environ=self.environ)
        except kp.KeyProviderError as exc:
            raise _from_provider("provider", exc) from None
        with self._lock:
            return self._providers.setdefault(k, built)

    def configured_kind(self) -> str:
        try:
            return kp.configured_provider_kind(self.environ)
        except kp.KeyProviderError as exc:
            raise _from_provider("provider", exc) from None

    def keyring_dir(self) -> str:
        return kp.keyring_dir(self.environ)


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

_MASTER = "master_key_id, provider, key_ref, status"


def _active(db: Any, *, lock: str = "") -> Optional[dict[str, Any]]:
    """The active master key; `lock` = "share" (a writer of data keys) or "update" (a registry
    change). A locked read that waited on a rotation sees the row it rotated to."""
    from sqlalchemy import text

    suffix = {"": "", "share": " FOR SHARE", "update": " FOR UPDATE"}[lock]
    row = db.execute(text(f"SELECT {_MASTER} FROM run_data_master_keys WHERE status = 'active'{suffix}")
                     ).mappings().first()
    return dict(row) if row else None


def _master(db: Any, master_key_id: str) -> dict[str, Any]:
    from sqlalchemy import text

    row = db.execute(text(f"SELECT {_MASTER} FROM run_data_master_keys WHERE master_key_id = :m"),
                     {"m": master_key_id}).mappings().first()
    if row is None:
        raise RunDataKeyError("unknown_master_key")
    return dict(row)


def _lock_registry(db: Any) -> None:
    from sqlalchemy import text

    db.execute(text("SELECT pg_advisory_xact_lock(hashtext('run_data_master_keys'))"))


def _orgs(db: Any) -> list[str]:
    from sqlalchemy import text

    return list(db.execute(text("SELECT id FROM orgs ORDER BY id")).scalars().all())


def _audit(db: Any, event_type: str, *, target_id: str, details: dict[str, Any],
           actor_principal_id: str = "sys_host_cli", failure: bool = False) -> bool:
    """One event in EVERY org's chain: a master key is the install's, not one org's. Returns
    False when the install has no org yet (the caller keeps what is unaudited, see
    `_flush_unaudited`); the ids are logged so the gap is never silent."""
    from . import audit

    orgs = _orgs(db)
    for org in orgs:
        audit.record(audit.SecurityEvent(
            org_id=org, event_type=event_type,
            outcome=audit.Outcome.FAILURE if failure else audit.Outcome.SUCCESS,
            actor_principal_id=actor_principal_id, actor_kind="system", target_type="run_data_key",
            target_id=target_id, details=details), db=db)
    if not orgs:
        log.warning("[run-data] %s %s: no org yet to audit it in", event_type, target_id)
    return bool(orgs)


def _register(db: Any, master_key_id: str, provider: str, key_ref: str, status: str, *,
              actor_principal_id: str = "sys_host_cli", audit_it: bool = True) -> None:
    from sqlalchemy import text

    db.execute(text("INSERT INTO run_data_master_keys (master_key_id, provider, key_ref, status) "
                    "VALUES (:m, :p, :r, :s) ON CONFLICT (master_key_id) DO UPDATE "
                    "SET status = EXCLUDED.status, retired_at = NULL"),
               {"m": master_key_id, "p": provider, "r": key_ref, "s": status})
    if audit_it and _audit(db, "run_data.master_key_registered", target_id=master_key_id,
                           actor_principal_id=actor_principal_id,
                           details={"provider": provider, "status": status}):
        db.execute(text("UPDATE run_data_master_keys SET registration_audited = true WHERE master_key_id = :m"),
                   {"m": master_key_id})


def _flush_unaudited(db: Any) -> None:
    """A master key registered before the install had an org (first use at boot) is audited as
    soon as there is one: its registration is never left unrecorded."""
    from sqlalchemy import text

    if not _orgs(db):
        return
    for row in db.execute(text(f"SELECT {_MASTER} FROM run_data_master_keys WHERE NOT registration_audited "
                               "ORDER BY created_at")).mappings().all():
        _audit(db, "run_data.master_key_registered", target_id=row["master_key_id"],
               details={"provider": row["provider"], "status": row["status"], "late": True})
        db.execute(text("UPDATE run_data_master_keys SET registration_audited = true WHERE master_key_id = :m"),
                   {"m": row["master_key_id"]})


def _canary(provider: kp.MasterKeyProvider) -> str:
    """A wrap → unwrap round trip on a throwaway key, plus a NEGATIVE probe (an unwrap under a
    different AAD must be refused, on every provider that binds one), so a provider that cannot
    unwrap what it wraps — or ignores the AAD — is refused BEFORE it becomes a key BOSS uses.
    Returns the master_key_id the wrap really used (the VERSION, on GCP and Azure)."""
    probe = secrets.token_bytes(32)
    tag = secrets.token_hex(8)
    probe_aad = _join("rdk", "canary", tag, "canary")
    try:
        wrapped = provider.wrap(probe, probe_aad)
        if _unwrap(provider, wrapped, probe_aad) != probe:
            raise RunDataKeyError("canary_mismatch")
        if provider.binds_aad:
            try:
                _unwrap(provider, wrapped, _join("rdk", "canary", tag, "another"))
            except kp.KeyUnwrapRefused:
                pass
            else:
                raise RunDataKeyError("canary_aad_not_bound")
    except kp.KeyProviderError as exc:
        raise _from_provider("canary_failed", exc) from None
    return wrapped.master_key_id


def _unwrap(provider: kp.MasterKeyProvider, wrapped: kp.WrappedKey, aad: bytes) -> bytes:
    """Private. The ONE call site of a provider's unwrap (enforced by a test)."""
    return provider.unwrap(wrapped, aad)


class BootRefused(RunDataKeyError):
    """The API must not start: run data is sealed under a key this install cannot use."""


def boot(db: Any, keyring: Optional[Keyring] = None) -> str:
    """The API's boot step for run data. Returns what it found: "off" (encryption off and nothing
    ever sealed), "metadata_only" (the recovery flag: no key check, every content read refused), or
    the active master key id. REFUSES (BootRefused) — the caller stops the process, never serves
    on — when sealed data exists and its key is gone or unusable for good: a key file missing, a
    keyring with loose permissions, data keys with no master key, a provider BOSS is not
    configured for. A provider that is only unreachable is NOT a refusal: runs wait on it
    (design §12)."""
    from sqlalchemy import text

    if metadata_only():
        log.warning("[run-data] METADATA-ONLY RECOVERY MODE (%s): run content cannot be opened or "
                    "written until the key is restored and this is unset", METADATA_ONLY_ENV)
        return "metadata_only"
    registered = db.execute(text("SELECT count(*) FROM run_data_master_keys")).scalar_one()
    if not encryption_on() and not registered:
        return "off"
    try:
        return ensure_active_master_key(db, keyring)
    except RunDataKeyError as exc:
        if exc.transient:
            log.warning("[run-data] the key provider did not answer at boot (%s); runs that need "
                        "their content wait until it does", exc.code)
            return "unreachable"
        raise BootRefused(exc.code) from None


def keyring_warnings(keyring: Keyring, provider_kind: str) -> list[str]:
    """R20: a file keyring on the volume backed up with the database means a stolen backup holds
    the key and the data together. Always said, at every boot and in every status."""
    if provider_kind == "file" and kp.keyring_in_backed_up_volume(keyring.keyring_dir()):
        return ["keyring_stored_with_backups"]
    return []


def ensure_active_master_key(db: Any, keyring: Optional[Keyring] = None) -> str:
    """The boot step: the active master key's id. On FIRST USE (no master key registered and no
    data key yet) registers the configured provider's key — creating the first file key when the
    provider is the file keyring and it is empty — and audits it (late, if there is no org yet).
    Promotes a pending provider-side version. Never switches an install that already has an
    active key to another one: that is `rotate`."""
    from sqlalchemy import text

    keyring = keyring or default_keyring()
    active = _active(db)
    if active is None:
        _lock_registry(db)
        active = _active(db, lock="update")
    if active is not None:
        try:
            provider = keyring.provider(active["provider"], active["key_ref"])
        except RunDataKeyError as exc:
            if active["provider"] == "file" and "key_not_in_keyring" in exc.code:
                raise RunDataKeyError("master_key_file_missing") from None
            raise
        if active["provider"] == "file" and active["master_key_id"] not in provider.key_ids():  # type: ignore[attr-defined]
            raise RunDataKeyError("master_key_file_missing")
        for warning in keyring_warnings(keyring, active["provider"]):
            log.warning("[run-data] %s: the run data keyring %s is on the volume backed up with the "
                        "database; move BOSS_RUN_DATA_KEYRING_DIR to its own volume or use a KMS",
                        warning, keyring.keyring_dir())
        _flush_unaudited(db)
        promoted = _promote_pending(db)
        return promoted or active["master_key_id"]
    if int(db.execute(text("SELECT count(*) FROM run_data_keys")).scalar_one()):
        raise RunDataKeyError("data_keys_without_master_key")
    kind = keyring.configured_kind()
    if kind == "file":
        directory = keyring.keyring_dir()
        try:
            existing = kp.FileKeyProvider(directory).key_ids()
        except kp.KeyProviderError as exc:
            raise _from_provider("provider", exc) from None
        if not existing:
            existing = [kp.create_file_key(directory)]
            log.warning("[run-data] FIRST USE: created the run data key file in %s. Back it up; "
                        "without it no encrypted run data can be read.", directory)
        if len(existing) != 1:
            raise RunDataKeyError("keyring_has_no_active_key")
        provider = keyring.provider("file", existing[0])
    else:
        provider = keyring.provider(kind, None)
    master_key_id = _canary(provider)
    _register(db, master_key_id, provider.kind, provider.key_ref(), "active")
    return master_key_id


def _promote_pending(db: Any, *, actor_principal_id: str = "sys_host_cli") -> Optional[str]:
    """Make the newest `pending` master key (a version a writer met at the provider) the active
    one, and the old active `retiring`; returns the new id, or None. Registry lock order."""
    from sqlalchemy import text

    if not db.execute(text("SELECT 1 FROM run_data_master_keys WHERE status = 'pending' LIMIT 1")).first():
        return None
    _lock_registry(db)
    current = _active(db, lock="update")
    pending = db.execute(text(f"SELECT {_MASTER} FROM run_data_master_keys WHERE status = 'pending' "
                              "ORDER BY created_at, master_key_id FOR UPDATE")).mappings().all()
    if not pending:
        return None
    newest = dict(pending[-1])
    if current is not None:
        db.execute(text("UPDATE run_data_master_keys SET status = 'retiring' WHERE master_key_id = :m"),
                   {"m": current["master_key_id"]})
    for row in pending[:-1]:
        db.execute(text("UPDATE run_data_master_keys SET status = 'retiring' WHERE master_key_id = :m"),
                   {"m": row["master_key_id"]})
    db.execute(text("UPDATE run_data_master_keys SET status = 'active' WHERE master_key_id = :m"),
               {"m": newest["master_key_id"]})
    _audit(db, "run_data.master_key_rotated", target_id=newest["master_key_id"],
           actor_principal_id=actor_principal_id,
           details={"from": current["master_key_id"] if current else None, "to": newest["master_key_id"],
                    "provider": newest["provider"], "by": "provider"})
    return newest["master_key_id"]


# ---- getting a run's data key ------------------------------------------------------------------------

def _new_data_key_id() -> str:
    return "rdk_" + secrets.token_hex(13)


def _open_row(db: Any, row: Mapping[str, Any], keyring: Keyring) -> DataKey:
    master = _master(db, row["master_key_id"])
    provider = keyring.provider(master["provider"], master["key_ref"])
    remember = getattr(provider, "allow_registered", None)
    if remember is not None:       # the registry's ref → version record (AWS: an alias's old ARN)
        remember(master["master_key_id"], master["key_ref"])
    aad = key_aad(row["scope_kind"], row["scope_id"], row["project_id"])
    try:
        dek = _unwrap(provider, kp.WrappedKey(master["provider"], row["master_key_id"], bytes(row["wrapped"])), aad)
    except kp.KeyProviderError as exc:
        raise _from_provider("unwrap_failed", exc) from None
    if len(dek) != 32 or not hmac.compare_digest(_binding(dek, aad), bytes(row["binding"])):
        raise RunDataKeyError("binding_mismatch", row_specific=True)
    return DataKey(row["id"], row["scope_kind"], row["scope_id"], row["project_id"], row["master_key_id"], dek)


_ROW = "id, project_id, scope_kind, scope_id, master_key_id, wrapped, binding"


def data_key(db: Any, *, scope_kind: str, scope_id: str, project_id: str, create: bool = True,
             keyring: Optional[Keyring] = None) -> Optional[DataKey]:
    """The scope's data key, created on first write (`create`). Two writers racing for a new run
    both end with the SAME key: the insert is ON CONFLICT DO NOTHING and the loser re-reads.
    Returns None only when `create` is False and the scope has no key (nothing was sealed).
    Every failure is a RunDataKeyError."""
    from sqlalchemy import text

    keyring = keyring or default_keyring()
    aad = key_aad(scope_kind, scope_id, project_id)
    if metadata_only():
        raise RunDataKeyError("metadata_only")
    cached = _cache_get((scope_kind, scope_id))
    if cached is not None and cached.project_id == project_id:
        return cached
    row = db.execute(text(f"SELECT {_ROW} FROM run_data_keys WHERE scope_kind = :k AND scope_id = :s"),
                     {"k": scope_kind, "s": scope_id}).mappings().first()
    if row is None:
        if not create:
            return None
        active = _active(db, lock="share")
        if active is None:
            ensure_active_master_key(db, keyring)
            active = _active(db, lock="share")
        provider = keyring.provider(active["provider"], active["key_ref"])
        dek = secrets.token_bytes(32)
        try:
            wrapped = provider.wrap(dek, aad)
        except kp.KeyProviderError as exc:
            raise _from_provider("wrap_failed", exc) from None
        if wrapped.master_key_id != active["master_key_id"]:
            _note_pending(db, active, wrapped.master_key_id)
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


def install_key(db: Any, label: str, *, keyring: Optional[Keyring] = None) -> bytes:
    """A per-install 32-byte key for `label`, HKDF-SHA256-derived from the install's own data key
    (scope `install`, wrapped by the master key like every other, so it rotates with it). For
    keyed digests of content (trace payloads' HMAC instead of a plaintext SHA-256, design §14 Q4).
    The derived key never leaves the caller; it is never stored."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    key = data_key(db, scope_kind="install", scope_id=label, project_id=INSTALL_PROJECT, keyring=keyring)
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None,
                info=b"BOSS-RUNDATA-" + label.encode("utf-8") + b"-v1").derive(key._key)


def _note_pending(db: Any, active: Mapping[str, Any], new_id: str) -> None:
    """The provider wrapped under a NEWER version of the same key than the registry's active one
    (Transit `rotate`, a GCP primary version or an Azure key version changed in the provider's
    own console, an AWS alias retargeted). Register it `pending` — the writer holds the active
    row FOR SHARE, so it never switches the registry itself — and lock it FOR SHARE too, so
    nothing retires it before this row commits. The next registry change promotes it."""
    from sqlalchemy import text

    db.execute(text("INSERT INTO run_data_master_keys (master_key_id, provider, key_ref, status, "
                    "registration_audited) VALUES (:m, :p, :r, 'pending', false) "
                    "ON CONFLICT (master_key_id) DO UPDATE SET status = 'pending', retired_at = NULL "
                    "WHERE run_data_master_keys.status = 'retired'"),
               {"m": new_id, "p": active["provider"], "r": active["key_ref"]})
    db.execute(text("SELECT 1 FROM run_data_master_keys WHERE master_key_id = :m FOR SHARE"), {"m": new_id})


# ---- rotation ----------------------------------------------------------------------------------------

def rotate(db: Any, *, to_provider: Optional[str] = None, to_key_ref: Optional[str] = None,
           mint: bool = False, keyring: Optional[Keyring] = None,
           actor_principal_id: str = "sys_host_cli") -> str:
    """Make a new master key the active one; returns its id. Nothing is re-wrapped here (that is
    `rewrap_batch`, in the background, resumable), so this is quick and needs no downtime:
    new data keys are wrapped under the new key at once and old ones keep unwrapping under
    theirs. `mint` asks the provider for a new key (file: a new key file in the keyring;
    vault-transit: Transit `rotate`); otherwise `to_key_ref` names the target key, which must be
    one the configuration allows. The new key must pass the canary first."""
    from sqlalchemy import text

    keyring = keyring or default_keyring()
    # The provider calls (a mint, the canary) run BEFORE any lock: holding the active row FOR
    # UPDATE across them would stop every new run for as long as the provider takes (up to its
    # timeouts). The registry is then locked and re-checked: a rotation that raced this one wins.
    planned = _active(db)
    if planned is None:
        raise RunDataKeyError("no_active_master_key")
    kind = to_provider or planned["provider"]
    if kind not in kp.PROVIDERS:
        raise RunDataKeyError("unknown_provider")
    same_ref = planned["key_ref"] if planned["provider"] == kind else None
    if mint:
        if kind == "file":
            target = keyring.provider("file", kp.create_file_key(keyring.keyring_dir()))
        elif kind == "vault-transit":
            target = keyring.provider(kind, to_key_ref or same_ref)
            try:
                target.rotate()  # type: ignore[attr-defined]
            except kp.KeyProviderError as exc:
                raise _from_provider("mint_failed", exc) from None
        else:
            raise RunDataKeyError("mint_not_supported")
    else:
        target = keyring.provider(kind, to_key_ref)
    new_id = _canary(target)
    _lock_registry(db)
    promoted = _promote_pending(db, actor_principal_id=actor_principal_id)
    old = _active(db, lock="update")
    if old is None:
        raise RunDataKeyError("no_active_master_key")
    if new_id == old["master_key_id"]:
        raise RunDataKeyError("same_key")
    if old["master_key_id"] not in (planned["master_key_id"], promoted):
        raise RunDataKeyError("rotation_raced", transient=True)    # another rotation won; run it again
    db.execute(text("UPDATE run_data_master_keys SET status = 'retiring' WHERE master_key_id = :m"),
               {"m": old["master_key_id"]})
    _register(db, new_id, target.kind, target.key_ref(), "active", actor_principal_id=actor_principal_id,
              audit_it=False)
    db.execute(text("UPDATE run_data_master_keys SET registration_audited = true WHERE master_key_id = :m"),
               {"m": new_id})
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
    stalled: Optional[str] = None     # a provider-wide or transient failure stopped this batch


def rewrap_batch(db: Any, *, limit: int = REWRAP_BATCH, keyring: Optional[Keyring] = None) -> RewrapResult:
    """Re-wrap up to `limit` data keys that are not under the active master key, in the caller's
    transaction. SKIP LOCKED: two workers never take the same rows, and a run creating its key
    is never blocked. Resumable by construction — the rows that still need it are the state.

    Only a ROW-SPECIFIC failure (the binding does not match, the provider refuses this blob
    under this AAD) marks a row `rewrap_error`, audited, never retried in a loop. Anything
    provider-wide (no permission, the key disabled, a key file gone, a disallowed key) or
    unreachable STALLS the batch: nothing is marked, and the next run carries on."""
    from sqlalchemy import text

    keyring = keyring or default_keyring()
    _promote_pending(db)
    active = _active(db, lock="share")
    if active is None:
        return RewrapResult()
    result = RewrapResult()
    try:
        target = keyring.provider(active["provider"], active["key_ref"])
    except RunDataKeyError as exc:
        result.stalled = exc.code
        return result
    rows = db.execute(text(f"SELECT {_ROW} FROM run_data_keys WHERE master_key_id <> :m "
                           "AND rewrap_error IS NULL ORDER BY id LIMIT :n FOR UPDATE SKIP LOCKED"),
                      {"m": active["master_key_id"], "n": int(limit)}).mappings().all()
    for row in rows:
        try:
            key = _open_row(db, row, keyring)
        except RunDataKeyError as exc:
            if not exc.row_specific:
                result.stalled = exc.code
                break
            db.execute(text("UPDATE run_data_keys SET rewrap_error = :e WHERE id = :id"),
                       {"e": exc.code, "id": row["id"]})
            _audit(db, "run_data.decrypt_failed", target_id=row["id"], failure=True,
                   details={"reason": exc.code, "master_key_id": row["master_key_id"], "critical": True})
            result.failed += 1
            continue
        try:
            wrapped = target.wrap(key._key, key_aad(row["scope_kind"], row["scope_id"], row["project_id"]))
        except kp.KeyProviderError as exc:
            result.stalled = f"wrap_failed:{exc.code}"
            break
        if wrapped.master_key_id != active["master_key_id"]:
            _note_pending(db, active, wrapped.master_key_id)
        db.execute(text("UPDATE run_data_keys SET wrapped = :w, master_key_id = :m, rewrapped_at = now() "
                        "WHERE id = :id"), {"w": wrapped.blob, "m": wrapped.master_key_id, "id": row["id"]})
        result.rewrapped += 1
    return result


def retry_rewrap_errors(db: Any, *, actor_principal_id: str = "sys_host_cli") -> int:
    """`rewrap --retry-errors`: clear every row's `rewrap_error` so the next re-wrap tries it
    again (after a key file is restored, say). Audited with the count."""
    from sqlalchemy import text

    count = len(db.execute(text("UPDATE run_data_keys SET rewrap_error = NULL WHERE rewrap_error IS NOT NULL "
                                "RETURNING id")).scalars().all())
    if count:
        _audit(db, "run_data.rewrap_retried", target_id="run_data_keys", actor_principal_id=actor_principal_id,
               details={"rows": count})
    return count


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
    key some rows still need (unwrap errors included) stays `retiring` and readable. The
    retiring rows are locked FOR UPDATE first and the check is a NEW statement, so it sees every
    writer that held one of them FOR SHARE and has since committed."""
    from sqlalchemy import text

    _lock_registry(db)
    candidates = list(db.execute(text("SELECT master_key_id FROM run_data_master_keys WHERE status = 'retiring' "
                                      "ORDER BY master_key_id FOR UPDATE")).scalars().all())
    if not candidates:
        return []
    done = db.execute(text(
        "UPDATE run_data_master_keys m SET status = 'retired', retired_at = now() "
        "WHERE m.master_key_id = ANY(:c) AND m.status = 'retiring' AND NOT EXISTS "
        "(SELECT 1 FROM run_data_keys k WHERE k.master_key_id = m.master_key_id) "
        "RETURNING m.master_key_id"), {"c": candidates}).scalars().all()
    for master_key_id in done:
        _audit(db, "run_data.master_key_retired", target_id=master_key_id,
               actor_principal_id=actor_principal_id, details={})
    return list(done)


def status(db: Any, keyring: Optional[Keyring] = None) -> dict[str, Any]:
    """What `boss identity run-data-keys status` prints: per master key, its provider, state and
    how many data keys it wraps, and how many could not be re-wrapped. Ids only, no material."""
    from sqlalchemy import text

    keyring = keyring or default_keyring()
    rows = db.execute(text(
        "SELECT m.master_key_id, m.provider, m.status, m.created_at, m.retired_at, "
        "count(k.id) AS data_keys, count(k.id) FILTER (WHERE k.rewrap_error IS NOT NULL) AS errors "
        "FROM run_data_master_keys m LEFT JOIN run_data_keys k ON k.master_key_id = m.master_key_id "
        "GROUP BY m.master_key_id ORDER BY m.created_at, m.master_key_id")).mappings().all()
    keys = [dict(r) for r in rows]
    active = next((k for k in keys if k["status"] == "active"), None)
    pending = sum(k["data_keys"] for k in keys if not active or k["master_key_id"] != active["master_key_id"])
    return {"active": active["master_key_id"] if active else None, "master_keys": keys, "to_rewrap": pending,
            "encryption": encryption_on(), "metadata_only": metadata_only(),
            "rewrap_errors": sum(k["errors"] for k in keys),
            "rotation_in_progress": any(k["status"] in ("retiring", "pending") for k in keys),
            "warnings": keyring_warnings(keyring, active["provider"]) if active else []}


__all__ = [
    "CACHE_MAX", "CACHE_TTL_S", "SCOPE_KINDS", "DataKey", "Keyring", "RewrapResult", "RunDataKeyError",
    "cache_size", "data_aad", "data_key", "default_keyring", "ensure_active_master_key", "forget",
    "key_aad", "keyring_warnings", "open_sealed", "retire_drained", "retry_rewrap_errors", "rewrap_all",
    "rewrap_batch", "rotate", "seal", "status",
]
