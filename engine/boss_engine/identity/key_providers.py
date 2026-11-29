"""Master key providers for run data encryption (BOSSAPP-1522, docs/design/RUN_DATA_ENCRYPTION.md).

A provider holds a MASTER KEY that BOSS never sees in the clear unless the provider is the local
file keyring. It does two things: wrap a 32-byte data key, and unwrap it again. Everything else
(the data keys, their binding to a run, the data ciphertexts, rotation) is run_data_keys.py's.

    file            a keyring directory of 32-byte keys (the default)
    vault-transit   HashiCorp Vault / OpenBao Transit: encrypt/decrypt with associated_data
    aws-kms         AWS KMS Encrypt/Decrypt with an encryption context
    gcp-kms         Cloud KMS :encrypt/:decrypt with additionalAuthenticatedData
    azure-keyvault  Key Vault wrapkey/unwrapkey (RSA-OAEP-256; no AAD, so the binding tag in
                    run_data_keys.py is what ties a wrapped key to its run on this provider)

Rules every provider keeps:
  * key material never leaves this module in a log line, an error, an event or a repr. Errors
    carry a stable `code` and, at most, the provider kind and the HTTP status;
  * a provider's `master_key_id` names the exact key VERSION that wrapped a data key, so a
    rotation knows which rows still need re-wrapping. It is an identifier, never a secret;
  * credentials (a Vault token, a cloud access token) are read when used, from a file or the
    platform's own identity, and never stored in the database;
  * WHERE a credential is sent comes from CONFIGURATION, never from the database. A key named
    by a registry row (`key_ref`) or a row's `master_key_id` is used only when it matches a key
    the environment allows (`allowed_refs`); anything else is refused before any request is
    made. A row in the database cannot make BOSS send its managed-identity token to a URL, or
    wrap a data key under a key in someone else's account;
  * three kinds of failure, kept apart because a rotation must treat them differently:
      - KeyProviderUnavailable: did not answer (network, timeout, 429, 5xx). Transient.
      - KeyProviderDenied: answered no for EVERY key (401/403/404, a disabled key, a key file
        gone, a key that is not allowed). Provider-wide: no single row is at fault.
      - KeyUnwrapRefused: answered no for THIS blob (a wrong AAD, a tampered or moved
        ciphertext). Row-specific: only these mark a row as unreadable.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Protocol

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

PROVIDERS = ("file", "vault-transit", "aws-kms", "gcp-kms", "azure-keyvault")

PROVIDER_ENV = "BOSS_RUN_DATA_KMS"
KEYRING_DIR_ENV = "BOSS_RUN_DATA_KEYRING_DIR"
DEFAULT_KEYRING_DIR = "/var/lib/boss/identity/run-data-keys"
#: The volume `scripts/install/backup.sh` archives with the database.
IDENTITY_VOLUME = "/var/lib/boss/identity"

_WRAP_LABEL = b"BOSS-RUNDATA-WRAP-v1"
_KCV_LABEL = b"BOSS-RUNDATA-KCV-v1"
_FILE_BLOB_VERSION = b"\x01"
_RELOAD_S = 30.0


# ---- errors ------------------------------------------------------------------------------------------

class KeyProviderError(Exception):
    """Base. `code` is a stable, secret-free reason. Never carries a key, a token or a body."""

    transient = False
    row_specific = False

    def __init__(self, code: str, *, provider: str = ""):
        super().__init__(f"{provider}: {code}" if provider else code)
        self.code = code
        self.provider = provider


class KeyProviderUnavailable(KeyProviderError):
    """The provider did not answer (network, timeout, 429, 5xx). Asking again may work."""

    transient = True


class KeyProviderDenied(KeyProviderError):
    """The provider refused for every key: no permission, the key disabled or gone, a key file
    missing, a key the configuration does not allow. Fix the provider; no row is at fault."""


class KeyProviderMisconfigured(KeyProviderDenied):
    """The provider cannot be built from the configuration (missing key, bad id, no keyring)."""


class KeyUnwrapRefused(KeyProviderError):
    """The provider refused THIS blob: a wrong AAD, a tampered or moved ciphertext."""

    row_specific = True


@dataclass(frozen=True)
class WrappedKey:
    """A data key as a provider wrapped it. `blob` is ciphertext; `master_key_id` the version."""
    provider: str
    master_key_id: str
    blob: bytes = field(repr=False)


class MasterKeyProvider(Protocol):
    kind: str
    #: Whether the provider itself refuses an unwrap under a different AAD (all but Azure).
    binds_aad: bool

    def current_key_id(self) -> str: ...
    def key_ref(self) -> str: ...
    def wrap(self, dek: bytes, aad: bytes) -> WrappedKey: ...
    def unwrap(self, wrapped: WrappedKey, aad: bytes) -> bytes: ...
    def health(self) -> dict[str, Any]: ...


def aad_digest(aad: bytes) -> str:
    """What a CLOUD provider is given as context: a digest of the AAD, not the AAD itself. Cloud
    audit logs (CloudTrail, Cloud Audit Logs) record an encryption context in the clear; the run
    ids and project inside the AAD are not secrets, but they are not the provider's to log."""
    return hashlib.sha256(aad).hexdigest()


