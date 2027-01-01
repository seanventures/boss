"""Short-lived, rotating worker credentials and install credential scrubbing (BOSSAPP-1536).

Replaces static long-lived ``BOSS_WORKER_API_KEY`` values in ``.env`` with short-lived,
HMAC-signed, vault-backed tokens (``boss_wkt_...``) minted at worker startup and rotated
before expiry. Also enforces expiry cutoffs on legacy static worker bridge keys, migrates
plaintext provider keys in ``.env`` into vault-backed ``secret://...`` ``SecretRef`` entries,
and scrubs long-lived Owner/system plaintext install credentials from ``.env`` after claim.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import secrets
import sys
import tempfile
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

from sqlalchemy import text

WORKER_CREDENTIAL_PREFIX = "boss_wkt_"
WORKER_PRINCIPAL_ID = "sys_worker"
DEFAULT_WORKER_CREDENTIAL_TTL_SECONDS = 3600
MIN_WORKER_CREDENTIAL_TTL_SECONDS = 60
MAX_WORKER_CREDENTIAL_TTL_SECONDS = 86400
DEFAULT_ROTATE_BEFORE_SECONDS = 300
CLOCK_SKEW_LEEWAY_SECONDS = 60
SIGNING_KEY_DERIVATION_LABEL = "worker-ephemeral-credential-v1"
LEGACY_WORKER_KEY_MAX_GRACE_DAYS = 30

SECRET_REF_URI_PREFIX = "secret://"

#: Plaintext provider API key env variables migrated behind vault-backed SecretRefs.
PROVIDER_ENV_KEYS: dict[str, str] = {
    "OPENAI_API_KEY": "openai",
    "ANTHROPIC_API_KEY": "anthropic",
    "GEMINI_API_KEY": "google",
    "GOOGLE_API_KEY": "google",
    "XAI_API_KEY": "xai",
    "OPENROUTER_API_KEY": "openrouter",
}

#: Plaintext install credentials scrubbed from .env after claim (BOSSAPP-1536).
PLAINTEXT_INSTALL_CREDENTIAL_KEYS: tuple[str, ...] = (
    "BOSS_API_KEY",
    "BOSS_WORKER_API_KEY",
    "BOSS_CONSOLE_PASSWORD",
)


class WorkerCredentialError(ValueError):
    """A worker ephemeral credential is missing, malformed, forged, expired, or revoked."""

    def __init__(self, code: str, status: int = 401):
        super().__init__(code)
        self.code = code
        self.status = status


@dataclass(frozen=True)
class WorkerCredentialClaims:
    """Verified claims carried by a short-lived ``boss_wkt_`` worker credential."""

    jti: str
    sub: str
    worker_id: str
    org_id: str
    issued_at: datetime
    expires_at: datetime
    generation: int = 1


@dataclass(frozen=True)
class MintedWorkerCredential:
    """A freshly minted worker credential; ``token`` is withheld from ``repr()``."""

    token: str = field(repr=False)
    claims: WorkerCredentialClaims

    @property
    def expires_at(self) -> datetime:
        return self.claims.expires_at

    @property
    def jti(self) -> str:
        return self.claims.jti

    @property
    def generation(self) -> int:
        return self.claims.generation


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(encoded: str) -> bytes:
    if not isinstance(encoded, str) or not encoded:
        raise WorkerCredentialError("malformed")
    pad = "=" * (-len(encoded) % 4)
    try:
        return base64.urlsafe_b64decode(encoded + pad)
    except Exception as exc:  # noqa: BLE001
        raise WorkerCredentialError("malformed") from exc


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _utc_now(now: Optional[datetime] = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    return now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)


def _clamp_ttl(ttl_seconds: Optional[int]) -> int:
    if ttl_seconds is None:
        raw = (os.environ.get("BOSS_WORKER_CREDENTIAL_TTL_SECONDS") or "").strip()
        if raw:
            try:
                ttl_seconds = int(raw)
            except ValueError:
                ttl_seconds = DEFAULT_WORKER_CREDENTIAL_TTL_SECONDS
        else:
            ttl_seconds = DEFAULT_WORKER_CREDENTIAL_TTL_SECONDS
    return max(
        MIN_WORKER_CREDENTIAL_TTL_SECONDS,
        min(MAX_WORKER_CREDENTIAL_TTL_SECONDS, int(ttl_seconds)),
    )


def _derive_signing_key(material: bytes) -> bytes:
    return hmac.new(
        material,
        b"BOSS-WORKER-CRED-KEY|" + SIGNING_KEY_DERIVATION_LABEL.encode("ascii"),
        hashlib.sha256,
    ).digest()


def resolve_signing_key(
    signing_key: Optional[bytes] = None,
    *,
    environ: Optional[Mapping[str, str]] = None,
) -> bytes:
    """Resolve the 32-byte HMAC key used to mint and verify short-lived worker credentials.

    Order of precedence:
      1. Explicit ``signing_key`` bytes (tests / caller-provided key material).
      2. Vault master key via ``vault.derived_key(SIGNING_KEY_DERIVATION_LABEL)``
         (``BOSS_MASTER_KEY_FILE`` or ``BOSS_MASTER_KEY`` — shared by API and worker).
      3. ``BOSS_IDENTITY_SERVER_KEY`` or ``BOSS_KMS_MASTER_KEY`` when running without a vault
         master key file.
    """
    if signing_key is not None:
        if not isinstance(signing_key, (bytes, bytearray)) or len(signing_key) < 16:
            raise WorkerCredentialError("signing_key_invalid", status=500)
        return _derive_signing_key(bytes(signing_key))

    if environ is None:
        try:
            from ..identity import vault

            return _derive_signing_key(vault.derived_key(SIGNING_KEY_DERIVATION_LABEL))
        except Exception:  # noqa: BLE001 — fall through to explicit env fallback keys
            pass

    env = os.environ if environ is None else environ
    # Support reading BOSS_MASTER_KEY_FILE / BOSS_MASTER_KEY directly when an explicit environ
    # mapping was passed (e.g., isolated unit tests).
    if environ is not None:
        key_file = (env.get("BOSS_MASTER_KEY_FILE") or "").strip()
        if key_file:
            try:
                raw_file = Path(key_file).read_text(encoding="utf-8").strip()
                raw_bytes = base64.b64decode(raw_file, validate=True)
                if len(raw_bytes) == 32:
                    derived = hmac.new(
                        raw_bytes,
                        b"BOSS-DERIVED|" + SIGNING_KEY_DERIVATION_LABEL.encode("utf-8"),
                        hashlib.sha256,
                    ).digest()
                    return _derive_signing_key(derived)
            except Exception:  # noqa: BLE001
                pass
        raw_mk = (env.get("BOSS_MASTER_KEY") or "").strip()
        if raw_mk:
            try:
                raw_bytes = base64.b64decode(raw_mk, validate=True)
                if len(raw_bytes) == 32:
                    derived = hmac.new(
                        raw_bytes,
                        b"BOSS-DERIVED|" + SIGNING_KEY_DERIVATION_LABEL.encode("utf-8"),
                        hashlib.sha256,
                    ).digest()
                    return _derive_signing_key(derived)
            except Exception:  # noqa: BLE001
                pass

    from ..secret_env import get as _secret

    for var in ("BOSS_IDENTITY_SERVER_KEY", "BOSS_KMS_MASTER_KEY"):
        raw = _secret(var, env)
        if raw:
            return _derive_signing_key(raw.encode("utf-8"))

    raise WorkerCredentialError("signing_key_unavailable", status=503)


def signing_key_available(
    signing_key: Optional[bytes] = None,
    *,
    environ: Optional[Mapping[str, str]] = None,
) -> bool:
    try:
        resolve_signing_key(signing_key=signing_key, environ=environ)
        return True
    except WorkerCredentialError:
        return False


def is_worker_credential(token: Optional[str]) -> bool:
    """True when ``token`` carries the short-lived worker credential prefix."""
    return isinstance(token, str) and token.startswith(WORKER_CREDENTIAL_PREFIX)


def _has_worker_credentials_table(db: Any) -> bool:
    try:
        return bool(
            db.execute(
                text("SELECT to_regclass('worker_ephemeral_credentials') IS NOT NULL")
            ).scalar()
        )
    except Exception:  # noqa: BLE001
        return False


def mint_worker_credential(
    *,
    worker_id: str,
    org_id: str = "org_boss",
    ttl_seconds: Optional[int] = None,
    generation: int = 1,
    rotated_from_id: Optional[str] = None,
    now: Optional[datetime] = None,
    db: Any = None,
    signing_key: Optional[bytes] = None,
    environ: Optional[Mapping[str, str]] = None,
) -> MintedWorkerCredential:
    """Mint a short-lived HMAC-signed worker credential from vault signing material."""
    wid = (worker_id or "").strip()
    if not wid:
        raise ValueError("worker_id must be non-empty")
    org = (org_id or "org_boss").strip() or "org_boss"
    gen = max(1, int(generation))
    ttl = _clamp_ttl(ttl_seconds)
    issued_at = _utc_now(now).replace(microsecond=0)
    expires_at = issued_at + timedelta(seconds=ttl)
    jti = f"wkt_{secrets.token_hex(16)}"

    payload = {
        "v": 1,
        "jti": jti,
        "sub": WORKER_PRINCIPAL_ID,
        "wid": wid,
        "org": org,
        "iat": int(issued_at.timestamp()),
        "exp": int(expires_at.timestamp()),
        "gen": gen,
    }
    payload_bytes = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    payload_b64 = _b64url_encode(payload_bytes)
    signing_input = f"{WORKER_CREDENTIAL_PREFIX}{payload_b64}".encode("ascii")
    key = resolve_signing_key(signing_key=signing_key, environ=environ)
    sig_b64 = _b64url_encode(hmac.new(key, signing_input, hashlib.sha256).digest())
    token = f"{WORKER_CREDENTIAL_PREFIX}{payload_b64}.{sig_b64}"

    if db is not None and _has_worker_credentials_table(db):
        db.execute(
            text(
                "INSERT INTO worker_ephemeral_credentials "
                "(id, org_id, worker_id, principal_id, token_hash, generation, "
                " rotated_from_id, issued_at, expires_at) "
                "VALUES (:id, :org, :wid, :sub, :th, :gen, :rot, :iat, :exp)"
            ),
            {
                "id": jti,
                "org": org,
                "wid": wid,
                "sub": WORKER_PRINCIPAL_ID,
                "th": _token_hash(token),
                "gen": gen,
                "rot": rotated_from_id,
                "iat": issued_at,
                "exp": expires_at,
            },
        )

    claims = WorkerCredentialClaims(
        jti=jti,
        sub=WORKER_PRINCIPAL_ID,
        worker_id=wid,
        org_id=org,
        issued_at=issued_at,
        expires_at=expires_at,
        generation=gen,
    )
    return MintedWorkerCredential(token=token, claims=claims)


def verify_worker_credential(
    token: str,
    *,
    now: Optional[datetime] = None,
    db: Any = None,
    signing_key: Optional[bytes] = None,
    environ: Optional[Mapping[str, str]] = None,
) -> WorkerCredentialClaims:
    """Verify a short-lived ``boss_wkt_`` worker credential (signature, expiry, revocation)."""
    if not is_worker_credential(token):
        raise WorkerCredentialError("malformed")
    body = token[len(WORKER_CREDENTIAL_PREFIX):]
    payload_b64, sep, sig_b64 = body.partition(".")
    if not sep or not payload_b64 or not sig_b64 or "." in sig_b64:
        raise WorkerCredentialError("malformed")

    key = resolve_signing_key(signing_key=signing_key, environ=environ)
    signing_input = f"{WORKER_CREDENTIAL_PREFIX}{payload_b64}".encode("ascii")
    expected_sig = _b64url_encode(hmac.new(key, signing_input, hashlib.sha256).digest())
    if not hmac.compare_digest(sig_b64.encode("ascii"), expected_sig.encode("ascii")):
        raise WorkerCredentialError("invalid_signature")

    try:
        payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
    except WorkerCredentialError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise WorkerCredentialError("malformed") from exc

    if not isinstance(payload, dict) or payload.get("v") != 1:
        raise WorkerCredentialError("malformed")
    sub = str(payload.get("sub") or "")
    jti = str(payload.get("jti") or "")
    wid = str(payload.get("wid") or "")
    org = str(payload.get("org") or "")
    if sub != WORKER_PRINCIPAL_ID or not jti.startswith("wkt_") or not wid or not org:
        raise WorkerCredentialError("malformed")
    try:
        iat_ts = int(payload["iat"])
        exp_ts = int(payload["exp"])
        gen = int(payload.get("gen", 1))
    except (KeyError, TypeError, ValueError) as exc:
        raise WorkerCredentialError("malformed") from exc
    if exp_ts <= iat_ts or gen < 1:
        raise WorkerCredentialError("malformed")

    current = _utc_now(now)
    now_ts = int(current.timestamp())
    if now_ts >= exp_ts:
        raise WorkerCredentialError("expired")
    if iat_ts > now_ts + CLOCK_SKEW_LEEWAY_SECONDS:
        raise WorkerCredentialError("not_yet_valid")

    if db is not None and _has_worker_credentials_table(db):
        row = db.execute(
            text(
                "SELECT token_hash, revoked_at, expires_at FROM worker_ephemeral_credentials "
                "WHERE id = :jti"
            ),
            {"jti": jti},
        ).mappings().first()
        if row is not None:
            if row["revoked_at"] is not None:
                raise WorkerCredentialError("revoked")
            if not hmac.compare_digest(str(row["token_hash"]), _token_hash(token)):
                raise WorkerCredentialError("invalid_signature")
            row_exp = row["expires_at"]
            if row_exp is not None:
                if row_exp.tzinfo is None:
                    row_exp = row_exp.replace(tzinfo=timezone.utc)
                if current >= row_exp:
                    raise WorkerCredentialError("expired")
            try:
                db.execute(
                    text(
                        "UPDATE worker_ephemeral_credentials SET last_used_at = :now "
                        "WHERE id = :jti"
                    ),
                    {"now": current, "jti": jti},
                )
            except Exception:  # noqa: BLE001 — read-only connection still verifies
                pass

    return WorkerCredentialClaims(
        jti=jti,
        sub=sub,
        worker_id=wid,
        org_id=org,
        issued_at=datetime.fromtimestamp(iat_ts, tz=timezone.utc),
        expires_at=datetime.fromtimestamp(exp_ts, tz=timezone.utc),
        generation=gen,
    )


def revoke_worker_credential(
    jti: str,
    *,
    db: Any,
    reason: str = "revoked",
    now: Optional[datetime] = None,
) -> bool:
    """Revoke a recorded worker ephemeral credential by its ``jti``."""
    if db is None or not _has_worker_credentials_table(db):
        return False
    ts = _utc_now(now)
    row = db.execute(
        text(
            "UPDATE worker_ephemeral_credentials "
            "SET revoked_at = COALESCE(revoked_at, :now), "
            "    revoked_reason = COALESCE(revoked_reason, :reason) "
            "WHERE id = :jti RETURNING id"
        ),
        {"jti": jti, "now": ts, "reason": reason},
    ).first()
    return row is not None


class RotatingWorkerCredential:
    """Thread-safe manager that mints and auto-rotates short-lived worker credentials.

    On worker startup (and across restarts), a new instance reads the shared vault signing
    material and mints a fresh ``boss_wkt_`` credential without needing a static
    ``BOSS_WORKER_API_KEY`` in ``.env``. Before the current credential expires (within
    ``rotate_before_seconds``), the next call to ``current()`` / ``token()`` / ``headers()``
    transparently rotates to a new generation.
    """

    def __init__(
        self,
        *,
        worker_id: str,
        org_id: str = "org_boss",
        ttl_seconds: Optional[int] = None,
        rotate_before_seconds: Optional[int] = None,
        signing_key: Optional[bytes] = None,
        db_factory: Optional[Callable[[], Any]] = None,
        clock: Optional[Callable[[], datetime]] = None,
        environ: Optional[Mapping[str, str]] = None,
    ) -> None:
        self.worker_id = worker_id
        self.org_id = org_id
        self.ttl_seconds = _clamp_ttl(ttl_seconds)
        if rotate_before_seconds is None:
            self.rotate_before_seconds = min(
                DEFAULT_ROTATE_BEFORE_SECONDS,
                max(1, self.ttl_seconds // 5),
            )
        else:
            self.rotate_before_seconds = max(
                0, min(int(rotate_before_seconds), self.ttl_seconds - 1)
            )
        self._signing_key = signing_key
        self._db_factory = db_factory
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._environ = environ
        self._lock = threading.Lock()
        self._current: Optional[MintedWorkerCredential] = None
        self._generation = 0

    def _now(self) -> datetime:
        return _utc_now(self._clock())

    def needs_rotation(self, now: Optional[datetime] = None) -> bool:
        with self._lock:
            return self._needs_rotation_locked(_utc_now(now) if now is not None else self._now())

    def _needs_rotation_locked(self, now: datetime) -> bool:
        if self._current is None:
            return True
        refresh_at = self._current.expires_at - timedelta(seconds=self.rotate_before_seconds)
        return now >= refresh_at

    def _mint_locked(self, now: datetime) -> MintedWorkerCredential:
        prev_id = self._current.jti if self._current is not None else None
        next_gen = self._generation + 1
        db_cm = self._db_factory() if self._db_factory is not None else None
        if db_cm is not None and hasattr(db_cm, "__enter__"):
            with db_cm as conn:
                minted = mint_worker_credential(
                    worker_id=self.worker_id,
                    org_id=self.org_id,
                    ttl_seconds=self.ttl_seconds,
                    generation=next_gen,
                    rotated_from_id=prev_id,
                    now=now,
                    db=conn,
                    signing_key=self._signing_key,
                    environ=self._environ,
                )
        else:
            minted = mint_worker_credential(
                worker_id=self.worker_id,
                org_id=self.org_id,
                ttl_seconds=self.ttl_seconds,
                generation=next_gen,
                rotated_from_id=prev_id,
                now=now,
                db=db_cm,
                signing_key=self._signing_key,
                environ=self._environ,
            )
        self._current = minted
        self._generation = next_gen
        return minted

    def current(self) -> MintedWorkerCredential:
        with self._lock:
            now = self._now()
            if self._needs_rotation_locked(now):
                return self._mint_locked(now)
            assert self._current is not None
            return self._current

    def force_rotate(self) -> MintedWorkerCredential:
        with self._lock:
            return self._mint_locked(self._now())

    def token(self) -> str:
        return self.current().token

    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token()}"}

    @property
    def generation(self) -> int:
        with self._lock:
            return self._generation

    @property
    def expires_at(self) -> Optional[datetime]:
        with self._lock:
            return self._current.expires_at if self._current is not None else None


# ---- legacy static BOSS_WORKER_API_KEY cutoff enforcement ---------------------------------------

LEGACY_WORKER_GRACE_POLICY_KEY = "legacy_worker_key_grace_days"
LEGACY_WORKER_CUTOFF_POLICY_KEY = "legacy_worker_key_cutoff_at"


def legacy_worker_key_grace_days(
    *,
    settings: Any = None,
    policy_extra: Optional[Mapping[str, Any]] = None,
) -> Optional[int]:
    """Configured grace window (in days, 0..30) for static ``BOSS_WORKER_API_KEY`` bridge auth.

    Returns ``None`` when neither settings/env nor org policy explicitly sets a grace window.
    """
    extra = policy_extra or {}
    if LEGACY_WORKER_GRACE_POLICY_KEY in extra and extra[LEGACY_WORKER_GRACE_POLICY_KEY] is not None:
        try:
            return max(0, min(LEGACY_WORKER_KEY_MAX_GRACE_DAYS, int(extra[LEGACY_WORKER_GRACE_POLICY_KEY])))
        except (TypeError, ValueError):
            pass
    if settings is not None:
        raw_setting = getattr(settings, "legacy_worker_key_grace_days", None)
        if raw_setting is not None:
            try:
                return max(0, min(LEGACY_WORKER_KEY_MAX_GRACE_DAYS, int(raw_setting)))
            except (TypeError, ValueError):
                pass
    raw_env = (os.environ.get("BOSS_LEGACY_WORKER_KEY_GRACE_DAYS") or "").strip()
    if raw_env:
        try:
            return max(0, min(LEGACY_WORKER_KEY_MAX_GRACE_DAYS, int(raw_env)))
        except ValueError:
            pass
    return None


def legacy_worker_key_cutoff(
    db: Any,
    org_id: str,
    *,
    claimed_at: Optional[datetime] = None,
    settings: Any = None,
) -> Optional[datetime]:
    """Return the expiry cutoff for legacy static ``BOSS_WORKER_API_KEY`` bridge auth, or None."""
    from ..identity.policy import get_policy

    extra = (get_policy(org_id, db=db).extra or {}) if db is not None else {}
    cutoffs: list[datetime] = []

    raw_explicit = extra.get(LEGACY_WORKER_CUTOFF_POLICY_KEY)
    if raw_explicit:
        try:
            parsed = datetime.fromisoformat(str(raw_explicit))
            cutoffs.append(_utc_now(parsed))
        except ValueError:
            pass

    grace = legacy_worker_key_grace_days(settings=settings, policy_extra=extra)
    if grace is not None:
        if claimed_at is None and db is not None:
            from ..identity import migration

            claimed_at = migration.claimed_at(db, org_id)
        if claimed_at is not None:
            cutoffs.append(_utc_now(claimed_at) + timedelta(days=grace))

    return min(cutoffs) if cutoffs else None


def expire_legacy_worker_credentials(
    db: Any,
    org_id: str,
    *,
    cutoff: datetime,
    now: Optional[datetime] = None,
) -> int:
    """Apply an explicit expiry cutoff to legacy static worker bridge credentials in Postgres."""
    from ..identity.legacy import LEGACY_WORKER_PRINCIPAL
    from ..identity.policy import set_extra

    cutoff_utc = _utc_now(cutoff)
    current = _utc_now(now)
    set_extra(org_id, LEGACY_WORKER_CUTOFF_POLICY_KEY, cutoff_utc.isoformat(), db=db)

    updated = db.execute(
        text(
            "UPDATE identity_api_credentials "
            "SET expires_at = LEAST(COALESCE(expires_at, :cutoff), :cutoff) "
            "WHERE principal_id = :pid AND kind = 'legacy_env' AND revoked_at IS NULL "
            "RETURNING id"
        ),
        {"cutoff": cutoff_utc, "pid": LEGACY_WORKER_PRINCIPAL},
    ).all()
    db.execute(
        text(
            "UPDATE identity_legacy_mappings "
            "SET retire_after = LEAST(COALESCE(retire_after, :cutoff), :cutoff), "
            "    retired_at = CASE WHEN :cutoff <= :now THEN COALESCE(retired_at, :now) ELSE retired_at END "
            "WHERE org_id = :org AND legacy_kind = 'env_api_key' AND principal_id = :pid"
        ),
        {"cutoff": cutoff_utc, "now": current, "org": org_id, "pid": LEGACY_WORKER_PRINCIPAL},
    )
    from ..identity import legacy as _legacy

    _legacy.invalidate_cache()
    return len(updated)


# ---- provider key SecretRef migration & plaintext .env scrubbing --------------------------------

def is_secret_ref_uri(value: Optional[str]) -> bool:
    return isinstance(value, str) and value.strip().startswith(SECRET_REF_URI_PREFIX)


def parse_secret_ref_uri(uri: str) -> tuple[str, str, str]:
    """Parse ``secret://<backend>/<provider>/<item_id>`` into ``(backend, provider, item_id)``."""
    raw = (uri or "").strip()
    if not raw.startswith(SECRET_REF_URI_PREFIX):
        raise ValueError("SecretRef URI must start with 'secret://'")
    rest = raw[len(SECRET_REF_URI_PREFIX):]
    parts = rest.split("/")
    if len(parts) != 3 or any(not p or ".." in p for p in parts):
        raise ValueError("SecretRef URI must use 'secret://<backend>/<provider>/<item_id>' format")
    return parts[0], parts[1], parts[2]


