"""Master key providers for run data encryption (BOSSAPP-1522, docs/design/RUN_DATA_ENCRYPTION.md).

A provider holds a MASTER KEY that BOSS never sees in the clear unless the provider is the local
file keyring. It does two things: wrap a 32-byte data key, and unwrap it again. Everything else
(the data keys, their binding to a run, the data ciphertexts, rotation) is run_data_keys.py's.

    file            a keyring directory of 32-byte keys on the identity volume (the default)
    vault-transit   HashiCorp Vault / OpenBao Transit: encrypt/decrypt with associated_data
    aws-kms         AWS KMS Encrypt/Decrypt with an encryption context
    gcp-kms         Cloud KMS :encrypt/:decrypt with additionalAuthenticatedData
    azure-keyvault  Key Vault wrapkey/unwrapkey (RSA-OAEP-256; no AAD, so the binding tag in
                    run_data_keys.py is what ties a wrapped key to its run on every provider)

Rules every provider keeps:
  * key material never leaves this module in a log line, an error, an event or a repr. Errors
    carry a stable `code` and, at most, the provider kind and the HTTP status;
  * a provider's `master_key_id` names the exact key VERSION that wrapped a data key, so a
    rotation knows which rows still need re-wrapping. It is an identifier, never a secret;
  * credentials (a Vault token, a cloud access token) are read when used, from a file or the
    platform's own identity, and never stored in the database;
  * unreachable is TRANSIENT (`KeyProviderUnavailable.transient`); a refusal (wrong key,
    tampered blob, no permission) is not, and is never retried in a loop.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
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

_WRAP_LABEL = b"BOSS-RUNDATA-WRAP-v1"
_KCV_LABEL = b"BOSS-RUNDATA-KCV-v1"
_FILE_BLOB_VERSION = b"\x01"


# ---- errors ------------------------------------------------------------------------------------------

class KeyProviderError(Exception):
    """Base. `code` is a stable, secret-free reason. Never carries a key, a token or a body."""

    transient = False

    def __init__(self, code: str, *, provider: str = ""):
        super().__init__(f"{provider}: {code}" if provider else code)
        self.code = code
        self.provider = provider


class KeyProviderUnavailable(KeyProviderError):
    """The provider did not answer (network, timeout, 429, 5xx). Asking again may work."""

    transient = True


class KeyUnwrapRefused(KeyProviderError):
    """The provider answered no: a wrong key, a tampered or moved blob, or no permission."""


class KeyProviderMisconfigured(KeyProviderError):
    """The provider cannot be built from the configuration (missing key, bad id, no keyring)."""


@dataclass(frozen=True)
class WrappedKey:
    """A data key as a provider wrapped it. `blob` is ciphertext; `master_key_id` the version."""
    provider: str
    master_key_id: str
    blob: bytes = field(repr=False)


class MasterKeyProvider(Protocol):
    kind: str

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


def _urllib_transport(method: str, url: str, headers: Mapping[str, str], body: Optional[bytes],
                      timeout: float) -> tuple[int, bytes]:
    req = urllib.request.Request(url, method=method, data=body, headers=dict(headers))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:   # noqa: S310 — configured URL
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, b""        # the body is never read: it is not ours to surface
    except Exception as exc:  # noqa: BLE001
        raise KeyProviderUnavailable(f"unreachable:{type(exc).__name__}") from None


def _call_json(transport: Transport, provider: str, method: str, url: str, headers: Mapping[str, str],
               payload: Optional[dict], timeout: float) -> dict:
    body = json.dumps(payload).encode() if payload is not None else None
    try:
        status, raw = transport(method, url, {**headers, "Content-Type": "application/json"}, body, timeout)
    except KeyProviderError as exc:
        raise type(exc)(exc.code, provider=provider) from None
    except Exception as exc:  # noqa: BLE001
        raise KeyProviderUnavailable(f"unreachable:{type(exc).__name__}", provider=provider) from None
    if status == 429 or status >= 500:
        raise KeyProviderUnavailable(f"http_{status}", provider=provider)
    if status >= 400:      # 400 (a wrong AAD, a tampered blob), 401/403, 404: an answer, not a blip
        raise KeyUnwrapRefused(f"http_{status}", provider=provider)
    try:
        return json.loads(raw.decode() or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise KeyUnwrapRefused("bad_response", provider=provider) from None


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _unb64(value: Any, provider: str, *, urlsafe: bool = False) -> bytes:
    text = str(value)
    text += "=" * (-len(text) % 4)
    try:
        return base64.urlsafe_b64decode(text) if urlsafe else base64.b64decode(text, validate=True)
    except Exception:  # noqa: BLE001
        raise KeyUnwrapRefused("bad_response", provider=provider) from None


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


class FileKeyProvider:
    """A directory of keys, `<id>.key`, each 32 bytes base64. Every key in the directory can
    unwrap; ONE is current (`active_key_id`, which the database registry names). Rotation adds a
    file, re-wraps, retires the old id; the old file is deleted by the operator only after the
    last backup that needs it has expired (docs/design/RUN_DATA_ENCRYPTION.md §9)."""

    kind = "file"

    def __init__(self, keyring_dir: str | os.PathLike[str], *, active_key_id: Optional[str] = None):
        self._dir = Path(keyring_dir)
        self._active = active_key_id
        self._keys: dict[str, bytes] = {}
        self._lock = threading.Lock()
        self._load()

    def __repr__(self) -> str:      # never the keys
        return f"FileKeyProvider(dir={str(self._dir)!r}, keys={sorted(self._keys)!r})"

    def _load(self) -> None:
        keys: dict[str, bytes] = {}
        if self._dir.is_dir():
            for path in sorted(self._dir.glob("*.key")):
                try:
                    key = _parse_key(path.read_text(encoding="utf-8"))
                except OSError:
                    continue
                if key is not None:
                    keys[file_key_id(key)] = key
        with self._lock:
            self._keys = keys

    def key_ids(self) -> list[str]:
        return sorted(self._keys)

    def set_active(self, key_id: str) -> None:
        if key_id not in self._keys:
            self._load()
        if key_id not in self._keys:
            raise KeyProviderMisconfigured("key_not_in_keyring", provider=self.kind)
        self._active = key_id

    def current_key_id(self) -> str:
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
        key = self._keys.get(key_id)
        if key is None:
            self._load()
            key = self._keys.get(key_id)
        if key is None:
            raise KeyUnwrapRefused("key_not_in_keyring", provider=self.kind)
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
            return {"ok": True, "kind": self.kind, "keys": len(self._keys), "current": self.current_key_id()}
        except KeyProviderError as exc:
            return {"ok": False, "kind": self.kind, "error": exc.code}


# ---- HashiCorp Vault / OpenBao Transit ---------------------------------------------------------------

class VaultTransitProvider:
    """Transit's encryption-as-a-service: the key never leaves Vault. `associated_data` binds the
    wrap to the run (Vault >= 1.13 for AES-GCM keys); the binding tag covers older servers.
    Transit's own `keys/<name>/rotate` adds a version; the ciphertext prefix `vault:vN:` says
    which one wrapped a row, and `master_key_id` = `vault-transit:<mount>/<name>:vN`."""

    kind = "vault-transit"

    def __init__(self, addr: str, token: Callable[[], str], *, key_name: str = "boss-run-data",
                 mount: str = "transit", namespace: str = "", timeout: float = 10.0,
                 transport: Optional[Transport] = None):
        if not addr:
            raise KeyProviderMisconfigured("vault_addr_not_configured", provider=self.kind)
        self._addr = addr.rstrip("/")
        self._token = token
        self._name = key_name
        self._mount = mount.strip("/") or "transit"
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

    def _call(self, method: str, path: str, payload: Optional[dict] = None) -> dict:
        return _call_json(self._transport, self.kind, method, f"{self._addr}/v1/{self._mount}/{path}",
                          self._headers(), payload, self._timeout)

    def key_ref(self) -> str:
        return f"{self._mount}/{self._name}"

    def _id(self, version: int) -> str:
        return f"vault-transit:{self.key_ref()}:v{version}"

    def current_key_id(self) -> str:
        data = self._call("GET", f"keys/{urllib.parse.quote(self._name)}").get("data") or {}
        version = data.get("latest_version")
        if not isinstance(version, int) or version < 1:
            raise KeyProviderMisconfigured("transit_key_missing", provider=self.kind)
        return self._id(version)

    def rotate(self) -> str:
        """Ask Transit for a new key version; returns its master_key_id. Rows wrapped under the
        older version still unwrap (Transit keeps it) until run_data_keys re-wraps them."""
        self._call("POST", f"keys/{urllib.parse.quote(self._name)}/rotate", {})
        return self.current_key_id()

    def wrap(self, dek: bytes, aad: bytes) -> WrappedKey:
        data = self._call("POST", f"encrypt/{urllib.parse.quote(self._name)}",
                          {"plaintext": _b64(dek), "associated_data": _b64(aad)}).get("data") or {}
        ciphertext = str(data.get("ciphertext") or "")
        parts = ciphertext.split(":", 2)
        if len(parts) != 3 or parts[0] != "vault" or not parts[1].startswith("v") or not parts[1][1:].isdigit():
            raise KeyUnwrapRefused("bad_response", provider=self.kind)
        return WrappedKey(self.kind, self._id(int(parts[1][1:])), ciphertext.encode("ascii"))

    def unwrap(self, wrapped: WrappedKey, aad: bytes) -> bytes:
        data = self._call("POST", f"decrypt/{urllib.parse.quote(self._name)}",
                          {"ciphertext": bytes(wrapped.blob).decode("ascii", "replace"),
                           "associated_data": _b64(aad)}).get("data") or {}
        if "plaintext" not in data:
            raise KeyUnwrapRefused("bad_response", provider=self.kind)
        return _unb64(data["plaintext"], self.kind)

    def health(self) -> dict[str, Any]:
        try:
            return {"ok": True, "kind": self.kind, "current": self.current_key_id()}
        except KeyProviderError as exc:
            return {"ok": False, "kind": self.kind, "error": exc.code, "transient": exc.transient}


# ---- AWS KMS -----------------------------------------------------------------------------------------

class AwsKmsProvider:
    """AWS KMS through boto3 (already a dependency). Credentials come from the default chain (an
    instance role, IRSA, or the environment). AWS rotates a key's backing material in place and
    keeps decrypting old ciphertexts, so `master_key_id` is the key ARN; moving to ANOTHER key is
    a rotation that re-wraps. The AAD reaches KMS only as a digest in the encryption context."""

    kind = "aws-kms"

    def __init__(self, key_id: str, *, region: Optional[str] = None, client: Any = None):
        if not key_id:
            raise KeyProviderMisconfigured("aws_kms_key_not_configured", provider=self.kind)
        self._key = key_id
        self._region = region
        self._client = client

    def __repr__(self) -> str:
        return f"AwsKmsProvider(key={self._key!r})"

    def _kms(self) -> Any:
        if self._client is None:
            import boto3

            self._client = boto3.client("kms", region_name=self._region) if self._region else boto3.client("kms")
        return self._client

    def _run(self, fn: Callable[[], Any]) -> Any:
        try:
            return fn()
        except KeyProviderError:
            raise
        except Exception as exc:  # noqa: BLE001 — botocore errors, mapped without their message
            code = ""
            response = getattr(exc, "response", None)
            if isinstance(response, dict):
                code = str((response.get("Error") or {}).get("Code") or "")
            if code in ("ThrottlingException", "KMSInternalException", "DependencyTimeoutException",
                        "ServiceUnavailableException") or not response:
                raise KeyProviderUnavailable(f"aws:{code or type(exc).__name__}", provider=self.kind) from None
            raise KeyUnwrapRefused(f"aws:{code}", provider=self.kind) from None

    def key_ref(self) -> str:
        return self._key

    def current_key_id(self) -> str:
        return f"aws-kms:{self._key}"

    def wrap(self, dek: bytes, aad: bytes) -> WrappedKey:
        out = self._run(lambda: self._kms().encrypt(KeyId=self._key, Plaintext=dek,
                                                    EncryptionContext={"boss-aad-sha256": aad_digest(aad)}))
        return WrappedKey(self.kind, self.current_key_id(), bytes(out["CiphertextBlob"]))

    def unwrap(self, wrapped: WrappedKey, aad: bytes) -> bytes:
        out = self._run(lambda: self._kms().decrypt(KeyId=self._key, CiphertextBlob=bytes(wrapped.blob),
                                                    EncryptionContext={"boss-aad-sha256": aad_digest(aad)}))
        return bytes(out["Plaintext"])

    def health(self) -> dict[str, Any]:
        try:
            self._run(lambda: self._kms().describe_key(KeyId=self._key))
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


class GcpKmsProvider:
    """Cloud KMS REST v1. `key_name` = projects/P/locations/L/keyRings/R/cryptoKeys/K. Encrypt
    picks the primary version and says which (`name`); decrypt finds it from the ciphertext."""

    kind = "gcp-kms"
    _API = "https://cloudkms.googleapis.com/v1"

    def __init__(self, key_name: str, token: Optional[Callable[[], str]] = None, *,
                 timeout: float = 10.0, transport: Optional[Transport] = None):
        if not key_name or "/cryptoKeys/" not in key_name:
            raise KeyProviderMisconfigured("gcp_kms_key_not_configured", provider=self.kind)
        self._name = key_name.strip("/")
        self._transport = transport or _urllib_transport
        self._token = token or _MetadataToken(
            "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token",
            {"Metadata-Flavor": "Google"}, self._transport, self.kind)
        self._timeout = timeout

    def __repr__(self) -> str:
        return f"GcpKmsProvider(key={self._name!r})"

    def _call(self, verb: str, payload: dict) -> dict:
        return _call_json(self._transport, self.kind, "POST", f"{self._API}/{self._name}:{verb}",
                          {"Authorization": f"Bearer {self._token()}"}, payload, self._timeout)

    def key_ref(self) -> str:
        return self._name

    def current_key_id(self) -> str:
        return f"gcp-kms:{self._name}"

    def wrap(self, dek: bytes, aad: bytes) -> WrappedKey:
        out = self._call("encrypt", {"plaintext": _b64(dek),
                                     "additionalAuthenticatedData": _b64(aad_digest(aad).encode())})
        if "ciphertext" not in out:
            raise KeyUnwrapRefused("bad_response", provider=self.kind)
        version = str(out.get("name") or "")
        key_id = f"gcp-kms:{version}" if "/cryptoKeyVersions/" in version else self.current_key_id()
        return WrappedKey(self.kind, key_id, _unb64(out["ciphertext"], self.kind))

    def unwrap(self, wrapped: WrappedKey, aad: bytes) -> bytes:
        out = self._call("decrypt", {"ciphertext": _b64(bytes(wrapped.blob)),
                                     "additionalAuthenticatedData": _b64(aad_digest(aad).encode())})
        if "plaintext" not in out:
            raise KeyUnwrapRefused("bad_response", provider=self.kind)
        return _unb64(out["plaintext"], self.kind)

    def health(self) -> dict[str, Any]:
        try:
            _call_json(self._transport, self.kind, "GET", f"{self._API}/{self._name}",
                       {"Authorization": f"Bearer {self._token()}"}, None, self._timeout)
            return {"ok": True, "kind": self.kind, "current": self.current_key_id()}
        except KeyProviderError as exc:
            return {"ok": False, "kind": self.kind, "error": exc.code, "transient": exc.transient}


class AzureKeyVaultProvider:
    """Azure Key Vault keys REST (api-version 7.4): wrapkey/unwrapkey with RSA-OAEP-256. `key_id`
    = https://<vault>.vault.azure.net/keys/<name>[/<version>]; the response's `kid` names the
    version that wrapped, which becomes `master_key_id`. Key Vault has no AAD for wrapkey; the
    binding tag (run_data_keys.py) carries the run binding on this provider."""

    kind = "azure-keyvault"
    _API_VERSION = "7.4"

    def __init__(self, key_id: str, token: Optional[Callable[[], str]] = None, *,
                 timeout: float = 10.0, transport: Optional[Transport] = None):
        if not key_id.startswith("https://") or "/keys/" not in key_id:
            raise KeyProviderMisconfigured("azure_key_not_configured", provider=self.kind)
        self._key = key_id.rstrip("/")
        self._transport = transport or _urllib_transport
        self._token = token or _MetadataToken(
            "http://169.254.169.254/metadata/identity/oauth2/token?api-version=2018-02-01"
            "&resource=https%3A%2F%2Fvault.azure.net", {"Metadata": "true"}, self._transport, self.kind)
        self._timeout = timeout

    def __repr__(self) -> str:
        return f"AzureKeyVaultProvider(key={self._key!r})"

    def _call(self, url: str, payload: dict) -> dict:
        return _call_json(self._transport, self.kind, "POST", f"{url}?api-version={self._API_VERSION}",
                          {"Authorization": f"Bearer {self._token()}"}, payload, self._timeout)

    def key_ref(self) -> str:
        return self._key

    def current_key_id(self) -> str:
        return f"azure-keyvault:{self._key}"

    def wrap(self, dek: bytes, aad: bytes) -> WrappedKey:
        out = self._call(f"{self._key}/wrapkey", {"alg": "RSA-OAEP-256",
                                                  "value": base64.urlsafe_b64encode(dek).decode().rstrip("=")})
        kid = str(out.get("kid") or "")
        if "value" not in out or not kid.startswith("https://"):
            raise KeyUnwrapRefused("bad_response", provider=self.kind)
        return WrappedKey(self.kind, f"azure-keyvault:{kid}", _unb64(out["value"], self.kind, urlsafe=True))

    def unwrap(self, wrapped: WrappedKey, aad: bytes) -> bytes:
        kid = wrapped.master_key_id.split(":", 1)[1] if ":" in wrapped.master_key_id else self._key
        out = self._call(f"{kid}/unwrapkey", {"alg": "RSA-OAEP-256",
                                              "value": base64.urlsafe_b64encode(bytes(wrapped.blob)).decode().rstrip("=")})
        if "value" not in out:
            raise KeyUnwrapRefused("bad_response", provider=self.kind)
        return _unb64(out["value"], self.kind, urlsafe=True)

    def health(self) -> dict[str, Any]:
        return {"ok": True, "kind": self.kind, "current": self.current_key_id()}


# ---- building providers from configuration -----------------------------------------------------------

def configured_provider_kind(environ: Optional[Mapping[str, str]] = None) -> str:
    env = os.environ if environ is None else environ
    kind = (env.get(PROVIDER_ENV) or "file").strip().lower()
    if kind not in PROVIDERS:
        raise KeyProviderMisconfigured("unknown_provider")
    return kind


def build_provider(kind: str, key_ref: Optional[str] = None, *,
                   environ: Optional[Mapping[str, str]] = None,
                   transport: Optional[Transport] = None, aws_client: Any = None) -> MasterKeyProvider:
    """One provider. `key_ref` (from the database registry) names WHICH key, so a rotation from
    one key or provider to another can still build the old one; credentials and addresses come
    from the environment only. With no `key_ref`, the configured key is used."""
    env = os.environ if environ is None else environ
    if kind == "file":
        provider = FileKeyProvider(env.get(KEYRING_DIR_ENV) or DEFAULT_KEYRING_DIR)
        if key_ref:
            provider.set_active(key_ref)
        return provider
    if kind == "vault-transit":
        mount, _, name = (key_ref or "").partition("/")
        return VaultTransitProvider(
            env.get("BOSS_RUN_DATA_VAULT_ADDR") or env.get("BOSS_VAULT_ADDR") or "",
            _secret_from("BOSS_RUN_DATA_VAULT_TOKEN_FILE", "BOSS_RUN_DATA_VAULT_TOKEN", env),
            key_name=name or env.get("BOSS_RUN_DATA_VAULT_KEY") or "boss-run-data",
            mount=mount if name else (env.get("BOSS_RUN_DATA_VAULT_TRANSIT_MOUNT") or "transit"),
            namespace=env.get("BOSS_RUN_DATA_VAULT_NAMESPACE") or env.get("BOSS_VAULT_NAMESPACE") or "",
            transport=transport)
    if kind == "aws-kms":
        return AwsKmsProvider(key_ref or env.get("BOSS_RUN_DATA_AWS_KMS_KEY_ID") or "",
                              region=env.get("BOSS_RUN_DATA_AWS_REGION") or env.get("AWS_REGION"),
                              client=aws_client)
    if kind == "gcp-kms":
        return GcpKmsProvider(key_ref or env.get("BOSS_RUN_DATA_GCP_KMS_KEY") or "", transport=transport)
    if kind == "azure-keyvault":
        return AzureKeyVaultProvider(key_ref or env.get("BOSS_RUN_DATA_AZURE_KEY_ID") or "", transport=transport)
    raise KeyProviderMisconfigured("unknown_provider")


__all__ = [
    "PROVIDERS", "AwsKmsProvider", "AzureKeyVaultProvider", "FileKeyProvider", "GcpKmsProvider",
    "KeyProviderError", "KeyProviderMisconfigured", "KeyProviderUnavailable", "KeyUnwrapRefused",
    "MasterKeyProvider", "VaultTransitProvider", "WrappedKey", "aad_digest", "build_provider",
    "configured_provider_kind", "create_file_key", "file_key_id",
]