# ---- http (one transport, injectable for tests) ------------------------------------------------------

#: transport(method, url, headers, body_bytes_or_None, timeout) -> (status, body_bytes)
Transport = Callable[[str, str, Mapping[str, str], Optional[bytes], float], tuple[int, bytes]]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would carry the bearer to wherever the server points. Never followed."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def _urllib_transport(method: str, url: str, headers: Mapping[str, str], body: Optional[bytes],
                      timeout: float) -> tuple[int, bytes]:
    req = urllib.request.Request(url, method=method, data=body, headers=dict(headers))
    try:
        with _opener.open(req, timeout=timeout) as resp:   # noqa: S310 — a configured URL
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, b""        # the body is never read: it is not ours to surface
    except Exception as exc:  # noqa: BLE001
        raise KeyProviderUnavailable(f"unreachable:{type(exc).__name__}") from None


def _call_json(transport: Transport, provider: str, method: str, url: str, headers: Mapping[str, str],
               payload: Optional[dict], timeout: float, *, row_call: bool = False) -> dict:
    """`row_call`: an unwrap of one blob, where 400 means THIS blob is wrong (a moved AAD, a
    tampered ciphertext). Everywhere else a 4xx is the provider refusing BOSS as a whole."""
    body = json.dumps(payload).encode() if payload is not None else None
    try:
        status, raw = transport(method, url, {**headers, "Content-Type": "application/json"}, body, timeout)
    except KeyProviderError as exc:
        raise type(exc)(exc.code, provider=provider) from None
    except Exception as exc:  # noqa: BLE001
        raise KeyProviderUnavailable(f"unreachable:{type(exc).__name__}", provider=provider) from None
    if status == 429 or status >= 500:
        raise KeyProviderUnavailable(f"http_{status}", provider=provider)
    if 300 <= status < 400:
        raise KeyProviderDenied(f"http_{status}", provider=provider)
    if status == 400 and row_call:
        raise KeyUnwrapRefused("http_400", provider=provider)
    if status >= 400:      # 401/403 (no permission), 404 (no such key), 400 outside an unwrap
        raise KeyProviderDenied(f"http_{status}", provider=provider)
    try:
        return json.loads(raw.decode() or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise KeyProviderDenied("bad_response", provider=provider) from None


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _unb64(value: Any, provider: str, *, urlsafe: bool = False) -> bytes:
    text = str(value)
    text += "=" * (-len(text) % 4)
    try:
        return base64.urlsafe_b64decode(text) if urlsafe else base64.b64decode(text, validate=True)
    except Exception:  # noqa: BLE001
        raise KeyProviderDenied("bad_response", provider=provider) from None


def _secret_from(file_env: str, value_env: str, environ: Mapping[str, str]) -> Callable[[], str]:
    """A credential read at the moment of use: the file named by `file_env` (preferred, a Docker
    secret) or the value in `value_env`. The value is never cached here, never logged."""
    def read() -> str:
        path = (environ.get(file_env) or "").strip()
        if path:
            try:
                return Path(path).read_text(encoding="utf-8").strip()
            except OSError:
                raise KeyProviderMisconfigured("credential_file_unreadable") from None
        value = (environ.get(value_env) or "").strip()
        if not value:
            raise KeyProviderMisconfigured("credential_not_configured")
        return value
    return read


def _refs(value: Optional[str]) -> list[str]:
    """A configured key list: comma-separated, the FIRST is the one new data keys use; the
    others stay allowed for unwrapping until a rotation has drained them."""
    return [part.strip() for part in (value or "").split(",") if part.strip()]


# ---- file keyring ------------------------------------------------------------------------------------

def kcv_of(key: bytes) -> bytes:
    """Key check value: HMAC-SHA256(key, label)[:16]. Reveals nothing usable about the key."""
    return hmac.new(key, _KCV_LABEL, hashlib.sha256).digest()[:16]


def file_key_id(key: bytes) -> str:
    return "file:" + kcv_of(key)[:8].hex()


def _parse_key(raw: str) -> Optional[bytes]:
    try:
        key = base64.b64decode(raw.strip(), validate=True)
    except Exception:  # noqa: BLE001
        return None
    return key if len(key) == 32 else None


def create_file_key(keyring_dir: str | os.PathLike[str]) -> str:
    """Write one new 32-byte key into the keyring (mode 0600, O_EXCL). Returns its key id, never
    the key. The file is named after the id so an operator can see which file a row needs."""
    directory = Path(keyring_dir)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    key = secrets.token_bytes(32)
    key_id = file_key_id(key)
    path = directory / f"{key_id.split(':', 1)[1]}.key"
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, base64.b64encode(key) + b"\n")
        os.fsync(fd)
    finally:
        os.close(fd)
    return key_id


def keyring_in_backed_up_volume(keyring_dir: str | os.PathLike[str]) -> bool:
    """Whether the keyring sits on the volume backed up WITH the database (R20): then a stolen
    backup holds the key and the data together, which is what a separate volume or a KMS avoids."""
    def forms(path: str | os.PathLike[str]) -> set[Path]:
        raw = Path(os.path.abspath(path))
        try:
            return {raw, raw.resolve()}
        except OSError:
            return {raw}
    volumes = forms(IDENTITY_VOLUME)
    return any(p == v or v in p.parents for p in forms(keyring_dir) for v in volumes)