def resolve_provider_secret_ref(uri: str, *, db: Any) -> str:
    """Resolve a vault-backed ``secret://vault/<provider>/<item_id>`` provider key from the vault."""
    backend, _provider, item_id = parse_secret_ref_uri(uri)
    if backend != "vault":
        raise ValueError(f"Unsupported SecretRef URI backend: {backend!r}")
    from ..identity import vault

    return vault.read_secret(item_id, db=db, kind=vault.VaultItemKind.PROVIDER_CREDENTIAL)


def resolve_provider_key(
    env_var: str,
    *,
    db: Any = None,
    environ: Optional[Mapping[str, str]] = None,
) -> Optional[str]:
    """Resolve a provider API key, preferring its vault-backed ``*_SECRET_REF`` entry."""
    env = os.environ if environ is None else environ
    ref_value = (env.get(f"{env_var}_SECRET_REF") or "").strip()
    if ref_value and is_secret_ref_uri(ref_value):
        if db is None:
            raise ValueError(f"{env_var}_SECRET_REF requires a database connection to resolve")
        return resolve_provider_secret_ref(ref_value, db=db)
    direct = (env.get(env_var) or "").strip()
    if direct and is_secret_ref_uri(direct):
        if db is None:
            raise ValueError(f"{env_var} holds a SecretRef URI and requires a database connection")
        return resolve_provider_secret_ref(direct, db=db)
    return direct or None


def _read_env_lines(path: Path) -> list[str]:
    if path.is_symlink():
        raise ValueError(f"{path} must be a regular file, not a symlink")
    return path.read_text(encoding="utf-8").splitlines()


def _write_env_lines_atomic(path: Path, lines: list[str]) -> None:
    if path.is_symlink():
        raise ValueError(f"{path} must be a regular file, not a symlink")
    temporary: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f"{path.name}.scrub.",
            delete=False,
        ) as handle:
            temporary = Path(handle.name)
            handle.write("\n".join(lines) + ("\n" if lines else ""))
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _set_env_line(lines: list[str], key: str, value: str) -> list[str]:
    replacement = f"{key}={value}"
    out: list[str] = []
    found = False
    for line in lines:
        if line.startswith(f"{key}="):
            if not found:
                out.append(replacement)
                found = True
        else:
            out.append(line)
    if not found:
        out.append(replacement)
    return out


def _remove_env_line(lines: list[str], key: str) -> list[str]:
    return [line for line in lines if not line.startswith(f"{key}=")]


def _env_values(lines: list[str]) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in lines:
        if "=" not in line or line.lstrip().startswith("#"):
            continue
        k, v = line.split("=", 1)
        if k:
            values[k] = v
    return values


def _strip_tokens_from_key_list(raw: str, removed_tokens: set[str]) -> str:
    kept = [tok.strip() for tok in raw.split(",") if tok.strip() and tok.strip() not in removed_tokens]
    return ",".join(dict.fromkeys(kept))