def export_keyring(keyring_dir: str | os.PathLike[str], out: str | os.PathLike[str]) -> int:
    """The keyring's own backup step (R20), for a keyring kept OFF the database's backed-up
    volume: a tar of its key files written to `out` (created 0600, never overwritten). Returns
    how many keys it holds; prints and logs nothing. `out` must not be inside the keyring."""
    import tarfile

    source = FileKeyProvider(keyring_dir)      # refuses a keyring with loose permissions
    target = Path(out).resolve()
    if source.directory.resolve() in target.parents:
        raise KeyProviderMisconfigured("export_inside_keyring", provider="file")
    fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    count = 0
    with os.fdopen(fd, "wb") as fh, tarfile.open(fileobj=fh, mode="w") as tar:
        for path in sorted(source.directory.glob("*.key")):
            if _parse_key(path.read_text(encoding="utf-8")) is not None:
                tar.add(str(path), arcname=path.name)
                count += 1
    return count


class FileKeyProvider:
    """A directory of keys, `<id>.key`, each 32 bytes base64. Every key in the directory can
    unwrap; ONE is current (`active_key_id`, which the database registry names).

    Refused, never used: a keyring directory writable by group or others, or a key file readable
    by group or others (KeyProviderMisconfigured `keyring_permissions`). The directory is read
    again at most every 30 s, so a key file deleted from disk stops unwrapping within that time.
    Rotation adds a file, re-wraps, retires the old id; the old file is deleted by the operator
    only after the last backup that needs it has expired (docs/design/RUN_DATA_ENCRYPTION.md §9)."""

    kind = "file"
    binds_aad = True

    def __init__(self, keyring_dir: str | os.PathLike[str], *, active_key_id: Optional[str] = None):
        self._dir = Path(keyring_dir)
        self._active = active_key_id
        self._keys: dict[str, bytes] = {}
        self._loaded_at = 0.0
        self._lock = threading.Lock()
        self._load()

    def __repr__(self) -> str:      # never the keys
        return f"FileKeyProvider(dir={str(self._dir)!r}, keys={sorted(self._keys)!r})"

    @property
    def directory(self) -> Path:
        return self._dir

    def _load(self) -> None:
        keys: dict[str, bytes] = {}
        if self._dir.is_dir():
            if stat.S_IMODE(self._dir.stat().st_mode) & 0o022:
                raise KeyProviderMisconfigured("keyring_permissions", provider=self.kind)
            for path in sorted(self._dir.glob("*.key")):
                try:
                    if stat.S_IMODE(path.stat().st_mode) & 0o077:
                        raise KeyProviderMisconfigured("keyring_permissions", provider=self.kind)
                    key = _parse_key(path.read_text(encoding="utf-8"))
                except OSError:
                    continue
                if key is not None:
                    keys[file_key_id(key)] = key
        with self._lock:
            self._keys = keys
            self._loaded_at = time.monotonic()

    def _fresh(self) -> None:
        if time.monotonic() - self._loaded_at > _RELOAD_S:
            self._load()

    def key_ids(self) -> list[str]:
        self._fresh()
        return sorted(self._keys)

    def set_active(self, key_id: str) -> None:
        if key_id not in self._keys:
            self._load()
        if key_id not in self._keys:
            raise KeyProviderMisconfigured("key_not_in_keyring", provider=self.kind)
        self._active = key_id

    def current_key_id(self) -> str:
        self._fresh()
        if self._active:
            if self._active not in self._keys:
                self._load()
            if self._active not in self._keys:
                raise KeyProviderMisconfigured("key_not_in_keyring", provider=self.kind)
            return self._active
        if len(self._keys) == 1:
            return next(iter(self._keys))
        if not self._keys:
            raise KeyProviderMisconfigured("keyring_empty", provider=self.kind)
        raise KeyProviderMisconfigured("keyring_has_no_active_key", provider=self.kind)

    def key_ref(self) -> str:
        return self.current_key_id()

    def _key(self, key_id: str) -> bytes:
        self._fresh()
        key = self._keys.get(key_id)
        if key is None:
            self._load()
            key = self._keys.get(key_id)
        if key is None:     # the file is gone: every row under this key, not this one row
            raise KeyProviderDenied("key_not_in_keyring", provider=self.kind)
        return key

    def wrap(self, dek: bytes, aad: bytes) -> WrappedKey:
        key_id = self.current_key_id()
        nonce = secrets.token_bytes(12)
        blob = _FILE_BLOB_VERSION + nonce + AESGCM(self._key(key_id)).encrypt(nonce, dek, _WRAP_LABEL + aad)
        return WrappedKey(self.kind, key_id, blob)

    def unwrap(self, wrapped: WrappedKey, aad: bytes) -> bytes:
        key = self._key(wrapped.master_key_id)
        blob = bytes(wrapped.blob)
        if len(blob) < 29 or blob[:1] != _FILE_BLOB_VERSION:
            raise KeyUnwrapRefused("bad_blob", provider=self.kind)
        try:
            return AESGCM(key).decrypt(blob[1:13], blob[13:], _WRAP_LABEL + aad)
        except Exception:  # noqa: BLE001 — InvalidTag: wrong key, moved or tampered
            raise KeyUnwrapRefused("unwrap_failed", provider=self.kind) from None

    def health(self) -> dict[str, Any]:
        try:
            return {"ok": True, "kind": self.kind, "keys": len(self.key_ids()), "current": self.current_key_id(),
                    "stored_with_backups": keyring_in_backed_up_volume(self._dir)}
        except KeyProviderError as exc:
            return {"ok": False, "kind": self.kind, "error": exc.code}