def _strip_tokens_from_principal_map(raw: str, removed_tokens: set[str]) -> str:
    kept: list[str] = []
    for entry in raw.split(","):
        item = entry.strip()
        if not item:
            continue
        delim = "=" if "=" in item else ":"
        tok, sep, _principal = item.partition(delim)
        if sep and tok.strip() in removed_tokens:
            continue
        kept.append(item)
    return ",".join(kept)


def _record_provider_secret_ref_row(
    db: Any,
    *,
    project_id: str,
    env_var: str,
    provider: str,
    item_id: str,
    secret_ref_uri: str,
    actor: str,
) -> Optional[str]:
    """Record metadata-only ``secret_refs`` row for a vault-stored provider key (best-effort)."""
    try:
        has_table = db.execute(text("SELECT to_regclass('secret_refs') IS NOT NULL")).scalar()
        if not has_table:
            return None
        proj = db.execute(
            text("SELECT id FROM projects WHERE id = :p"), {"p": project_id}
        ).first()
        if proj is None:
            return None
        from .core import make_id

        sref_id = make_id("sref")
        ref_key = f"provider/{provider}/{item_id}"
        metadata = json.dumps(
            {
                "raw_secret_stored": False,
                "env_var": env_var,
                "vault_item_id": item_id,
                "secret_ref_uri": secret_ref_uri,
                "migrated_by": "BOSSAPP-1536",
            }
        )
        row = db.execute(
            text(
                "INSERT INTO secret_refs "
                "(id, project_id, scope_type, scope_id, ref_kind, ref_key, provider, "
                " secret_kind, storage_backend, status, metadata, created_by, created_at, updated_at) "
                "VALUES (:id, :p, 'project', :p, 'vault', :rk, :prov, 'api_token', 'vault', "
                " 'active', CAST(:m AS JSONB), :by, now(), now()) "
                "ON CONFLICT (project_id, ref_kind, ref_key) DO UPDATE "
                "SET status = 'active', metadata = secret_refs.metadata || EXCLUDED.metadata, "
                "    updated_at = now() "
                "RETURNING id"
            ),
            {
                "id": sref_id,
                "p": project_id,
                "rk": ref_key,
                "prov": provider,
                "m": metadata,
                "by": actor,
            },
        ).first()
        return str(row[0]) if row else sref_id
    except Exception:  # noqa: BLE001 — vault storage already succeeded
        return None


def migrate_provider_keys_to_secret_refs(
    env_path: Path | str,
    *,
    db: Any = None,
    org_id: str = "org_boss",
    project_id: str = "boss-dogfood",
    actor: str = WORKER_PRINCIPAL_ID,
    store_fn: Optional[Callable[[str, str, str], str]] = None,
    scrub_env: bool = True,
) -> dict[str, Any]:
    """Migrate plaintext provider API keys from ``.env`` into vault-backed ``secret://`` SecretRefs.

    For every non-empty provider key in ``PROVIDER_ENV_KEYS`` (``OPENAI_API_KEY``,
    ``ANTHROPIC_API_KEY``, ``GEMINI_API_KEY``, ``GOOGLE_API_KEY``, ``XAI_API_KEY``,
    ``OPENROUTER_API_KEY``), stores the value encrypted in the vault (or via ``store_fn``),
    records a ``secret://vault/<provider>/<item_id>`` ``SecretRef`` entry in ``.env`` under
    ``<ENV_VAR>_SECRET_REF``, and scrubs the plaintext ``<ENV_VAR>`` value from ``.env``.

    Never logs or returns plaintext secret values.
    """
    path = Path(env_path)
    lines = _read_env_lines(path)
    values = _env_values(lines)

    migrated: dict[str, dict[str, Any]] = {}
    skipped: list[str] = []

    for env_var, provider in PROVIDER_ENV_KEYS.items():
        raw_value = (values.get(env_var) or "").strip()
        if not raw_value:
            continue
        if is_secret_ref_uri(raw_value):
            skipped.append(env_var)
            continue
        if store_fn is not None:
            stored = str(store_fn(env_var, provider, raw_value)).strip()
            if not stored:
                raise ValueError(f"store_fn returned an empty reference for {env_var}")
            if is_secret_ref_uri(stored):
                secret_ref_uri = stored
                _, _, item_id = parse_secret_ref_uri(stored)
            else:
                item_id = stored
                secret_ref_uri = f"{SECRET_REF_URI_PREFIX}vault/{provider}/{item_id}"
            secret_ref_id = None
        elif db is not None:
            from ..identity import vault

            item_id = vault.store(
                org_id=org_id,
                owner_principal_id=None,
                kind=vault.VaultItemKind.PROVIDER_CREDENTIAL,
                provider=provider,
                secret=raw_value,
                connection_name=env_var,
                db=db,
            )
            secret_ref_uri = f"{SECRET_REF_URI_PREFIX}vault/{provider}/{item_id}"
            secret_ref_id = _record_provider_secret_ref_row(
                db,
                project_id=project_id,
                env_var=env_var,
                provider=provider,
                item_id=item_id,
                secret_ref_uri=secret_ref_uri,
                actor=actor,
            )
        else:
            raise ValueError(
                f"Cannot migrate {env_var} without a database connection or store_fn"
            )

        migrated[env_var] = {
            "provider": provider,
            "secret_ref": secret_ref_uri,
            "vault_item_id": item_id,
            **({"secret_ref_id": secret_ref_id} if secret_ref_id else {}),
        }
        if scrub_env:
            lines = _set_env_line(lines, env_var, "")
            lines = _set_env_line(lines, f"{env_var}_SECRET_REF", secret_ref_uri)

    if scrub_env and migrated:
        _write_env_lines_atomic(path, lines)

    return {
        "env_path": str(path),
        "migrated": migrated,
        "skipped": skipped,
        "scrubbed": bool(scrub_env and migrated),
    }