# ---- HashiCorp Vault / OpenBao Transit ---------------------------------------------------------------

def _loopback(host: str) -> bool:
    import ipaddress

    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


#: Opt-in for a plain-http Vault address that is not loopback (a lab, a sidecar on a private
#: network). Off by default: the token and every data key would travel unencrypted.
VAULT_ALLOW_HTTP_ENV = "BOSS_RUN_DATA_VAULT_ALLOW_HTTP"

_TRANSIT_PART = re.compile(r"^[A-Za-z0-9_.-]+$")


def _transit_ref(ref: str) -> tuple[str, str]:
    """`mount/name`, each one safe path segment (no `..`, no extra `/`): a ref never becomes a
    path elsewhere on the Vault server."""
    mount, sep, name = ref.partition("/")
    if not sep or not all(_TRANSIT_PART.fullmatch(p) and p not in (".", "..") for p in (mount, name)):
        raise KeyProviderMisconfigured("transit_key_ref_invalid", provider="vault-transit")
    return mount, name


class VaultTransitProvider:
    """Transit's encryption-as-a-service: the key never leaves Vault. `associated_data` binds the
    wrap to the run (Vault >= 1.13 for AES-GCM keys); the binding tag covers older servers.
    Transit's own `keys/<name>/rotate` adds a version; the ciphertext prefix `vault:vN:` says
    which one wrapped a row, and `master_key_id` = `vault-transit:<mount>/<name>:vN`. The token
    goes only to the configured address."""

    kind = "vault-transit"
    binds_aad = True

    def __init__(self, addr: str, token: Callable[[], str], *, key_name: str = "boss-run-data",
                 mount: str = "transit", namespace: str = "", timeout: float = 10.0,
                 transport: Optional[Transport] = None, allow_http: bool = False):
        parsed = urllib.parse.urlsplit(addr or "")
        if parsed.scheme not in ("https", "http") or not parsed.hostname:
            raise KeyProviderMisconfigured("vault_addr_not_configured", provider=self.kind)
        if parsed.scheme == "http" and not (allow_http or _loopback(parsed.hostname)):
            # The token and every data key would cross the network in the clear.
            raise KeyProviderMisconfigured("vault_addr_not_https", provider=self.kind)
        self._addr = addr.rstrip("/")
        self._token = token
        self._mount, self._name = _transit_ref(f"{mount.strip('/') or 'transit'}/{key_name}")
        self._namespace = namespace
        self._timeout = timeout
        self._transport = transport or _urllib_transport

    def __repr__(self) -> str:
        return f"VaultTransitProvider(addr={self._addr!r}, key={self._mount}/{self._name})"

    def _headers(self) -> dict[str, str]:
        headers = {"X-Vault-Token": self._token()}
        if self._namespace:
            headers["X-Vault-Namespace"] = self._namespace
        return headers

    def _call(self, method: str, path: str, payload: Optional[dict] = None, *, row_call: bool = False) -> dict:
        return _call_json(self._transport, self.kind, method, f"{self._addr}/v1/{self._mount}/{path}",
                          self._headers(), payload, self._timeout, row_call=row_call)

    def key_ref(self) -> str:
        return f"{self._mount}/{self._name}"

    def _id(self, version: int) -> str:
        return f"vault-transit:{self.key_ref()}:v{version}"

    def current_key_id(self) -> str:
        data = self._call("GET", f"keys/{self._name}").get("data") or {}
        version = data.get("latest_version")
        if not isinstance(version, int) or version < 1:
            raise KeyProviderDenied("transit_key_missing", provider=self.kind)
        return self._id(version)

    def rotate(self) -> str:
        """Ask Transit for a new key version; returns its master_key_id. Rows wrapped under the
        older version still unwrap (Transit keeps it) until run_data_keys re-wraps them."""
        self._call("POST", f"keys/{self._name}/rotate", {})
        return self.current_key_id()

    def wrap(self, dek: bytes, aad: bytes) -> WrappedKey:
        data = self._call("POST", f"encrypt/{self._name}",
                          {"plaintext": _b64(dek), "associated_data": _b64(aad)}).get("data") or {}
        ciphertext = str(data.get("ciphertext") or "")
        parts = ciphertext.split(":", 2)
        if len(parts) != 3 or parts[0] != "vault" or not parts[1].startswith("v") or not parts[1][1:].isdigit():
            raise KeyProviderDenied("bad_response", provider=self.kind)
        return WrappedKey(self.kind, self._id(int(parts[1][1:])), ciphertext.encode("ascii"))

    def unwrap(self, wrapped: WrappedKey, aad: bytes) -> bytes:
        if not wrapped.master_key_id.startswith(f"vault-transit:{self.key_ref()}:v"):
            raise KeyProviderDenied("key_not_allowed", provider=self.kind)
        data = self._call("POST", f"decrypt/{self._name}",
                          {"ciphertext": bytes(wrapped.blob).decode("ascii", "replace"),
                           "associated_data": _b64(aad)}, row_call=True).get("data") or {}
        if "plaintext" not in data:
            raise KeyProviderDenied("bad_response", provider=self.kind)
        return _unb64(data["plaintext"], self.kind)

    def health(self) -> dict[str, Any]:
        try:
            return {"ok": True, "kind": self.kind, "current": self.current_key_id()}
        except KeyProviderError as exc:
            return {"ok": False, "kind": self.kind, "error": exc.code, "transient": exc.transient}


# ---- AWS KMS -----------------------------------------------------------------------------------------

#: Errors that are about THIS ciphertext; every other refusal is about BOSS's access to the key.
_AWS_ROW_CODES = ("InvalidCiphertextException", "IncorrectKeyException")
_AWS_TRANSIENT = ("ThrottlingException", "KMSInternalException", "DependencyTimeoutException",
                  "ServiceUnavailableException", "LimitExceededException")


class AwsKmsProvider:
    """AWS KMS through boto3 (already a dependency). Credentials come from the default chain (an
    instance role, IRSA, or the environment). `key` may be an alias; `master_key_id` is always
    the key ARN — from DescribeKey when registering, from Encrypt's KeyId when wrapping — so a
    retargeted alias shows up as a new key and is re-wrapped. AWS rotates a key's backing
    material in place and keeps decrypting, so that needs no re-wrap. The AAD reaches KMS only as
    a digest in the encryption context.

    Decrypt names the ARN, which must be ALLOWED: one the configured refs resolve to now (asked
    again, at most every REFRESH_S, when an ARN is missing — an alias retargeted while BOSS runs),
    one this process's own Encrypt under a configured ref returned, or one the registry recorded
    for a configured ref (`allow_registered`: run_data_master_keys keeps each ref → ARN BOSS
    observed, so rows under an alias's OLD key stay readable after a restart, until re-wrapped)."""

    REFRESH_S = 10.0

    kind = "aws-kms"
    binds_aad = True

    def __init__(self, key_id: str, *, region: Optional[str] = None, client: Any = None,
                 allowed: Optional[list[str]] = None):
        if not key_id:
            raise KeyProviderMisconfigured("aws_kms_key_not_configured", provider=self.kind)
        self._key = key_id
        self._region = region
        self._client = client
        self._allowed_refs = list(dict.fromkeys([key_id, *(allowed or [])]))
        self._allowed_arns: Optional[set[str]] = None
        self._seen: set[str] = set()           # Encrypt responses and registry entries
        self._resolved_at = 0.0
        self._lock = threading.Lock()

    def __repr__(self) -> str:
        return f"AwsKmsProvider(key={self._key!r})"

    def _kms(self) -> Any:
        if self._client is None:
            import boto3

            self._client = boto3.client("kms", region_name=self._region) if self._region else boto3.client("kms")
        return self._client

    def _run(self, fn: Callable[[], Any], *, row_call: bool = False) -> Any:
        try:
            return fn()
        except KeyProviderError:
            raise
        except Exception as exc:  # noqa: BLE001 — botocore errors, mapped without their message
            code = ""
            response = getattr(exc, "response", None)
            if isinstance(response, dict):
                code = str((response.get("Error") or {}).get("Code") or "")
            if code in _AWS_TRANSIENT or not response:
                raise KeyProviderUnavailable(f"aws:{code or type(exc).__name__}", provider=self.kind) from None
            if row_call and code in _AWS_ROW_CODES:
                raise KeyUnwrapRefused(f"aws:{code}", provider=self.kind) from None
            raise KeyProviderDenied(f"aws:{code}", provider=self.kind) from None

    def _arn_of(self, ref: str) -> str:
        out = self._run(lambda: self._kms().describe_key(KeyId=ref))
        arn = str(((out or {}).get("KeyMetadata") or {}).get("Arn") or "")
        if not arn.startswith("arn:"):
            raise KeyProviderDenied("aws:no_arn", provider=self.kind)
        return arn

    def _resolve(self) -> None:
        arns = {self._arn_of(ref) for ref in self._allowed_refs}
        with self._lock:
            self._allowed_arns = arns
            self._resolved_at = time.monotonic()

    def _is_allowed(self, arn: str) -> bool:
        with self._lock:
            if arn in self._seen or (self._allowed_arns is not None and arn in self._allowed_arns):
                return True
            stale = self._allowed_arns is None or time.monotonic() - self._resolved_at > self.REFRESH_S
        if stale:
            self._resolve()
            with self._lock:
                return arn in (self._allowed_arns or set())
        return False

    def allow_registered(self, master_key_id: str, key_ref: str) -> None:
        """The registry recorded that configured ref `key_ref` resolved to this ARN (a master key
        row: key_ref → master_key_id). Only a ref this provider is configured with counts."""
        if key_ref in self._allowed_refs and master_key_id.startswith("aws-kms:arn:"):
            with self._lock:
                self._seen.add(master_key_id.split(":", 1)[1])

    def key_ref(self) -> str:
        return self._key

    def current_key_id(self) -> str:
        return f"aws-kms:{self._arn_of(self._key)}"

    def wrap(self, dek: bytes, aad: bytes) -> WrappedKey:
        out = self._run(lambda: self._kms().encrypt(KeyId=self._key, Plaintext=dek,
                                                    EncryptionContext={"boss-aad-sha256": aad_digest(aad)}))
        arn = str(out.get("KeyId") or "")
        if not arn.startswith("arn:"):
            raise KeyProviderDenied("aws:no_arn", provider=self.kind)
        with self._lock:
            self._seen.add(arn)       # AWS said a configured ref is this key now
        return WrappedKey(self.kind, f"aws-kms:{arn}", bytes(out["CiphertextBlob"]))

    def unwrap(self, wrapped: WrappedKey, aad: bytes) -> bytes:
        arn = wrapped.master_key_id.split(":", 1)[1] if wrapped.master_key_id.startswith("aws-kms:") else ""
        if not arn or not self._is_allowed(arn):
            raise KeyProviderDenied("key_not_allowed", provider=self.kind)
        out = self._run(lambda: self._kms().decrypt(KeyId=arn, CiphertextBlob=bytes(wrapped.blob),
                                                    EncryptionContext={"boss-aad-sha256": aad_digest(aad)}),
                        row_call=True)
        return bytes(out["Plaintext"])

    def health(self) -> dict[str, Any]:
        try:
            return {"ok": True, "kind": self.kind, "current": self.current_key_id()}
        except KeyProviderError as exc:
            return {"ok": False, "kind": self.kind, "error": exc.code, "transient": exc.transient}