def _scrub_community_env_sh(env_path: Path, removed_api_key: str) -> bool:
    """Remove a scrubbed BOSS_API_KEY from the sibling ``boss-community.env.sh`` helper if present."""
    if not removed_api_key:
        return False
    helper = env_path.parent / "boss-community.env.sh"
    if not helper.is_file() or helper.is_symlink():
        return False
    content = helper.read_text(encoding="utf-8")
    if removed_api_key not in content:
        return False
    new_lines: list[str] = []
    for line in content.splitlines():
        if line.startswith("export BOSS_API_KEY="):
            new_lines.append("# BOSS_API_KEY was retired at claim; use `boss login` or `boss identity host-key`.")
        else:
            new_lines.append(line)
    _write_env_lines_atomic(helper, new_lines)
    return True


def scrub_plaintext_install_env(
    env_path: Path | str,
    *,
    db: Any = None,
    org_id: str = "org_boss",
    project_id: str = "boss-dogfood",
    actor: str = WORKER_PRINCIPAL_ID,
    store_fn: Optional[Callable[[str, str, str], str]] = None,
    migrate_provider_keys: bool = True,
    keep_console_api_key: bool = False,
    keep_worker_api_key: bool = False,
    keep_console_password: bool = False,
    mark_claimed: bool = True,
) -> dict[str, Any]:
    """Scrub long-lived Owner/system plaintext credentials from ``.env`` after claim (BOSSAPP-1536).

    1. Migrates any plaintext provider keys into vault-backed ``secret://...`` ``SecretRef``s
       (when ``migrate_provider_keys=True`` and ``db`` or ``store_fn`` is available).
    2. Removes ``BOSS_API_KEY``, ``BOSS_WORKER_API_KEY``, and ``BOSS_CONSOLE_PASSWORD``
       (unless explicitly kept for legacy grace), stripping the removed Owner/worker tokens
       from ``BOSS_API_KEYS`` and ``BOSS_API_KEY_PRINCIPALS``.
    3. Enables ``BOSS_WORKER_EPHEMERAL_CREDENTIALS=true`` and marks ``BOSS_INSTALL_CLAIMED=1``.
    4. Atomically rewrites ``.env`` with mode ``0600``.
    """
    path = Path(env_path)
    migrated_provider_keys: dict[str, dict[str, Any]] = {}
    if migrate_provider_keys and (db is not None or store_fn is not None):
        mig = migrate_provider_keys_to_secret_refs(
            path,
            db=db,
            org_id=org_id,
            project_id=project_id,
            actor=actor,
            store_fn=store_fn,
            scrub_env=True,
        )
        migrated_provider_keys = mig["migrated"]

    lines = _read_env_lines(path)
    values = _env_values(lines)

    scrubbed_keys: list[str] = []
    removed_tokens: set[str] = set()
    removed_api_key = ""

    if not keep_console_api_key:
        old_api = values.get("BOSS_API_KEY", "").strip()
        if old_api:
            removed_tokens.add(old_api)
            removed_api_key = old_api
        if "BOSS_API_KEY" in values:
            scrubbed_keys.append("BOSS_API_KEY")
        lines = _remove_env_line(lines, "BOSS_API_KEY")

    if not keep_worker_api_key:
        old_worker = values.get("BOSS_WORKER_API_KEY", "").strip()
        if old_worker:
            removed_tokens.add(old_worker)
        if "BOSS_WORKER_API_KEY" in values:
            scrubbed_keys.append("BOSS_WORKER_API_KEY")
        lines = _remove_env_line(lines, "BOSS_WORKER_API_KEY")

    if not keep_console_password:
        if "BOSS_CONSOLE_PASSWORD" in values:
            scrubbed_keys.append("BOSS_CONSOLE_PASSWORD")
        lines = _remove_env_line(lines, "BOSS_CONSOLE_PASSWORD")

    if removed_tokens:
        if "BOSS_API_KEYS" in values:
            remaining_keys = _strip_tokens_from_key_list(values["BOSS_API_KEYS"], removed_tokens)
            if remaining_keys:
                lines = _set_env_line(lines, "BOSS_API_KEYS", remaining_keys)
            else:
                lines = _remove_env_line(lines, "BOSS_API_KEYS")
        if "BOSS_API_KEY_PRINCIPALS" in values:
            remaining_map = _strip_tokens_from_principal_map(
                values["BOSS_API_KEY_PRINCIPALS"], removed_tokens
            )
            if remaining_map:
                lines = _set_env_line(lines, "BOSS_API_KEY_PRINCIPALS", remaining_map)
            else:
                lines = _remove_env_line(lines, "BOSS_API_KEY_PRINCIPALS")

    if not keep_worker_api_key:
        lines = _set_env_line(lines, "BOSS_WORKER_EPHEMERAL_CREDENTIALS", "true")
    if mark_claimed:
        lines = _set_env_line(lines, "BOSS_INSTALL_CLAIMED", "1")

    _write_env_lines_atomic(path, lines)
    env_sh_scrubbed = _scrub_community_env_sh(path, removed_api_key)

    return {
        "env_path": str(path),
        "scrubbed_keys": scrubbed_keys,
        "migrated_provider_keys": migrated_provider_keys,
        "worker_ephemeral_credentials": not keep_worker_api_key,
        "marked_claimed": mark_claimed,
        "community_env_sh_scrubbed": env_sh_scrubbed,
    }