# ---- cloud access tokens (GCP, Azure) ----------------------------------------------------------------

class _MetadataToken:
    """A bearer token from the platform's own identity (GCE/GKE metadata server, Azure IMDS),
    cached until a minute before it expires. Only the expiry is ever inspected."""

    def __init__(self, url: str, headers: Mapping[str, str], transport: Transport, provider: str):
        self._url, self._headers, self._transport, self._provider = url, dict(headers), transport, provider
        self._value: Optional[str] = None
        self._until = 0.0
        self._lock = threading.Lock()

    def __call__(self) -> str:
        with self._lock:
            if self._value and time.monotonic() < self._until:
                return self._value
            data = _call_json(self._transport, self._provider, "GET", self._url, self._headers, None, 5.0)
            token = data.get("access_token")
            if not token:
                raise KeyProviderMisconfigured("no_platform_identity", provider=self._provider)
            self._value = str(token)
            self._until = time.monotonic() + max(0, int(data.get("expires_in") or 300) - 60)
            return self._value


_GCP_KEY = re.compile(r"^projects/[a-z0-9-]+/locations/[a-z0-9-]+/keyRings/[A-Za-z0-9_-]+/cryptoKeys/[A-Za-z0-9_-]+$")


class GcpKmsProvider:
    """Cloud KMS REST v1. `key_name` = projects/P/locations/L/keyRings/R/cryptoKeys/K. Encrypt
    picks the primary version and says which (`name`); decrypt finds it from the ciphertext.
    The token only ever goes to cloudkms.googleapis.com, for the configured key."""

    kind = "gcp-kms"
    binds_aad = True
    _API = "https://cloudkms.googleapis.com/v1"

    def __init__(self, key_name: str, token: Optional[Callable[[], str]] = None, *,
                 timeout: float = 10.0, transport: Optional[Transport] = None):
        key_name = (key_name or "").strip("/")
        if not _GCP_KEY.fullmatch(key_name):
            raise KeyProviderMisconfigured("gcp_kms_key_not_configured", provider=self.kind)
        self._name = key_name
        self._transport = transport or _urllib_transport
        self._token = token or _MetadataToken(
            "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token",
            {"Metadata-Flavor": "Google"}, self._transport, self.kind)
        self._timeout = timeout

    def __repr__(self) -> str:
        return f"GcpKmsProvider(key={self._name!r})"

    def _call(self, verb: str, payload: dict, *, row_call: bool = False) -> dict:
        return _call_json(self._transport, self.kind, "POST", f"{self._API}/{self._name}:{verb}",
                          {"Authorization": f"Bearer {self._token()}"}, payload, self._timeout, row_call=row_call)

    def key_ref(self) -> str:
        return self._name

    def current_key_id(self) -> str:
        """Unversioned; the version a wrap used is what gets registered (run_data_keys._canary)."""
        return f"gcp-kms:{self._name}"

    def wrap(self, dek: bytes, aad: bytes) -> WrappedKey:
        out = self._call("encrypt", {"plaintext": _b64(dek),
                                     "additionalAuthenticatedData": _b64(aad_digest(aad).encode())})
        version = str(out.get("name") or "")
        if "ciphertext" not in out or not version.startswith(self._name + "/cryptoKeyVersions/"):
            raise KeyProviderDenied("bad_response", provider=self.kind)
        return WrappedKey(self.kind, f"gcp-kms:{version}", _unb64(out["ciphertext"], self.kind))

    def unwrap(self, wrapped: WrappedKey, aad: bytes) -> bytes:
        if not wrapped.master_key_id.startswith(f"gcp-kms:{self._name}"):
            raise KeyProviderDenied("key_not_allowed", provider=self.kind)
        out = self._call("decrypt", {"ciphertext": _b64(bytes(wrapped.blob)),
                                     "additionalAuthenticatedData": _b64(aad_digest(aad).encode())}, row_call=True)
        if "plaintext" not in out:
            raise KeyProviderDenied("bad_response", provider=self.kind)
        return _unb64(out["plaintext"], self.kind)

    def health(self) -> dict[str, Any]:
        try:
            _call_json(self._transport, self.kind, "GET", f"{self._API}/{self._name}",
                       {"Authorization": f"Bearer {self._token()}"}, None, self._timeout)
            return {"ok": True, "kind": self.kind, "current": self.current_key_id()}
        except KeyProviderError as exc:
            return {"ok": False, "kind": self.kind, "error": exc.code, "transient": exc.transient}