def _main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="BOSSAPP-1536: scrub plaintext install credentials and migrate provider keys to SecretRefs."
    )
    sub = parser.add_subparsers(dest="command", required=True)
    p_scrub = sub.add_parser("scrub", help="Scrub plaintext Owner/system/console keys from .env")
    p_scrub.add_argument("--env-file", required=True, type=Path)
    p_scrub.add_argument("--no-provider-migration", action="store_true")
    p_scrub.add_argument("--org-id", default="org_boss")
    p_scrub.add_argument("--project-id", default="boss-dogfood")

    args = parser.parse_args(argv)
    if args.command == "scrub":
        db = None
        if not args.no_provider_migration:
            try:
                from ..db import begin

                with begin() as conn:
                    result = scrub_plaintext_install_env(
                        args.env_file,
                        db=conn,
                        org_id=args.org_id,
                        project_id=args.project_id,
                        migrate_provider_keys=True,
                    )
                print(json.dumps(result, sort_keys=True))
                return 0
            except Exception:  # noqa: BLE001 — fall back to scrubbing static keys without DB
                db = None
        result = scrub_plaintext_install_env(
            args.env_file,
            db=db,
            org_id=args.org_id,
            project_id=args.project_id,
            migrate_provider_keys=False,
        )
        print(json.dumps(result, sort_keys=True))
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