_AZURE_KEY = re.compile(r"^https://([a-z0-9-]+\.vault\.(?:azure\.net|azure\.cn|usgovcloudapi\.net|"
                        r"microsoftazure\.de)|[a-z0-9-]+\.managedhsm\.azure\.net)/keys/([A-Za-z0-9-]+)(?:/([A-Za-z0-9]+))?$")


def _azure_parts(url: str) -> tuple[str, str, Optional[str]]:
    match = _AZURE_KEY.fullmatch(url or "")
    if not match:
        raise KeyProviderMisconfigured("azure_key_not_configured", provider="azure-keyvault")
    return match.group(1), match.group(2), match.group(3)


class AzureKeyVaultProvider:
    """Azure Key Vault keys REST (api-version 7.4): wrapkey/unwrapkey with RSA-OAEP-256. `key_id`
    = https://<vault>.vault.azure.net/keys/<name>[/<version>]; the response's `kid` names the
    version that wrapped, which becomes `master_key_id`. The managed-identity token is sent ONLY
    to the configured vault host, for the configured key name: a `kid` from a response or the
    database that names another host or key is refused before any request. Key Vault has no AAD
    for wrapkey; the binding tag (run_data_keys.py) carries the run binding on this provider."""

    kind = "azure-keyvault"
    binds_aad = False
    _API_VERSION = "7.4"

    def __init__(self, key_id: str, token: Optional[Callable[[], str]] = None, *,
                 timeout: float = 10.0, transport: Optional[Transport] = None):
        self._host, self._name, self._version = _azure_parts((key_id or "").rstrip("/"))
        self._key = f"https://{self._host}/keys/{self._name}" + (f"/{self._version}" if self._version else "")
        self._transport = transport or _urllib_transport
        self._token = token or _MetadataToken(
            "http://169.254.169.254/metadata/identity/oauth2/token?api-version=2018-02-01"
            "&resource=https%3A%2F%2Fvault.azure.net", {"Metadata": "true"}, self._transport, self.kind)
        self._timeout = timeout

    def __repr__(self) -> str:
        return f"AzureKeyVaultProvider(key={self._key!r})"

    def _own(self, kid: str) -> str:
        """`kid` only if it is THIS key at THIS vault (any version); else refused, unsent."""
        try:
            host, name, version = _azure_parts(kid)
        except KeyProviderMisconfigured:
            raise KeyProviderDenied("key_not_allowed", provider=self.kind) from None
        if host != self._host or name != self._name or not version:
            raise KeyProviderDenied("key_not_allowed", provider=self.kind)
        return f"https://{host}/keys/{name}/{version}"

    def _call(self, method: str, url: str, payload: Optional[dict], *, row_call: bool = False) -> dict:
        return _call_json(self._transport, self.kind, method, f"{url}?api-version={self._API_VERSION}",
                          {"Authorization": f"Bearer {self._token()}"}, payload, self._timeout, row_call=row_call)

    def key_ref(self) -> str:
        return self._key

    def current_key_id(self) -> str:
        """Unversioned unless configured with a version; the version a wrap used is registered."""
        return f"azure-keyvault:{self._key}"

    def wrap(self, dek: bytes, aad: bytes) -> WrappedKey:
        out = self._call("POST", f"{self._key}/wrapkey",
                         {"alg": "RSA-OAEP-256", "value": base64.urlsafe_b64encode(dek).decode().rstrip("=")})
        if "value" not in out:
            raise KeyProviderDenied("bad_response", provider=self.kind)
        kid = self._own(str(out.get("kid") or ""))
        return WrappedKey(self.kind, f"azure-keyvault:{kid}", _unb64(out["value"], self.kind, urlsafe=True))

    def unwrap(self, wrapped: WrappedKey, aad: bytes) -> bytes:
        if not wrapped.master_key_id.startswith("azure-keyvault:"):
            raise KeyProviderDenied("key_not_allowed", provider=self.kind)
        kid = self._own(wrapped.master_key_id.split(":", 1)[1])
        out = self._call("POST", f"{kid}/unwrapkey",
                         {"alg": "RSA-OAEP-256",
                          "value": base64.urlsafe_b64encode(bytes(wrapped.blob)).decode().rstrip("=")}, row_call=True)
        if "value" not in out:
            raise KeyProviderDenied("bad_response", provider=self.kind)
        return _unb64(out["value"], self.kind, urlsafe=True)

    def health(self) -> dict[str, Any]:
        try:
            out = self._call("GET", self._key, None)
            if not ((out.get("attributes") or {}).get("enabled", True)):
                return {"ok": False, "kind": self.kind, "error": "key_disabled", "transient": False}
            return {"ok": True, "kind": self.kind, "current": self.current_key_id()}
        except KeyProviderError as exc:
            return {"ok": False, "kind": self.kind, "error": exc.code, "transient": exc.transient}


# ---- building providers from configuration -----------------------------------------------------------

def configured_provider_kind(environ: Optional[Mapping[str, str]] = None) -> str:
    env = os.environ if environ is None else environ
    kind = (env.get(PROVIDER_ENV) or "file").strip().lower()
    if kind not in PROVIDERS:
        raise KeyProviderMisconfigured("unknown_provider")
    return kind


def keyring_dir(environ: Optional[Mapping[str, str]] = None) -> str:
    env = os.environ if environ is None else environ
    return env.get(KEYRING_DIR_ENV) or DEFAULT_KEYRING_DIR


def _allowed(kind: str, key_ref: Optional[str], configured: list[str], same: Callable[[str, str], bool]) -> str:
    """The key to build: the first configured one, or `key_ref` (from the database) only when it
    is the same key as one the environment configures. Never a key the configuration lacks."""
    if not configured:
        raise KeyProviderMisconfigured("key_not_configured", provider=kind)
    if not key_ref:
        return configured[0]
    for ref in configured:
        if same(key_ref, ref):
            return ref
    raise KeyProviderDenied("key_not_allowed", provider=kind)


def build_provider(kind: str, key_ref: Optional[str] = None, *,
                   environ: Optional[Mapping[str, str]] = None,
                   transport: Optional[Transport] = None, aws_client: Any = None) -> MasterKeyProvider:
    """One provider. `key_ref` (from the database registry) names WHICH key, so a rotation from
    one key or provider to another can still build the old one; it must match a key the
    environment configures (each setting takes a comma-separated list, current first).
    Credentials and addresses come from the environment only."""
    env = os.environ if environ is None else environ
    if kind == "file":
        provider = FileKeyProvider(keyring_dir(env))
        if key_ref:
            provider.set_active(key_ref)
        return provider
    if kind == "vault-transit":
        default = f"{env.get('BOSS_RUN_DATA_VAULT_TRANSIT_MOUNT') or 'transit'}/{env.get('BOSS_RUN_DATA_VAULT_KEY') or 'boss-run-data'}"
        configured = _refs(env.get("BOSS_RUN_DATA_VAULT_KEYS")) or [default]
        ref = _allowed(kind, key_ref, configured, lambda a, b: _transit_ref(a) == _transit_ref(b))
        mount, name = _transit_ref(ref)
        return VaultTransitProvider(
            env.get("BOSS_RUN_DATA_VAULT_ADDR") or env.get("BOSS_VAULT_ADDR") or "",
            _secret_from("BOSS_RUN_DATA_VAULT_TOKEN_FILE", "BOSS_RUN_DATA_VAULT_TOKEN", env),
            key_name=name, mount=mount,
            namespace=env.get("BOSS_RUN_DATA_VAULT_NAMESPACE") or env.get("BOSS_VAULT_NAMESPACE") or "",
            transport=transport,
            allow_http=(env.get(VAULT_ALLOW_HTTP_ENV) or "").strip().lower() in ("1", "true", "yes"))
    if kind == "aws-kms":
        configured = _refs(env.get("BOSS_RUN_DATA_AWS_KMS_KEY_ID"))
        ref = _allowed(kind, key_ref, configured, lambda a, b: a == b)
        return AwsKmsProvider(ref, region=env.get("BOSS_RUN_DATA_AWS_REGION") or env.get("AWS_REGION"),
                              client=aws_client, allowed=configured)
    if kind == "gcp-kms":
        configured = _refs(env.get("BOSS_RUN_DATA_GCP_KMS_KEY"))
        ref = _allowed(kind, key_ref, configured, lambda a, b: a.strip("/") == b.strip("/"))
        return GcpKmsProvider(ref, transport=transport)
    if kind == "azure-keyvault":
        configured = _refs(env.get("BOSS_RUN_DATA_AZURE_KEY_ID"))

        def same(a: str, b: str) -> bool:
            try:
                return _azure_parts(a.rstrip("/"))[:2] == _azure_parts(b.rstrip("/"))[:2]
            except KeyProviderError:
                return False
        return AzureKeyVaultProvider(_allowed(kind, key_ref, configured, same), transport=transport)
    raise KeyProviderMisconfigured("unknown_provider")


__all__ = [
    "PROVIDERS", "AwsKmsProvider", "AzureKeyVaultProvider", "FileKeyProvider", "GcpKmsProvider",
    "KeyProviderDenied", "KeyProviderError", "KeyProviderMisconfigured", "KeyProviderUnavailable",
    "KeyUnwrapRefused", "MasterKeyProvider", "VaultTransitProvider", "WrappedKey", "aad_digest",
    "build_provider", "configured_provider_kind", "create_file_key", "export_keyring", "file_key_id",
    "keyring_dir", "keyring_in_backed_up_volume",
]
