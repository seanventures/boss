"""Where secret VALUES actually live, and the one place a reference becomes one.

BOSS's stance, already encoded in `secret_refs` (`raw_secret_stored: false`), is that it holds
REFERENCES and never the material. That is right and this module keeps it: a backend is an
external place that holds values, and BOSS asks for one only at the moment it is used.

The gap this closes: `deployment_targets.secret_refs` was populated on every target and read by
nothing. `deploy_service._ssh_key_file()` consulted a single global setting, so every SSH
target necessarily shared one credential and onboarding a second host meant editing `.env` and
restarting the API. A binding recorded per target and ignored per deploy is the same defect
this codebase keeps paying for — declared, stored, wired to nothing.

Rules that hold for every backend:

  * `get()` is called at the moment of use and the value is never persisted by BOSS — not into
    `deployment_runs`, not into an event, not into a plan, not into a log line.
  * `list_keys()` returns KEYS. There is no backend method that lists values, because an
    interface that can enumerate secrets will eventually enumerate them to the wrong reader.
  * A missing or unreachable secret is a *validation problem*, never an exception thrown from
    the middle of a deployment. Finding out mid-transfer is strictly worse than up front.
"""
from __future__ import annotations

import contextlib
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any, Optional, Protocol

from ..config import Settings
from . import owned_process
from ..ports import sql


class SecretUnavailable(RuntimeError):
    """A reference exists but the value cannot be obtained. Carries no secret material."""

    #: Whether asking again shortly could answer differently: the store was unreachable, timed
    #: out, rate-limited the call (429) or failed on its side (5xx).
    transient = False


class SecretNotFound(SecretUnavailable):
    """The store ANSWERED, and it does not hold this key.

    Told apart from every other `SecretUnavailable` because the two mean opposite things to a
    reader. "Absent" is an answer; "the store did not answer" is not one. They used to be the
    same exception, so a credential lookup swallowed a store that blipped under load as "there
    is no credential" — and the Claude CLI was started with no login and said "Not logged in"
    about a subscription that was connected (boss-1, 2026-10-04: one call of many concurrent
    ones, between successes on either side).
    """


class SecretStoreUnreachable(SecretUnavailable):
    """The store did not answer this time: network, timeout, 429 or 5xx. Asking again may."""

    transient = True


def _http_failure(store: str, method: str, path: str, code: int) -> SecretUnavailable:
    """The one reading of a store's HTTP status: 404 is an answer, 429/5xx a blip, else broken."""
    message = f"{store} returned {code} for {method} {path}"
    if code == 404:
        return SecretNotFound(message)
    if code == 429 or code >= 500:
        return SecretStoreUnreachable(message)
    return SecretUnavailable(message)


def _store_urlopen(req: urllib.request.Request, timeout: float, store: str) -> Any:
    """Send a secret store request through the central SSRF guard (outbound_guard, audit C-03):
    the first URL AND every redirect are checked. The store's address is the operator's own
    install setting (BOSS_VAULT_ADDR, BOSS_INFISICAL_URL, …), so a private or loopback store is
    allowed; cloud metadata and non-http(s) URLs never are, nor is a redirect to them."""
    from . import outbound_guard

    try:
        return outbound_guard.guarded_urlopen(req, timeout=timeout, allow=lambda _u: True,
                                              purpose=f"the {store}")
    except outbound_guard.OutboundRefused as refused:
        raise SecretStoreUnreachable(str(refused)) from None


class SecretBackend(Protocol):
    kind: str

    def get(self, key: str) -> str: ...
    def put(self, key: str, value: str) -> None: ...
    def list_keys(self) -> list[str]: ...
    def delete(self, key: str) -> None: ...
    def health(self) -> dict[str, Any]: ...


class EnvBackend:
    """Process environment. No rotation, no audit — acceptable for local development only."""

    kind = "environment"

    def get(self, key: str) -> str:
        from .env_refs import env_name_allowed, refusal

        if not env_name_allowed(key):
            # Never one of BOSS's own secrets, whoever bound the reference (env_refs.py).
            raise SecretUnavailable(refusal(key))
        value = os.environ.get(key)
        if not value:
            raise SecretNotFound(f"environment variable {key} is not set")
        return value

    def put(self, key: str, value: str) -> None:
        raise SecretUnavailable(
            "the environment backend is read-only: a value written into this process would "
            "vanish on restart and mislead everyone who saw it succeed")

    def list_keys(self) -> list[str]:
        # Deliberately not every env var — that would leak the shape of the whole process.
        return sorted(k for k in os.environ if k.startswith("BOSS_"))

    def delete(self, key: str) -> None:
        raise SecretUnavailable("the environment backend is read-only")

    def health(self) -> dict[str, Any]:
        return {"ok": True, "kind": self.kind, "writable": False}


# Where the file backend puts a secret that was given a NAME rather than a path.
# 0700, outside any repo, and never the working directory.
SECRETS_DIR = os.path.expanduser(
    os.environ.get("BOSS_SECRETS_DIR", "~/.config/boss/secrets"))


class FileBackend:
    """A 0600 file on the BOSS host.

    `key` may be an absolute/`~` path (an operator-managed key that BOSS only references) or a
    bare NAME, which resolves under SECRETS_DIR.

    A bare name used to be passed to `open()` unchanged, so a generated key landed in the
    process's working directory — which, for the API, is the git repository. A private key one
    `git add -A` away from being committed is a real incident, and the fix is that a name can
    never resolve relative to wherever the process happens to be running.

    Refuses a group- or world-readable file for the same reason ssh does: a private key anyone
    on the box can read is not a private key.
    """

    kind = "file"

    @staticmethod
    def _resolve(key: str) -> str:
        expanded = os.path.expanduser(key or "")
        if os.path.isabs(expanded):
            return expanded
        return os.path.join(SECRETS_DIR, os.path.basename(expanded))

    def get(self, key: str) -> str:
        path = self._resolve(key)
        from .env_refs import file_path_allowed

        if not file_path_allowed(path):
            # Never /proc/self/environ, the identity directory or the master key (env_refs.py).
            raise SecretUnavailable("a secret reference cannot read that file: it is one of "
                                    "BOSS's own or the system's, never a credential to hand on")
        if not os.path.isfile(path):
            raise SecretNotFound(f"{key} does not exist")
        if os.stat(path).st_mode & 0o077:
            raise SecretUnavailable(f"{key} is group/world readable; refusing to use it")
        with open(path, "r", encoding="utf-8") as handle:
            return handle.read()

    def put(self, key: str, value: str) -> None:
        path = self._resolve(key)
        os.makedirs(os.path.dirname(path) or ".", mode=0o700, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as handle:
            handle.write(value if value.endswith("\n") else value + "\n")

    def list_keys(self) -> list[str]:
        return []  # a filesystem is not enumerable as a secret store

    def delete(self, key: str) -> None:
        try:
            os.unlink(self._resolve(key))
        except FileNotFoundError:
            pass

    def health(self) -> dict[str, Any]:
        return {"ok": True, "kind": self.kind, "writable": True}


class PlatformSecretStoreBackend:
    """The operator's platform secret store, reached over HTTP.

    Modelled on a platform ops API, which exposes exactly the right shape:
    `GET /secrets` returns KEYS with values withheld, `GET /secret?key=`, `POST /secret`,
    `DELETE /secret?key=` — and it is backed up and mirrored off-site. BOSS uses it rather than
    growing its own vault, because a second store would be a second place for a credential to
    be stale, leaked or forgotten.
    """

    kind = "platform_secret_store"

    def __init__(self, base_url: str, token: str, timeout: int = 15):
        self._base = base_url.rstrip("/")
        self._token = token
        self._timeout = timeout

    def _call(self, method: str, path: str, payload: Optional[dict] = None) -> Any:
        req = urllib.request.Request(
            f"{self._base}{path}", method=method,
            data=json.dumps(payload).encode() if payload is not None else None,
            headers={"X-Ops-Token": self._token,
                     **({"Content-Type": "application/json"} if payload is not None else {})})
        try:
            with _store_urlopen(req, self._timeout, "platform secret store") as resp:
                body = resp.read().decode() or "{}"
        except urllib.error.HTTPError as exc:
            # The status is safe to surface; the body may echo the request, so it is not.
            raise _http_failure("platform secret store", method, path, exc.code) from None
        except SecretStoreUnreachable:
            raise                    # the guard's refusal, in its own words
        except Exception as exc:  # noqa: BLE001
            raise SecretStoreUnreachable(
                f"platform secret store unreachable: {type(exc).__name__}") from None
        try:
            return json.loads(body)
        except json.JSONDecodeError:
            return {}

    def get(self, key: str) -> str:
        data = self._call("GET", f"/secret?key={urllib.parse.quote(key)}")
        value = data.get("value") if isinstance(data, dict) else None
        if not value:
            raise SecretNotFound(f"{key} is not present in the platform secret store")
        return value

    def put(self, key: str, value: str) -> None:
        self._call("POST", "/secret", {"key": key, "value": value})

    def list_keys(self) -> list[str]:
        data = self._call("GET", "/secrets")
        if isinstance(data, dict):
            keys = data.get("keys") or data.get("secrets") or []
            return sorted(k if isinstance(k, str) else k.get("key", "") for k in keys)
        return []

    def delete(self, key: str) -> None:
        self._call("DELETE", f"/secret?key={urllib.parse.quote(key)}")

    def health(self) -> dict[str, Any]:
        try:
            self.list_keys()
            # External to this process. A redeploy does not take it with it, which is what
            # `durable_secret_backend` is asking — a store that forgets to say so is skipped,
            # and the credential lands in Postgres instead.
            return {"ok": True, "kind": self.kind, "writable": True, "durable": True}
        except SecretUnavailable as exc:
            return {"ok": False, "kind": self.kind, "error": str(exc),
                    "transient": exc.transient}



class InfisicalBackend:
    """Infisical over its HTTP API, authenticated as a machine identity.

    Added because it is what the operator's own platform already runs, so an installation can
    keep its secrets in the store it has rather than in the store BOSS would otherwise fall
    back to — Postgres, which this module says plainly is not a good place for a token.

    Two things about Infisical shape this class:

    * Auth is an exchange, not a header. A Client ID and Client Secret are POSTed to
      `/api/v1/auth/universal-auth/login` and come back as an access token that expires — two
      hours by default. So the token is cached and re-fetched before it lapses; sending a
      stale one would surface as an authentication failure in the middle of unrelated work.
    * A secret is addressed by (project, environment, path, name), not by name alone. The
      first three come from configuration and the last from the caller, so `SecretRef` keys
      keep working unchanged.
    """

    kind = "infisical"

    #: Refresh this long before the token actually expires, so a call that starts just under
    #: the wire does not finish just over it.
    _EXPIRY_MARGIN_SECONDS = 120

    def __init__(self, base_url: str, client_id: str, client_secret: str, project_id: str,
                 environment: str = "prod", secret_path: str = "/", timeout: int = 15,
                 token: str = ""):
        self._base = base_url.rstrip("/")
        self._client_id = client_id
        self._client_secret = client_secret
        #: A machine-identity token used directly, skipping the login exchange. This is what
        #: `infisical bootstrap` hands back when BOSS provisions its own instance — an identity
        #: token, not a client id/secret pair — so the bundled case has no credentials to
        #: exchange and would otherwise be unable to authenticate at all.
        self._static_token = (token or "").strip()
        self._project = project_id
        self._environment = environment or "prod"
        self._path = secret_path or "/"
        self._timeout = timeout
        self._token = ""
        self._token_expires_at = 0.0

    # ---------------------------------------------------------------- transport
    def _request(self, method: str, url: str, *, payload: Optional[dict] = None,
                 token: Optional[str] = None) -> Any:
        headers = {"Accept": "application/json"}
        if payload is not None:
            headers["Content-Type"] = "application/json"
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(
            url, method=method,
            data=json.dumps(payload).encode() if payload is not None else None,
            headers=headers)
        try:
            with _store_urlopen(req, self._timeout, "infisical") as resp:
                body = resp.read().decode() or "{}"
        except urllib.error.HTTPError as exc:
            # The status is safe to surface; the body can echo the request, and the request
            # carried either the client secret or the secret value itself.
            raise _http_failure("infisical", method, urllib.parse.urlsplit(url).path,
                                exc.code) from None
        except SecretStoreUnreachable:
            raise                    # the guard's refusal, in its own words
        except Exception as exc:  # noqa: BLE001
            raise SecretStoreUnreachable(
                f"infisical unreachable: {type(exc).__name__}") from None
        try:
            return json.loads(body)
        except json.JSONDecodeError:
            return {}

    def _access_token(self) -> str:
        if self._static_token:
            return self._static_token
        if self._token and time.time() < self._token_expires_at:
            return self._token
        data = self._request(
            "POST", f"{self._base}/api/v1/auth/universal-auth/login",
            payload={"clientId": self._client_id, "clientSecret": self._client_secret})
        token = (data or {}).get("accessToken") or ""
        if not token:
            raise SecretUnavailable("infisical did not return an access token")
        ttl = float((data or {}).get("expiresIn") or 0) or 7200.0
        self._token = token
        self._token_expires_at = time.time() + max(ttl - self._EXPIRY_MARGIN_SECONDS, 30.0)
        return token

    def _secret_url(self, key: str = "") -> str:
        # v3 `raw`, because that is what the software serves. The published API reference
        # documents a v4 surface with `projectId`; a real instance answers 404 for every v4
        # secrets path and 200 for these. Verified by probing a running container, which is the
        # only source that cannot be out of date.
        base = f"{self._base}/api/v3/secrets/raw"
        return f"{base}/{urllib.parse.quote(key, safe='')}" if key else base

    def _scope(self) -> dict:
        #: `workspaceId`, not `projectId` — the v3 name for the same thing.
        return {"workspaceId": self._project, "environment": self._environment,
                "secretPath": self._path}

    def _query(self) -> str:
        return urllib.parse.urlencode(self._scope())

    # ---------------------------------------------------------------- contract
    def get(self, key: str) -> str:
        data = self._request("GET", f"{self._secret_url(key)}?{self._query()}",
                             token=self._access_token())
        secret = (data or {}).get("secret") or data or {}
        value = secret.get("secretValue") if isinstance(secret, dict) else None
        if not value:
            raise SecretNotFound(f"{key} is not present in infisical")
        return value

    def describe(self, key: str) -> dict[str, Any]:
        """One secret's version and updatedAt — the metadata BOSS may repeat, never the value.

        What lets a reconnect say WHICH generation the store now holds, and a 401 say which
        one just ran (cli_harness.sync_rotated_credential / credential_provenance)."""
        data = self._request("GET", f"{self._secret_url(key)}?{self._query()}",
                             token=self._access_token())
        secret = (data or {}).get("secret") or data or {}
        if not isinstance(secret, dict):
            return {}
        return {"version": secret.get("version"), "updated_at": secret.get("updatedAt")}

    def put(self, key: str, value: str) -> None:
        token = self._access_token()
        payload = {**self._scope(), "secretValue": value}
        try:
            self._request("POST", self._secret_url(key), payload=payload, token=token)
        except SecretUnavailable as create_error:
            # Already there. Infisical separates create from update, so an upsert is two calls
            # and the second one is not an error path — a rotated credential takes this branch
            # every single time.
            #
            # BUT NOT EVERY FAILED CREATE IS A DUPLICATE. Treating any failure as "already
            # there" turned a malformed key into a PATCH that failed the same way, and the
            # operator was shown the PATCH — so the message named the wrong verb, the wrong
            # cause, and implied the secret existed. Both are reported now, in the order they
            # happened, because the FIRST one is the real one.
            try:
                self._request("PATCH", self._secret_url(key), payload=payload, token=token)
            except SecretUnavailable as update_error:
                raise SecretUnavailable(
                    f"could not store {key}: create failed with {create_error}; "
                    f"update then failed with {update_error}") from create_error

    def list_keys(self) -> list[str]:
        data = self._request("GET", f"{self._secret_url()}?{self._query()}",
                             token=self._access_token())
        secrets = (data or {}).get("secrets") or []
        return sorted(s.get("secretKey") or s.get("secretName") or ""
                      for s in secrets if isinstance(s, dict))

    def delete(self, key: str) -> None:
        self._request("DELETE", self._secret_url(key), payload=self._scope(),
                      token=self._access_token())

    def health(self) -> dict[str, Any]:
        try:
            keys = self.list_keys()
            # External to this process. See PlatformSecretStoreBackend.health: without
            # `durable`, a configured Infisical is skipped and channel secrets go to Postgres.
            return {"ok": True, "kind": self.kind, "writable": True, "durable": True,
                    "keys": len(keys), "environment": self._environment, "path": self._path}
        except SecretUnavailable as exc:
            return {"ok": False, "kind": self.kind, "error": str(exc),
                    "transient": exc.transient}


def _infisical_token(settings: Settings) -> str:
    """A machine-identity token, from settings or a file."""
    value = (getattr(settings, "infisical_token", "") or "").strip()
    if value:
        return value
    path = (getattr(settings, "infisical_token_file", "") or "").strip()
    if path:
        expanded = os.path.expanduser(path)
        if os.path.isfile(expanded):
            with open(expanded, "r", encoding="utf-8") as handle:
                return handle.read().strip()
    return ""


def _infisical_secret(settings: Settings) -> str:
    """The machine identity's client secret, from settings or a file. Never a data channel."""
    value = (getattr(settings, "infisical_client_secret", "") or "").strip()
    if value:
        return value
    path = (getattr(settings, "infisical_client_secret_file", "") or "").strip()
    if path:
        expanded = os.path.expanduser(path)
        if os.path.isfile(expanded):
            with open(expanded, "r", encoding="utf-8") as handle:
                return handle.read().strip()
    return ""


def _platform_token(settings: Settings) -> str:
    """Read the store token from settings or a file. Never from a data channel.

    A token that arrives in a ticket, a chat message or a file BOSS was told to read is not a
    credential, it is an instruction from an unknown author — that guard is deliberate.
    """
    token = (getattr(settings, "platform_secret_store_token", "") or "").strip()
    if token:
        return token
    path = (getattr(settings, "platform_secret_store_token_file", "") or "").strip()
    if path:
        expanded = os.path.expanduser(path)
        if os.path.isfile(expanded):
            with open(expanded, "r", encoding="utf-8") as handle:
                return handle.read().strip()
    return ""


class LocalVaultBackend:
    """AES-256-GCM encrypted files under BOSS_SECRETS_DIR/vault/ (OSS cryptography).

    Master key: ``BOSS_KMS_MASTER_KEY`` (urlsafe base64 32 bytes) or
    ``BOSS_KMS_MASTER_KEY_FILE``. When neither is set and BOSS is in test mode
    (``BOSS_KMS_ALLOW_EPHEMERAL_MASTER=true``), a process-local key is used — never
    for production.
    """

    kind = "local_vault"

    def __init__(self, root: Optional[str] = None, master_key: Optional[bytes] = None):
        self._root = os.path.expanduser(
            root
            or os.environ.get("BOSS_KMS_VAULT_DIR")
            or os.path.join(SECRETS_DIR, "vault")
        )
        self._key = master_key or _load_kms_master_key()

    def _path(self, key: str) -> str:
        safe = "".join(c if c.isalnum() or c in "._-@" else "_" for c in key)[:200]
        return os.path.join(self._root, f"{safe}.enc")

    def _owner_path(self, key: str) -> str:
        return f"{self._path(key)}.owner"

    def owner_of(self, key: str, *, connection: Any = None) -> Optional[str]:
        del connection
        owner_path = self._owner_path(key)
        if not os.path.isfile(owner_path):
            return None
        try:
            with open(owner_path, "r", encoding="utf-8") as handle:
                val = handle.read().strip()
                return val or None
        except OSError:
            return None

    def get(self, key: str) -> str:
        path = self._path(key)
        if not os.path.isfile(path):
            raise SecretNotFound(f"{key} is not present in local_vault")
        if os.stat(path).st_mode & 0o077:
            raise SecretUnavailable(f"{key} vault file is group/world readable")
        with open(path, "rb") as handle:
            blob = handle.read()
        try:
            return _aes_gcm_decrypt(self._key, blob).decode("utf-8")
        except Exception as exc:  # noqa: BLE001
            raise SecretUnavailable(f"local_vault decrypt failed for {key}") from None

    def put(self, key: str, value: str, *, owner_scope: str = "system") -> None:
        os.makedirs(self._root, mode=0o700, exist_ok=True)
        path = self._path(key)
        owner_path = self._owner_path(key)
        scope = (owner_scope or "system").strip() or "system"
        # Atomic owner claim via O_CREAT | O_EXCL (BOSSAPP-1489): two concurrent scopes
        # racing on a new key cannot both claim it, and a non-system scope cannot overwrite
        # an existing unowned legacy vault file or another scope's key.
        try:
            owner_fd = os.open(owner_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            existing = self.owner_of(key)
            if existing != scope:
                raise SecretUnavailable(f"secret key {key!r} is owned by another scope") from None
        else:
            try:
                if os.path.exists(path) and scope != "system":
                    os.close(owner_fd)
                    owner_fd = -1
                    try:
                        os.unlink(owner_path)
                    except OSError:
                        pass
                    raise SecretUnavailable(
                        f"secret key {key!r} has an unverified legacy owner; re-save under a new key"
                    )
                with os.fdopen(owner_fd, "w", encoding="utf-8") as handle:
                    owner_fd = -1
                    handle.write(scope + "\n")
            finally:
                if owner_fd >= 0:
                    os.close(owner_fd)
        blob = _aes_gcm_encrypt(self._key, (value or "").encode("utf-8"))
        tmp_path = f"{path}.{uuid.uuid4().hex}.tmp"
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(blob)
            os.replace(tmp_path, path)
        except BaseException:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise

    def list_keys(self) -> list[str]:
        if not os.path.isdir(self._root):
            return []
        out = []
        for name in os.listdir(self._root):
            if name.endswith(".enc"):
                out.append(name[: -len(".enc")])
        return sorted(out)

    def delete(self, key: str) -> None:
        for target in (self._path(key), self._owner_path(key)):
            try:
                os.unlink(target)
            except FileNotFoundError:
                pass

    def health(self) -> dict[str, Any]:
        try:
            os.makedirs(self._root, mode=0o700, exist_ok=True)
            return {
                "ok": True,
                "kind": self.kind,
                "writable": True,
                "path": self._root,
            }
        except OSError as exc:
            return {"ok": False, "kind": self.kind, "error": str(exc)}


class VaultKvBackend:
    """HashiCorp Vault / OpenBao KV v2 HTTP client (open source).

    Env: ``BOSS_VAULT_ADDR`` (or OPENBAO_ADDR), ``BOSS_VAULT_TOKEN``,
    optional ``BOSS_VAULT_KV_MOUNT`` (default ``secret``), ``BOSS_VAULT_NAMESPACE``.
    """

    kind = "vault"

    def __init__(
        self,
        addr: str,
        token: str,
        *,
        mount: str = "secret",
        namespace: str = "",
        timeout: int = 15,
    ):
        self._addr = addr.rstrip("/")
        self._token = token
        self._mount = (mount or "secret").strip("/")
        self._namespace = namespace or ""
        self._timeout = timeout

    def _headers(self) -> dict[str, str]:
        h = {"X-Vault-Token": self._token, "Content-Type": "application/json"}
        if self._namespace:
            h["X-Vault-Namespace"] = self._namespace
        return h

    def _call(self, method: str, path: str, payload: Optional[dict] = None) -> Any:
        req = urllib.request.Request(
            f"{self._addr}{path}",
            method=method,
            data=json.dumps(payload).encode() if payload is not None else None,
            headers=self._headers(),
        )
        try:
            with _store_urlopen(req, self._timeout, "vault") as resp:
                body = resp.read().decode() or "{}"
        except urllib.error.HTTPError as exc:
            raise _http_failure("vault", method, path, exc.code) from None
        except SecretStoreUnreachable:
            raise                    # the guard's refusal, in its own words
        except Exception as exc:  # noqa: BLE001
            raise SecretStoreUnreachable(
                f"vault unreachable: {type(exc).__name__}"
            ) from None
        try:
            return json.loads(body)
        except json.JSONDecodeError:
            return {}

    def get(self, key: str) -> str:
        # KV v2: GET /v1/{mount}/data/{path}
        data = self._call("GET", f"/v1/{self._mount}/data/{urllib.parse.quote(key)}")
        payload = (data.get("data") or {}).get("data") or {}
        value = payload.get("value") or payload.get("data")
        if not value:
            raise SecretNotFound(f"{key} is not present in vault")
        return str(value)

    def put(self, key: str, value: str) -> None:
        self._call(
            "POST",
            f"/v1/{self._mount}/data/{urllib.parse.quote(key)}",
            {"data": {"value": value}},
        )

    def list_keys(self) -> list[str]:
        # LIST via ?list=true
        try:
            data = self._call(
                "GET", f"/v1/{self._mount}/metadata?list=true"
            )
        except SecretUnavailable:
            return []
        keys = ((data.get("data") or {}).get("keys")) or []
        return sorted(str(k).rstrip("/") for k in keys)

    def delete(self, key: str) -> None:
        self._call("DELETE", f"/v1/{self._mount}/metadata/{urllib.parse.quote(key)}")

    def health(self) -> dict[str, Any]:
        try:
            self._call("GET", "/v1/sys/health")
            # External to this process. See PlatformSecretStoreBackend.health.
            return {"ok": True, "kind": self.kind, "writable": True, "durable": True,
                    "addr": self._addr}
        except SecretUnavailable as exc:
            return {"ok": False, "kind": self.kind, "error": str(exc),
                    "transient": exc.transient}


_EPHEMERAL_MASTER: Optional[bytes] = None


def _load_kms_master_key() -> bytes:
    global _EPHEMERAL_MASTER
    import base64

    raw = (os.environ.get("BOSS_KMS_MASTER_KEY") or "").strip()
    if not raw:
        path = (os.environ.get("BOSS_KMS_MASTER_KEY_FILE") or "").strip()
        if path and os.path.isfile(os.path.expanduser(path)):
            with open(os.path.expanduser(path), "r", encoding="utf-8") as handle:
                raw = handle.read().strip()
    if raw:
        try:
            key = base64.urlsafe_b64decode(raw.encode("ascii"))
        except Exception:
            key = raw.encode("utf-8")
        if len(key) < 32:
            key = key.ljust(32, b"\0")
        return key[:32]
    if (os.environ.get("BOSS_KMS_ALLOW_EPHEMERAL_MASTER") or "").lower() in (
        "1",
        "true",
        "yes",
    ):
        if _EPHEMERAL_MASTER is None:
            _EPHEMERAL_MASTER = os.urandom(32)
        return _EPHEMERAL_MASTER
    raise SecretUnavailable(
        "local_vault requires BOSS_KMS_MASTER_KEY or BOSS_KMS_MASTER_KEY_FILE "
        "(or BOSS_KMS_ALLOW_EPHEMERAL_MASTER=true for tests only)"
    )


def _aes_gcm_encrypt(key: bytes, plaintext: bytes) -> bytes:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    nonce = os.urandom(12)
    ct = AESGCM(key).encrypt(nonce, plaintext, None)
    return nonce + ct


def _aes_gcm_decrypt(key: bytes, blob: bytes) -> bytes:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    if len(blob) < 13:
        raise ValueError("ciphertext too short")
    nonce, ct = blob[:12], blob[12:]
    return AESGCM(key).decrypt(nonce, ct, None)


class DatabaseBackend:
    """AES-256-GCM ciphertext in Postgres. The only store that survives a container.

    THE BUG THIS EXISTS FOR: every other local backend writes under BOSS_SECRETS_DIR, which
    on a containerised install is the container's own filesystem. Deploying BOSS therefore
    DESTROYED every host credential it had generated — the deployment_hosts row still said
    "credential bound", the secret it pointed at was gone, and the console reported
    "secret 'ssh_key' is bound but unusable: … does not exist" on a host that had been
    working an hour earlier. A self-hosted operator should not have to know to mount a
    volume before the product stops losing its own keys.

    Encrypted with the same envelope as LocalVaultBackend, so the database holds ciphertext
    and the master key stays in the environment: a DB dump is not a key compromise.
    """

    kind = "database"

    def __init__(self, engine: Any = None, master_key: Optional[bytes] = None):
        self._engine = engine
        self._provisioned_key = False
        if master_key is not None:
            self._key = master_key
            return
        try:
            self._key = _load_kms_master_key()
        except SecretUnavailable:
            # NO CONFIGURED MASTER KEY. Provision one, persist it, and be honest about what
            # that is worth.
            #
            # Refusing here would reproduce the defect this class exists to fix: the previous
            # default backend was also unconfigured out of the box, so a new operator's first
            # action returned HTTP 500 and the obvious workaround (`file`) then lost the key
            # on the next deploy. A self-hosted product has to work before it is tuned.
            #
            # WHAT THIS IS AND IS NOT: with BOSS_KMS_MASTER_KEY set, the database holds
            # ciphertext and the key lives in the environment — a DB dump is not a key
            # compromise. Without it, the key sits beside the ciphertext, so this protects
            # against casual inspection and file-level leaks, NOT against someone who has the
            # database. `health()` reports which mode is in effect rather than implying the
            # stronger one.
            #
            # PROVISIONED ON THE FIRST WRITE, never on a read (R5: every GET is read-only — a
            # Viewer's first GET /v1/settings minted the key). Until something is stored there
            # is nothing to decrypt, so a read needs no key; `put` makes it.
            self._key = None
            self._provisioned_key = True

    def _read_key(self) -> Optional[bytes]:
        """The key a READ decrypts with: the configured one, else the provisioned one if it was
        ever made (None: nothing was ever stored under a provisioned key). Writes nothing."""
        if self._key is None:
            self._key = self._provisioned_key_if_present()
        return self._key

    def _write_key(self) -> bytes:
        if self._key is None:
            self._key = self._ensure_provisioned_key()
        return self._key

    @staticmethod
    def _has_owner_scope(c: Any) -> bool:
        dialect = getattr(getattr(c, "dialect", None), "name", "")
        if dialect == "sqlite":
            cols = [r[1] for r in c.execute(sql("PRAGMA table_info(secret_material)")).all()]
            return "owner_scope" in cols
        return True

    def owner_of(self, key: str, *, connection: Any = None) -> Optional[str]:
        if connection is not None:
            if not self._has_owner_scope(connection):
                return None
            row = connection.execute(
                sql("SELECT owner_scope FROM secret_material WHERE ref_key = :k"),
                {"k": key},
            ).mappings().first()
            val = str(row["owner_scope"] or "").strip() if row else ""
            return val or None
        with self._conn() as c:
            if not self._has_owner_scope(c):
                return None
            row = c.execute(
                sql("SELECT owner_scope FROM secret_material WHERE ref_key = :k"),
                {"k": key},
            ).mappings().first()
        val = str(row["owner_scope"] or "").strip() if row else ""
        return val or None

    def _ensure_provisioned_key(self) -> bytes:
        import base64

        with self._conn() as c:
            row = c.execute(sql("SELECT ciphertext FROM secret_material "
                                "WHERE ref_key = '__boss_master_key__'")).mappings().first()
            if row:
                return base64.urlsafe_b64decode(bytes(row["ciphertext"]))
            generated = os.urandom(32)
            if self._has_owner_scope(c):
                c.execute(sql(
                    "INSERT INTO secret_material (ref_key, ciphertext, owner_scope) "
                    "VALUES ('__boss_master_key__', :v, 'system') ON CONFLICT (ref_key) DO NOTHING"),
                    {"v": base64.urlsafe_b64encode(generated)})
            else:
                c.execute(sql(
                    "INSERT INTO secret_material (ref_key, ciphertext) "
                    "VALUES ('__boss_master_key__', :v) ON CONFLICT (ref_key) DO NOTHING"),
                    {"v": base64.urlsafe_b64encode(generated)})
            row = c.execute(sql("SELECT ciphertext FROM secret_material "
                                "WHERE ref_key = '__boss_master_key__'")).mappings().first()
        return base64.urlsafe_b64decode(bytes(row["ciphertext"]))

    def _conn(self):
        if self._engine is None:
            from ..db import get_engine

            self._engine = get_engine()
        return self._engine.begin()

    def get(self, key: str) -> str:
        with self._conn() as c:
            row = c.execute(sql("SELECT ciphertext FROM secret_material WHERE ref_key = :k"),
                            {"k": key}).mappings().first()
        if not row:
            raise SecretNotFound(f"{key} does not exist")
        blob = bytes(row["ciphertext"])
        key_now = self._read_key()
        if key_now is None:
            raise SecretUnavailable(f"{key} cannot be decrypted with this install's key")
        try:
            return _aes_gcm_decrypt(key_now, blob).decode("utf-8")
        except Exception:  # noqa: BLE001
            # An operator who starts without BOSS_KMS_MASTER_KEY and sets one later would
            # otherwise find every previously-stored secret undecryptable. Fall back to the
            # auto-provisioned key so that upgrade path stays non-destructive; put() re-encrypts
            # under the configured key, so material migrates as it is rewritten.
            fallback = self._provisioned_key_if_present()
            if fallback is None or fallback == self._key:
                # A value stored under another master key (an ephemeral key from an earlier run,
                # a rotated key) is UNAVAILABLE, not a crash: every reader already turns
                # SecretUnavailable into "this key cannot be read — generate a new one", while a
                # raw InvalidTag became a 500 (Infra's Roll back, found in the browser walk).
                raise SecretUnavailable(f"{key} cannot be decrypted with this install's key") from None
            try:
                return _aes_gcm_decrypt(fallback, blob).decode("utf-8")
            except Exception:  # noqa: BLE001
                raise SecretUnavailable(f"{key} cannot be decrypted with this install's key") from None

    def _provisioned_key_if_present(self) -> Optional[bytes]:
        import base64

        with self._conn() as c:
            row = c.execute(sql("SELECT ciphertext FROM secret_material "
                                "WHERE ref_key = '__boss_master_key__'")).mappings().first()
        return base64.urlsafe_b64decode(bytes(row["ciphertext"])) if row else None

    def put(self, key: str, value: str, *, owner_scope: str = "system") -> None:
        scope = (owner_scope or "system").strip() or "system"
        blob = _aes_gcm_encrypt(self._write_key(), value.encode("utf-8"))
        with self._conn() as c:
            if self._has_owner_scope(c):
                # Atomic owner claim (BOSSAPP-1489): new keys belong to `scope`; updates
                # succeed only for the same owner (or `system` adopting a legacy unowned row).
                claimed = c.execute(sql(
                    "INSERT INTO secret_material (ref_key, ciphertext, owner_scope, updated_at) "
                    "VALUES (:k, :v, :owner, CURRENT_TIMESTAMP) "
                    "ON CONFLICT (ref_key) DO UPDATE "
                    "  SET ciphertext = EXCLUDED.ciphertext, "
                    "      owner_scope = COALESCE(secret_material.owner_scope, EXCLUDED.owner_scope), "
                    "      updated_at = CURRENT_TIMESTAMP "
                    "WHERE secret_material.owner_scope = EXCLUDED.owner_scope "
                    "   OR (secret_material.owner_scope IS NULL AND EXCLUDED.owner_scope = 'system') "
                    "RETURNING ref_key, owner_scope"),
                    {"k": key, "v": blob, "owner": scope}).first()
                if claimed is None:
                    raise SecretUnavailable(f"secret key {key!r} is owned by another scope")
            else:
                c.execute(sql(
                    "INSERT INTO secret_material (ref_key, ciphertext, updated_at) "
                    "VALUES (:k, :v, CURRENT_TIMESTAMP) "
                    "ON CONFLICT (ref_key) DO UPDATE SET ciphertext = EXCLUDED.ciphertext, "
                    "                                    updated_at = CURRENT_TIMESTAMP"),
                    {"k": key, "v": blob})

    def list_keys(self) -> list[str]:
        # The provisioned master key shares this table but is not a secret anyone stored,
        # so it must not appear as one (or be deletable through the normal path).
        with self._conn() as c:
            rows = c.execute(sql("SELECT ref_key FROM secret_material "
                                 "WHERE ref_key <> '__boss_master_key__' ORDER BY ref_key")).all()
        return [r[0] for r in rows]

    def store(self, connection, project_id: str, value: str, *,
              secret_kind: str = "api_token", created_by: str = "system") -> str:
        """Encrypts `value` and creates its own project-scoped `secret_refs` row, returning the
        new reference id — for a caller that just needs *a* working reference backed by this
        backend, rather than hand-building the row and the ciphertext separately.

        Writes through the CALLER'S connection (never `self._conn()`/a second engine), so the
        row and its ciphertext land in the caller's own transaction."""
        import base64

        ref_id = f"sref_{uuid.uuid4().hex[:16]}"
        ref_key = f"db/{ref_id}"
        if self._key is None:
            row = connection.execute(sql(
                "SELECT ciphertext FROM secret_material WHERE ref_key = '__boss_master_key__'"
            )).mappings().first()
            if row:
                self._key = base64.urlsafe_b64decode(bytes(row["ciphertext"]))
            else:
                generated = os.urandom(32)
                connection.execute(sql(
                    "INSERT INTO secret_material (ref_key, ciphertext) "
                    "VALUES ('__boss_master_key__', :v) ON CONFLICT (ref_key) DO NOTHING"
                ), {"v": base64.urlsafe_b64encode(generated)})
                # Another writer may have provisioned the key between the SELECT above and this
                # INSERT: the ON CONFLICT DO NOTHING then silently no-ops, and `generated` is NOT
                # what landed in the row. Re-read the authoritative row rather than trusting the
                # value we tried to insert, so we never encrypt under a key the row doesn't hold.
                row = connection.execute(sql(
                    "SELECT ciphertext FROM secret_material WHERE ref_key = '__boss_master_key__'"
                )).mappings().first()
                self._key = base64.urlsafe_b64decode(bytes(row["ciphertext"]))
        blob = _aes_gcm_encrypt(self._key, value.encode("utf-8"))
        owner = f"project:{project_id}"
        if self._has_owner_scope(connection):
            claimed = connection.execute(sql(
                "INSERT INTO secret_material (ref_key, ciphertext, owner_scope, updated_at) "
                "VALUES (:k, :v, :owner, CURRENT_TIMESTAMP) "
                "ON CONFLICT (ref_key) DO UPDATE "
                "  SET ciphertext = EXCLUDED.ciphertext, "
                "      owner_scope = COALESCE(secret_material.owner_scope, EXCLUDED.owner_scope), "
                "      updated_at = CURRENT_TIMESTAMP "
                "WHERE secret_material.owner_scope = EXCLUDED.owner_scope "
                "RETURNING ref_key"
            ), {"k": ref_key, "v": blob, "owner": owner}).first()
            if claimed is None:
                raise SecretUnavailable(f"secret key {ref_key!r} is owned by another scope")
        else:
            connection.execute(sql(
                "INSERT INTO secret_material (ref_key, ciphertext, updated_at) "
                "VALUES (:k, :v, CURRENT_TIMESTAMP) "
                "ON CONFLICT (ref_key) DO UPDATE SET ciphertext = EXCLUDED.ciphertext, "
                "                                    updated_at = CURRENT_TIMESTAMP"
            ), {"k": ref_key, "v": blob})
        connection.execute(sql(
            "INSERT INTO secret_refs (id, project_id, scope_type, scope_id, ref_kind, ref_key, "
            "secret_kind, storage_backend, status, created_by) "
            "VALUES (:id, :p, 'project', :p, 'database', :key, :kind, 'database', 'active', :by)"
        ), {"id": ref_id, "p": project_id, "key": ref_key, "kind": secret_kind, "by": created_by})
        return ref_id

    def delete(self, key: str) -> None:
        if key == "__boss_master_key__":
            raise SecretUnavailable(
                "refusing to delete the master key — every stored secret would become "
                "undecryptable")
        with self._conn() as c:
            c.execute(sql("DELETE FROM secret_material WHERE ref_key = :k"), {"k": key})

    def health(self) -> dict[str, Any]:
        try:
            info: dict[str, Any] = {
                "ok": True,
                "kind": self.kind,
                "keys": len(self.list_keys()),
                "durable": True,
            }
            if self._provisioned_key:
                info["key_mode"] = "auto_provisioned"
                info["note"] = (
                    "No BOSS_KMS_MASTER_KEY is configured, so BOSS generated one and stored it "
                    "in the same database as the secrets. Secrets survive redeploys and are not "
                    "readable by casual inspection, but anyone with the database has both halves. "
                    "Set BOSS_KMS_MASTER_KEY to keep the key out of the database.")
            else:
                info["key_mode"] = "configured"
            return info
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "kind": self.kind, "error": str(exc)}


class IdentityGitHubBackend:
    """`identity_github:app`: the GitHub App connected in Setup › GitHub access. Nothing is stored
    under this reference: each read mints a 1-hour installation token (contents and pull requests
    write, checks read; never admin or workflows) from the App's key in the identity vault."""

    kind = "identity_github"

    def get(self, key: str) -> str:
        from boss_engine.db import begin
        from boss_engine.identity import github_setup

        from .env_refs import provider_binding, register_host_credential

        if key.startswith("user:"):
            # `identity_github:user:<principal>`: the repository a person picked after "Sign in
            # with GitHub" (github_device) is reached with THAT person's own token — never
            # mirrored into the org's token, so nobody else's build is lent it.
            from boss_engine.identity import vault

            person = key[len("user:"):]
            with begin() as db:
                token = vault.token_for_access_check(person, provider="github", db=db) if person else None
            if not token:
                raise SecretUnavailable("the person who signed in with GitHub must sign in again")
            register_host_credential(token, provider_binding("github"), "A person's GitHub sign-in")
            return token
        if key != "app":
            raise SecretUnavailable("identity_github references name the App: identity_github:app")

        try:
            with begin() as db:
                token = github_setup.installation_token_all(db)
            # The org's App: only ever GitHub's (rc6 N-1).
            register_host_credential(token, provider_binding("github"), "The org's GitHub App token")
            return token
        except github_setup.GitHubSetupError as exc:
            raise SecretUnavailable(f"the GitHub App is not usable: {exc.code}") from None
        except Exception as exc:  # noqa: BLE001 — a refusal from GitHub, a missing key
            raise SecretUnavailable(f"the GitHub App is not usable: {type(exc).__name__}") from None


def backend_for(kind: str, settings: Settings) -> SecretBackend:
    """Map a stored `ref_kind`/`storage_backend` onto an implementation."""
    normalised = (kind or "").strip().lower()
    if normalised == "identity_github":
        return IdentityGitHubBackend()
    if normalised in ("env", "environment"):
        return EnvBackend()
    if normalised in ("database", "db", "postgres"):
        return DatabaseBackend()
    if normalised in ("file", "local_runner"):
        return FileBackend()
    if normalised in ("local_vault", "kms_local", "boss_vault"):
        return LocalVaultBackend()
    if normalised in ("vault", "hashicorp_vault", "openbao"):
        addr = (
            getattr(settings, "vault_addr", None)
            or os.environ.get("BOSS_VAULT_ADDR")
            or os.environ.get("VAULT_ADDR")
            or os.environ.get("OPENBAO_ADDR")
            or ""
        ).strip()
        token = (
            getattr(settings, "vault_token", None)
            or os.environ.get("BOSS_VAULT_TOKEN")
            or os.environ.get("VAULT_TOKEN")
            or ""
        ).strip()
        mount = (
            getattr(settings, "vault_kv_mount", None)
            or os.environ.get("BOSS_VAULT_KV_MOUNT")
            or "secret"
        )
        namespace = (
            getattr(settings, "vault_namespace", None)
            or os.environ.get("BOSS_VAULT_NAMESPACE")
            or ""
        )
        if not addr or not token:
            raise SecretUnavailable(
                "vault backend requires BOSS_VAULT_ADDR and BOSS_VAULT_TOKEN"
            )
        return VaultKvBackend(addr, token, mount=str(mount), namespace=str(namespace))
    if normalised == "infisical":
        base = (getattr(settings, "infisical_url", "") or "").strip()
        client_id = (getattr(settings, "infisical_client_id", "") or "").strip()
        project = (getattr(settings, "infisical_project_id", "") or "").strip()
        client_secret = _infisical_secret(settings)
        token = _infisical_token(settings)
        # Either credential shape is enough: a machine identity to exchange, or a token that
        # already is one. A bundled instance is bootstrapped and hands back the latter.
        authenticable = bool(token) or bool(client_id and client_secret)
        if not (base and project and authenticable):
            raise SecretUnavailable(
                "infisical is not configured (BOSS_INFISICAL_URL and BOSS_INFISICAL_PROJECT_ID, "
                "plus either BOSS_INFISICAL_TOKEN or BOSS_INFISICAL_CLIENT_ID with "
                "BOSS_INFISICAL_CLIENT_SECRET or _FILE)")
        return InfisicalBackend(
            base, client_id, client_secret, project,
            environment=(getattr(settings, "infisical_environment", "") or "prod"),
            secret_path=(getattr(settings, "infisical_secret_path", "") or "/"),
            token=token)
    if normalised == "platform_secret_store":
        base = (getattr(settings, "platform_secret_store_url", "") or "").strip()
        token = _platform_token(settings)
        if not base or not token:
            raise SecretUnavailable(
                "platform secret store is not configured "
                "(BOSS_PLATFORM_SECRET_STORE_URL + _TOKEN or _TOKEN_FILE)")
        return PlatformSecretStoreBackend(base, token)
    raise SecretUnavailable(f"no secret backend for {kind!r}")


#: Tried in order when nobody has said where a secret should go. Most protected first — and
#: `database` ahead of `local_vault`, which is not an ordering by protection.
#:
#: WHY, AND IT HAS NOW HAPPENED TWICE. `local_vault` writes encrypted files under
#: BOSS_SECRETS_DIR, which on a containerised install is the CONTAINER'S OWN FILESYSTEM. A
#: deployment that mounts a named volume for artifacts and nothing for secrets — which is what
#: the shipped compose files did — destroys the lot on every `up --force-recreate`.
#:
#:   * first it destroyed the generated SSH host credentials. `DatabaseBackend` was written in
#:     response — read its docstring, it describes this exact failure — and then left BEHIND
#:     local_vault in this tuple, so nothing started using it.
#:   * on 2026-09-27 it destroyed a customer's Google OAuth client four minutes after they
#:     pasted it in, because a deploy went out in between. The console still read
#:     "configured (…rcontent.com)" from the surviving database row while the value it pointed
#:     at was gone, and their video workflow failed with "is not present in local_vault".
#:
#: Both backends use the SAME AES-GCM envelope with the master key in the environment, so this
#: costs almost nothing in protection: a database dump is not a key compromise, which is the
#: argument DatabaseBackend's own docstring already makes. A store that silently loses what it
#: was given is not the more protected option, whatever its threat model looks like on paper.
#:
#: A deployment that DOES mount a durable secrets volume can still ask for local_vault by name;
#: this is only the default when nobody has said.
_BACKEND_PREFERENCE = ("infisical", "platform_secret_store", "vault", "database", "local_vault")


def _named_store(value: str) -> Optional[str]:
    chosen = (value or "").strip().strip("'\"").lower()
    if "#" in chosen:
        chosen = chosen.split("#", 1)[0].strip()
    return chosen if chosen in ("database", "infisical") else None


def _install_recorded_store() -> Optional[str]:
    """The installer's answer in ``$BOSS_INSTALL_DIR/.env``, that one key only.

    Containers inherit BOSS_COMMUNITY_SECRET_STORE. A host bench often does not,
    and then its own Infisical settings pick a second store (BOSSAPP-1033). The
    rest of the file holds credentials and is not loaded.
    """
    root = (os.environ.get("BOSS_INSTALL_DIR") or "").strip()
    if not root:
        return None
    path = os.path.join(root, ".env")
    try:
        with open(path, encoding="utf-8") as handle:
            lines = handle.read().splitlines()
    except OSError:
        return None
    for line in lines:
        text = line.strip()
        if text.startswith("export "):
            text = text[len("export "):].strip()
        if not text or text.startswith("#") or "=" not in text:
            continue
        key, _, value = text.partition("=")
        if key.strip() != "BOSS_COMMUNITY_SECRET_STORE":
            continue
        return _named_store(value)
    return None


def _host_bench_against_install() -> bool:
    """A host process pointed at an install, not the install's own container."""
    if os.path.exists("/.dockerenv") or os.environ.get("KUBERNETES_SERVICE_HOST"):
        return False
    return bool((os.environ.get("BOSS_BENCH_DATABASE_URL") or "").strip()
                or (os.environ.get("BOSS_HOST_BENCH") or "").strip())


class InstallStoreMismatch(SecretUnavailable):
    """This process would use a different secret store than the install."""


def _refuse_divergent_host_store(kind: str) -> None:
    """A host bench must not heal a store the install did not choose.

    When the install recorded a choice, `operator_chosen_backend` already
    returned it. This is the remaining case: ambient Infisical on the host,
    and no recorded choice. Refusing beats writing a credential the containers
    will not read.
    """
    if kind != "infisical" or not _host_bench_against_install():
        return
    if operator_chosen_backend() == "infisical":
        return
    raise InstallStoreMismatch(
        "host bench must not point at a different store than the install: "
        "this process would use infisical, and the install did not choose it. "
        "Set BOSS_COMMUNITY_SECRET_STORE to the install's store, or "
        "BOSS_INSTALL_DIR to the directory whose .env records it.")


def operator_chosen_backend() -> Optional[str]:
    """The secret store the operator chose at install time, if they chose one.

    The installer asks "1 (database) or 2 (infisical)?" and writes the answer to
    BOSS_COMMUNITY_SECRET_STORE — and nothing read it. Picking "database" on a machine where
    Infisical was still running from an earlier install stored the next credential in Infisical
    anyway, because the preference order below takes "the most protected store that answers".
    An explicit choice is the operator's to make; the preference order is for when nobody chose.

    The process environment wins. A host that was not given the variable still
    sees the copy the installer wrote under BOSS_INSTALL_DIR, so the host and
    the containers name one store.
    """
    chosen = _named_store(os.environ.get("BOSS_COMMUNITY_SECRET_STORE") or "")
    return chosen if chosen else _install_recorded_store()


def database_key_is_external() -> bool:
    """Whether the database store's master key lives OUTSIDE the database.

    With BOSS_KMS_MASTER_KEY in the environment (the installer writes it to .env), Postgres holds
    only ciphertext and a database dump is not a key compromise. Without it, DatabaseBackend
    provisions a key and keeps it in Postgres beside the ciphertext — fine against casual
    inspection, not against anyone holding a backup.
    """
    try:
        _load_kms_master_key()
    except SecretUnavailable:
        return False
    return True


def durable_secret_backend(settings: Settings) -> str:
    """A backend for a secret that MUST still be there after a redeploy.

    `default_secret_backend` answers "what is the most protected store available", and for most
    secrets that is the right question. For a credential the CONSOLE writes and a WORKER reads
    back days later, it is the wrong one: the most protected store on this installation is a
    directory inside a container, and a store that loses what it was given protects nothing.

    That is not hypothetical. It destroyed the generated SSH host credentials once, and on
    2026-09-27 it destroyed a customer's Google OAuth client minutes after they pasted it in —
    twice, because the second attempt went to the same place as the first.

    So this asks a different question and takes the first backend that answers `durable: True`.
    A backend that does not SAY it is durable is not assumed to be; the ordering is otherwise
    the same, so a managed store still wins where one exists.
    """
    if operator_chosen_backend() == "database":
        return "database"
    for kind in _BACKEND_PREFERENCE:
        try:
            impl = backend_for(kind, settings)
            health = impl.health()
        except Exception:  # noqa: BLE001 — an unusable backend is simply not this one
            continue
        if health.get("ok") is False:
            continue
        if health.get("durable") is True:
            _refuse_divergent_host_store(kind)
            return kind
    # NOT `local_vault`, WHICH IS WHAT THE DEFAULT WOULD HAVE PICKED. If nothing on this
    # installation claims durability, the database is still the only store here that survives
    # the container, and saying so loudly beats writing a credential somewhere it will vanish.
    return "database"


def default_secret_backend(settings: Settings) -> str:
    """The best secret backend that actually works on THIS installation.

    A setup wizard cannot ask a first-time user which secret store they have — the whole point
    is that they have not configured anything yet — and it must not fail on the installation it
    exists to serve. So it tries the most protected option first and falls back until one
    answers: a managed store if the deployment has one, a vault if it is reachable, the local
    encrypted file vault if a master key is present, and Postgres last.

    `database` is last for a reason and is not a good place for a token; it is here because a
    wizard that refuses to complete is worse than one that completes and can be improved, and
    because the alternative an operator falls back to is a plaintext env var anyway.
    """
    return pick_default_backend(settings)[0]


def pick_default_backend(settings: Settings) -> tuple[str, list[str]]:
    """`default_secret_backend`, and the CONFIGURED stores it passed over because they did not
    answer this time (unreachable, timed out, 429, 5xx).

    The choice is made per call, by asking each store in turn whether it is healthy. So one
    blip of a configured Infisical sends that call to Postgres — which does not hold what was
    written to Infisical. For a write that is the documented fallback; for a READ it means
    "absent" is not an answer, and the reader needs to know that (cli_harness.stored_credential).
    """
    if operator_chosen_backend() == "database":
        return "database", []
    passed_over: list[str] = []
    for kind in _BACKEND_PREFERENCE:
        try:
            impl = backend_for(kind, settings)
        except SecretUnavailable:
            continue
        try:
            health = impl.health()
        except Exception as exc:  # noqa: BLE001 — an unhealthy backend is simply not this one
            passed_over.append(f"{kind}: {type(exc).__name__}")
            continue
        if health.get("ok") is False:
            if health.get("transient"):
                passed_over.append(f"{kind}: {health.get('error') or 'did not answer'}")
            continue
        _refuse_divergent_host_store(kind)
        return kind, passed_over
    return "database", passed_over


#: BOSS's own stores with ONE GLOBAL key space (secret_material.ref_key is the primary key; the
#: local vault is one file). At read time the store's own master key never resolves, and a
#: db/<id> slot only for its own reference (BOSSAPP-1286).
_GLOBAL_KEY_STORES = frozenset({"database", "local_vault"})

#: Key prefixes reserved for install/system writers (BOSSAPP-1489). Never readable through
#: a project-scoped `secret_refs` row.
_SYSTEM_KEY_PREFIXES = (
    "BOSS_SUBSCRIPTION_",
    "BOSS_LLM_GATEWAY_",
    "boss_host_jobs_seed",
    "trace_payload/",
)


def put_owned(backend: Any, key: str, value: str, *, owner_scope: str = "system") -> None:
    """Write material recording its owning scope on global-key-space backends (BOSSAPP-1489)."""
    if isinstance(backend, (DatabaseBackend, LocalVaultBackend)):
        backend.put(key, value, owner_scope=owner_scope)
    else:
        backend.put(key, value)


def _is_system_key_name(key: str) -> bool:
    if key == "__boss_master_key__":
        return True
    return any(key.startswith(prefix) for prefix in _SYSTEM_KEY_PREFIXES)


def _allowed_owners_for_ref(row: Any) -> set[str]:
    scope_type = str(row.get("scope_type") or "project").strip().lower()
    scope_id = str(row.get("scope_id") or "").strip()
    project_id = str(row.get("project_id") or "").strip()
    allowed: set[str] = set()
    if scope_type and scope_id:
        allowed.add(f"{scope_type}:{scope_id}")
    if project_id and scope_type in ("", "project", "user", "agent"):
        allowed.add(f"project:{project_id}")
    return allowed


def _material_belongs_to(row: Any, secret_ref_id: str) -> bool:
    """The master key never; aliasing keys (.. or embedded ghconn-) never (BOSSAPP-1490);
    a db/<id> or connection slot (ghconn-<id>) only for the reference it was written for."""
    key = str(row.get("ref_key") or "")
    if ".." in key:
        return False
    if "ghconn-" in key.lower() and key != f"ghconn-{secret_ref_id}":
        return False
    backend = str(row.get("storage_backend") or row.get("ref_kind") or "").lower()
    if backend not in _GLOBAL_KEY_STORES:
        return True
    if key == "__boss_master_key__":
        return False
    return not key.startswith("db/") or key == f"db/{secret_ref_id}"


def _material_owner_admits(connection: Any, row: Any, secret_ref_id: str,
                           backend: Any, *,
                           system_keys: Optional[frozenset] = None) -> Optional[str]:
    """Check recorded material ownership for global-key-space stores (BOSSAPP-1489).

    Returns a short refusal reason if access must be denied, else None.

    `system_keys` is THE SYSTEM READ PATH: BOSS reading one of its own install credentials
    (the Claude Code login, the Codex login, an org model key) BY THE NAME IT WROTE IT UNDER,
    for its own harness — never a value a project routes to an endpoint it chose. Only then may
    system material (owned by `system`, or unowned from before owner_scope existed) resolve
    through a reference row, and only when that row names exactly one of those keys. Every
    other read keeps the rule: a project reference never reads system material.
    """
    kind = str(getattr(backend, "kind", "") or "").lower()
    if kind not in _GLOBAL_KEY_STORES:
        return None
    key = str(row.get("ref_key") or "")
    owner_fn = getattr(backend, "owner_of", None)
    owner = owner_fn(key, connection=connection) if callable(owner_fn) else None
    if (system_keys and key in system_keys and _is_system_key_name(key)
            and owner in (None, "system")):
        return None
    if owner == "system":
        return "material is owned by system"
    if owner:
        if owner not in _allowed_owners_for_ref(row):
            return "material owned by another scope"
        return None
    # Pre-BOSSAPP-1489 legacy row with no recorded owner_scope yet.
    if key in (f"db/{secret_ref_id}", f"ghconn-{secret_ref_id}"):
        return None
    if _is_system_key_name(key):
        return "legacy system material cannot be read through a project reference"
    meta = row.get("metadata") or {}
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except ValueError:
            meta = {}
    if not isinstance(meta, dict) or meta.get("raw_secret_stored") is not False:
        return "legacy unowned secret must be re-saved in Setup"
    # Refuse if multiple scopes/projects reference the same unowned key.
    distinct_scopes = connection.execute(
        sql(
            "SELECT COUNT(DISTINCT COALESCE(scope_type, 'project') || ':' || "
            "       COALESCE(NULLIF(scope_id, ''), project_id)) "
            "FROM secret_refs "
            "WHERE ref_key = :k AND COALESCE(storage_backend, ref_kind) = :b "
            "  AND status <> 'revoked'"
        ),
        {"k": key, "b": kind},
    ).scalar()
    if int(distinct_scopes or 0) > 1:
        return "legacy cross-scope secret must be re-saved in Setup"
    return None


def backfill_secret_material_owners(connection: Any) -> dict[str, int]:
    """One-shot idempotent migration assigning `secret_material.owner_scope` ONLY where the
    original writer is provable (BOSSAPP-1489). Never guesses from bare or cross-scope refs."""
    counts = {"subscription": 0, "system": 0, "slots": 0, "write_through": 0,
              "unowned_remaining": 0}
    # The same re-scope db/schema.sql applies at boot (fix/claude-token-secret-ref): a reserved
    # subscription key whose every live reference is put_secret's subscription-scope row gets
    # the owner put_secret writes today, before the rest of the reserved keys become system's.
    res_sub = connection.execute(sql(
        "UPDATE secret_material sm SET owner_scope = 'project:subscription' "
        "WHERE sm.owner_scope IS NULL AND sm.ref_key LIKE 'BOSS\\_SUBSCRIPTION\\_%' "
        "  AND EXISTS (SELECT 1 FROM secret_refs sr "
        "              WHERE sr.ref_key = sm.ref_key AND sr.status <> 'revoked') "
        "  AND NOT EXISTS (SELECT 1 FROM secret_refs sr "
        "                  WHERE sr.ref_key = sm.ref_key AND sr.status <> 'revoked' "
        "                    AND (COALESCE(sr.scope_type, 'project') <> 'project' "
        "                         OR COALESCE(sr.scope_id, '') <> 'subscription'))"
    ))
    counts["subscription"] = int(getattr(res_sub, "rowcount", 0) or 0)
    res_sys = connection.execute(sql(
        "UPDATE secret_material SET owner_scope = 'system' "
        "WHERE owner_scope IS NULL AND ("
        "  ref_key = '__boss_master_key__' "
        "  OR ref_key LIKE 'BOSS_SUBSCRIPTION_%' "
        "  OR ref_key LIKE 'BOSS_LLM_GATEWAY_%' "
        "  OR ref_key = 'boss_host_jobs_seed' "
        "  OR ref_key LIKE 'trace_payload/%'"
        ")"
    ))
    counts["system"] = int(getattr(res_sys, "rowcount", 0) or 0)

    res_db = connection.execute(sql(
        "UPDATE secret_material sm "
        "SET owner_scope = 'project:' || sr.project_id "
        "FROM secret_refs sr "
        "WHERE sm.owner_scope IS NULL "
        "  AND sm.ref_key = 'db/' || sr.id"
    ))
    res_gh = connection.execute(sql(
        "UPDATE secret_material sm "
        "SET owner_scope = 'project:' || sr.project_id "
        "FROM secret_refs sr "
        "WHERE sm.owner_scope IS NULL "
        "  AND sm.ref_key = 'ghconn-' || sr.id"
    ))
    counts["slots"] = int(getattr(res_db, "rowcount", 0) or 0) + int(
        getattr(res_gh, "rowcount", 0) or 0
    )

    res_wt = connection.execute(sql(
        "WITH provable AS ("
        "  SELECT ref_key, "
        "         MIN(COALESCE(scope_type, 'project') || ':' || "
        "             COALESCE(NULLIF(scope_id, ''), project_id)) AS owner_scope "
        "  FROM secret_refs "
        "  WHERE COALESCE(storage_backend, ref_kind) = 'database' "
        "    AND status <> 'revoked' "
        "  GROUP BY ref_key "
        "  HAVING COUNT(DISTINCT COALESCE(scope_type, 'project') || ':' || "
        "                COALESCE(NULLIF(scope_id, ''), project_id)) = 1 "
        "     AND BOOL_AND(COALESCE(metadata->>'raw_secret_stored', '') = 'false') "
        ") "
        "UPDATE secret_material sm "
        "SET owner_scope = p.owner_scope "
        "FROM provable p "
        "WHERE sm.owner_scope IS NULL AND sm.ref_key = p.ref_key"
    ))
    counts["write_through"] = int(getattr(res_wt, "rowcount", 0) or 0)
    counts["unowned_remaining"] = int(connection.execute(sql(
        "SELECT COUNT(*) FROM secret_material WHERE owner_scope IS NULL"
    )).scalar() or 0)
    return counts


def flagged_legacy_secret_refs(connection: Any, project_id: str,
                               settings: Optional[Settings] = None) -> list[dict[str, Any]]:
    """Active database/local_vault refs in `project_id` that must be re-saved in Setup
    because their material is unowned, ambiguous, or owned by another scope (BOSSAPP-1489)."""
    cfg = settings or Settings()
    rows = connection.execute(sql(
        "SELECT id, project_id, scope_type, scope_id, ref_kind, ref_key, "
        "       storage_backend, status, metadata "
        "FROM secret_refs "
        "WHERE project_id = :p AND status IN ('active', 'rotating', 'rotation_due') "
        "  AND COALESCE(storage_backend, ref_kind) IN ('database', 'local_vault') "
        "ORDER BY created_at"
    ), {"p": project_id}).mappings().all()
    flagged: list[dict[str, Any]] = []
    for row in rows:
        kind = str(row["storage_backend"] or row["ref_kind"] or "").lower()
        try:
            backend = backend_for(kind, cfg)
        except SecretUnavailable:
            continue
        reason = _material_owner_admits(connection, row, str(row["id"]), backend)
        if reason:
            flagged.append({
                "secret_ref_id": row["id"],
                "ref_key": row["ref_key"],
                "storage_backend": kind,
                "reason": reason,
                "action_required": "resave_in_setup",
            })
    return flagged


def _tag_github_by_origin(value: Any, row: Any) -> Any:
    """A GitHub credential's host comes from WHERE THE SECRET LIVES (BOSSAPP-1286): a host
    environment variable bound to GitHub (BOSS_GITHUB_TOKEN, a *_GITHUB_TOKEN…) is the
    install's own credential and leaves tagged with the install's host, whatever connection names
    it; a secret stored for a connection is tagged by that connection's code."""
    if not value or str(row.get("ref_kind") or "") != "env":
        return value
    from .env_refs import binding_for

    binding = binding_for(str(row.get("ref_key") or ""))
    if binding is None or binding.provider != "github":
        return value
    from ..identity import github_urls

    return github_urls.tag(value, "")


def resolve_secret_ref(connection, secret_ref_id: str, settings: Settings,
                       project_id: Optional[str] = None, *,
                       principal: Optional[str] = None,
                       system_keys: Optional[Any] = None) -> str:
    """THE place a stored reference becomes a value.

    One function so that "which backend, which key, is it usable" is answered once. A second
    resolver would drift from this one exactly as the preview resolver and the failure taxonomy
    did, and here the drift would be silent until a deployment used the wrong credential.

    `project_id` (id-sec-final2): the project the value is used FOR. A reference of another
    project resolves only when it is scoped to the org (or workspace) that project belongs to;
    a project's own reference never reaches another project's integration. Callers that hold a
    project pass it; a reference id that came from a person always does.

    `system_keys`: only for THE SYSTEM READ (`resolve_system_ref`, the engine reading its own
    CLI login or model key by name) — see `_material_owner_admits`. Never from a request.
    """
    system_keys = frozenset(str(k) for k in system_keys if k) if system_keys else None
    row = connection.execute(
        sql("SELECT ref_kind, ref_key, storage_backend, status, project_id, scope_type, scope_id, "
            "provider, metadata FROM secret_refs WHERE id = :i"), {"i": secret_ref_id}).mappings().first()
    if not row:
        raise SecretUnavailable(f"secret ref {secret_ref_id} does not exist")
    # BOSSAPP-865: every resolution — refused or resolved — is one append-only access row
    # (services/secret_access_log.py), and a person- or agent-scoped reference resolves only for
    # that person or agent. The log never fails the resolution.
    from . import secret_access_log as _access

    who = _access.who_is_accessing(connection, project_id or row.get("project_id"))
    if principal and not who.principal:
        who.principal = principal       # the system variant (resolve_system_secret) names BOSS

    def _refuse(reason: str, message: str) -> SecretUnavailable:
        _access.record_access(connection, secret_ref_id=secret_ref_id,
                              project_id=project_id or row.get("project_id"), outcome="refused",
                              who=who, reason=reason)
        return SecretUnavailable(message)

    if project_id and row["project_id"] != project_id and not _shared_with(connection, row, project_id):
        raise _refuse("another project", f"secret ref {secret_ref_id} does not exist")
    if row["status"] not in ("active", "rotating", "rotation_due"):
        raise _refuse(f"status {row['status']}",
                      f"secret ref {secret_ref_id} is {row['status']} and must not be used")
    subject = _access.scope_admits(row, who)
    if subject is not None:
        raise _refuse(subject, f"secret ref {secret_ref_id} is {subject}")
    if not _material_belongs_to(row, secret_ref_id):
        raise _refuse("material of another scope",
                      f"secret ref {secret_ref_id} names material it was not written for")
    backend = backend_for(row["storage_backend"] or row["ref_kind"], settings)
    owner_refusal = _material_owner_admits(connection, row, secret_ref_id, backend,
                                           system_keys=system_keys)
    if owner_refusal is not None:
        raise _refuse(owner_refusal,
                      f"secret ref {secret_ref_id} refused: {owner_refusal}")
    try:
        value = backend.get(row["ref_key"])
    except SecretUnavailable as exc:
        _refuse(type(exc).__name__, str(exc))
        raise                       # the store's own exception: readers tell absent from down
    _access.record_access(connection, secret_ref_id=secret_ref_id,
                          project_id=project_id or row.get("project_id"), outcome="resolved", who=who)
    _hold_to_provider(secret_ref_id, row, value)
    # BOSSAPP-866: the value is known exactly from here on, so every output of the run it was
    # handed to (turns, tool logs, PR text) is scrubbed of it, in any encoding.
    from .run_secret_redaction import register as _register_known

    _register_known(value)
    return _tag_github_by_origin(value, row)


#: The principal a read BOSS makes for itself is recorded under (secret_access_events.principal):
#: the install's own CLI credentials — the Claude login, the Anthropic key, a harness token.
SYSTEM_PRINCIPAL = "system:boss"
#: secret_access_events.secret_ref_id for a value read from the store by name with no reference
#: row (an operator wrote it straight into the store): "store:<key>".
STORE_KEY_PREFIX = "store:"


@contextlib.contextmanager
def _audit_connection(settings: Settings, connection=None):
    """The caller's connection, else a short transaction of BOSS's own; None when the database
    cannot be reached (a read never fails because its audit row could not be written)."""
    if connection is not None:
        yield connection
        return
    try:
        from ..db import get_engine

        ctx = get_engine(settings).begin()
        own = ctx.__enter__()
    except Exception:  # noqa: BLE001 — no database here (a sandboxed child, a unit test)
        yield None
        return
    failed = False
    try:
        yield own
    except BaseException:
        failed = True
        ctx.__exit__(*sys.exc_info())
        raise
    finally:
        if not failed:
            try:
                ctx.__exit__(None, None, None)
            except Exception:  # noqa: BLE001
                pass


def resolve_system_ref(settings: Settings, keys, *, connection=None,
                       project_id: Optional[str] = None) -> Optional[str]:
    """THE SYSTEM-PRINCIPAL VARIANT of `resolve_secret_ref` (P8-pre S3, BOSSAPP-1061): BOSS
    reading one of its own install-wide credentials BY NAME (cli_harness.stored_credential —
    the Claude login, the Anthropic key, a harness token).

    Those reads called `store.get` directly, so "which run read the Anthropic key" had no
    answer in secret_access_events and no scope check applied. Now a usable reference row of
    THIS project (or shared with it by its org or workspace) stored under one of `keys`
    resolves through `resolve_secret_ref` itself — status and
    subject-scope checks (a user- or agent-scoped reference is REFUSED for any other subject,
    and the refusal is logged), one access row naming the run, the run's redaction — with the
    principal recorded as SYSTEM_PRINCIPAL. A value with no reference row is read by name by
    the caller, which records it with `record_system_read`.

    Returns the value; None when no usable reference exists (or the database cannot be
    reached), or when the reference's store no longer holds it. Raises `SecretUnavailable`
    when the store did not answer or the reference refused.
    """
    keys = [str(k) for k in keys if k]
    with _audit_connection(settings, connection) as conn:
        if conn is None:
            return None
        ref_id = _system_ref_for(conn, keys, project_id)
        if not ref_id:
            return None
        try:
            # project_id: resolve_secret_ref's own cross-project rule applies too.
            # system_keys: the install's own credential, read by the name BOSS wrote it
            # under, resolves on the system path even when its material is system-owned or
            # unowned legacy (written before owner_scope existed). The regression this fixes:
            # every Claude call failed with "legacy system material cannot be read through a
            # project reference" while Setup, reading by name, said Working.
            value = resolve_secret_ref(conn, ref_id, settings, project_id=project_id,
                                       principal=SYSTEM_PRINCIPAL, system_keys=keys)
        except SecretNotFound:
            return None                 # the reference's store lost it: read by name
        return (value or "").strip() or None


def record_system_read(settings: Settings, key: str, *, connection=None,
                       project_id: Optional[str] = None) -> None:
    """One access row for a credential read from the store BY NAME, with no reference row
    (an operator wrote it straight into the store): `store:<key>`, principal SYSTEM_PRINCIPAL.
    Never raises."""
    try:
        from . import secret_access_log as _access

        with _audit_connection(settings, connection) as conn:
            if conn is None:
                return
            who = _access.who_is_accessing(conn, project_id)
            if not who.principal:
                who.principal = SYSTEM_PRINCIPAL
            _access.record_access(conn, secret_ref_id=STORE_KEY_PREFIX + str(key),
                                  project_id=project_id, outcome="resolved", who=who)
    except Exception:  # noqa: BLE001 — the log never fails a read
        pass


def _system_ref_for(connection, keys: list, project_id: Optional[str]) -> Optional[str]:
    """The reference row a system read of `keys` resolves through, for ONE project.

    Only the run's own project's rows and the rows its org or workspace shares with it are
    candidates — never another project's (PR #104 review). A shared or project row wins; a
    person- or agent-scoped row of this project is taken only when nothing else is stored, so
    that resolve_secret_ref refuses it (and logs the refusal) for any other subject instead of
    the value being read by name past its scope. With no project, there is no reference route:
    the caller reads by name and records `store:<key>`."""
    if not project_id:
        return None
    try:
        with connection.begin_nested():
            row = connection.execute(sql(
                "SELECT sr.id FROM secret_refs sr "
                "LEFT JOIN projects p ON p.id = :p "
                "LEFT JOIN workspaces w ON w.id = p.workspace_id "
                "WHERE sr.ref_key = ANY(:keys) "
                "AND sr.status IN ('active', 'rotating', 'rotation_due') "
                "AND ((sr.project_id = :p) "
                "     OR (sr.scope_type = 'workspace' AND sr.scope_id = p.workspace_id) "
                "     OR (sr.scope_type = 'org' AND sr.scope_id = w.org_id)) "
                "AND (COALESCE(sr.scope_type, 'project') NOT IN ('user', 'agent') "
                "     OR sr.project_id = :p) "
                "ORDER BY (COALESCE(sr.scope_type, 'project') IN ('user', 'agent')), "
                "(sr.project_id = :p) DESC, sr.updated_at DESC NULLS LAST, sr.id LIMIT 1"),
                {"keys": list(keys), "p": project_id}).first()
    except Exception:  # noqa: BLE001 — a schema without the table: no reference, read by name
        return None
    return str(row[0]) if row else None


def _hold_to_provider(secret_ref_id: str, row, value: Optional[str]) -> None:
    """rc6 N-1: an org- or workspace-scoped reference is the organisation's credential, not one a
    person stored for their own integration: from here on, wherever it is attached, it may only
    be sent to its provider's endpoints (or the hosts an org admin listed in its metadata as
    `allowed_hosts`). Env references are held by name already (env_refs.check_outbound)."""
    if str(row.get("scope_type") or "project") not in ("org", "workspace"):
        return
    from .env_refs import provider_binding, register_host_credential

    metadata = row.get("metadata") or {}
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except ValueError:
            metadata = {}
    hosts = metadata.get("allowed_hosts") if isinstance(metadata, dict) else None
    prov = str(row.get("provider") or "").strip().lower()
    binding = provider_binding(row.get("provider"),
                               hosts if isinstance(hosts, (list, tuple)) else (),
                               allow_private_http=(prov == "custom"))
    register_host_credential(value, binding, f"The {row.get('scope_type')} secret {secret_ref_id}")


def _shared_with(connection, row, project_id: str) -> bool:
    """Is this reference scoped to the org or workspace `project_id` belongs to?"""
    scope = str(row.get("scope_type") or "project")
    if scope == "project":
        return False
    found = connection.execute(sql(
        "SELECT p.workspace_id, w.org_id FROM projects p JOIN workspaces w ON w.id = p.workspace_id "
        "WHERE p.id = :p"), {"p": project_id}).mappings().first()
    if not found:
        return False
    return (scope == "workspace" and row["scope_id"] == found["workspace_id"]) or \
        (scope == "org" and row["scope_id"] == found["org_id"])


def _env_path(name: str) -> Optional[str]:
    """A legacy binding's env var (it names a key FILE), read only when a reference may name it."""
    from .env_refs import env_name_allowed, refusal

    if not env_name_allowed(name):
        raise SecretUnavailable(refusal(name))
    return os.environ.get(name)


def resolve_target_secret(connection, target: dict, name: str,
                          settings: Settings) -> Optional[str]:
    """The material bound to `name` on this target, or None when nothing is bound.

    Accepts the binding shapes that actually exist in the wild:

        {"name": "ssh_key", "secret_ref_id": "sref_..."}   preferred — a managed reference
        {"name": "ssh_key", "ref": "BOSS_SSH_..._FILE"}    legacy — an env var naming a path
        "sref_..." / "env:BOSS_SSH_..._FILE"               API create_deployment_target shape
                                                          (list[str] via _normalize_string_list)

    The API historically stored secret_refs as bare strings. Phase 1's resolver only understood
    dicts, so a target onboarded through POST /v1/deployments with ``["sref_…"]`` silently fell
    through to the global SSH key — wrong-secret for every host that thought it was bound.
    Returning None (rather than raising) is reserved for "no binding at all", which is what
    keeps un-migrated targets falling back to the global setting.
    """
    for binding in target.get("secret_refs") or []:
        if isinstance(binding, str):
            token = binding.strip()
            if not token:
                continue
            # Bare strings have no `name` field. For the SSH connector (one required secret)
            # the list is the binding for that secret; ignore only when the caller asked for
            # something else so we do not invent a second meaning later.
            if name != "ssh_key":
                continue
            if token.startswith("env:"):
                path = _env_path(token[4:])
                if path:
                    return FileBackend().get(path)
                raise SecretUnavailable(
                    f"legacy env binding {token!r} is set on the target but the variable "
                    f"is unset — refusing to fall back to a different credential")
            if token.startswith("sref_") or token.startswith("secret_"):
                return resolve_secret_ref(connection, token, settings,
                                          project_id=target.get("project_id"))
            # Otherwise treat as an env var naming a key file (historical BOSS_SSH_*_FILE).
            path = _env_path(token)
            if path:
                return FileBackend().get(path)
            raise SecretUnavailable(
                f"string binding {token!r} on the target is neither a secret_ref id nor a "
                f"set env var — refusing to fall back to a different credential")
        if not isinstance(binding, dict) or binding.get("name") != name:
            continue
        ref_id = binding.get("secret_ref_id")
        if ref_id:
            return resolve_secret_ref(connection, ref_id, settings,
                                      project_id=target.get("project_id"))
        legacy = binding.get("ref")
        if legacy:
            # A legacy ref names an ENV VAR whose value is a path (that is what the existing
            # targets mean by BOSS_SSH_HOST_PRIVATE_KEY_FILE). A binding that cannot resolve
            # must not silently become a different key.
            path = _env_path(legacy)
            if path:
                return FileBackend().get(path)
            raise SecretUnavailable(
                f"legacy ref {legacy!r} is bound but unset — refusing global fallback")

    # THE HOST'S OWN KEY. A target with no explicit binding but a `host_id` uses the
    # credential its machine holds.
    #
    # Without this the fleet's central promise — "one key per host; rotating it never touches
    # the apps riding on it" — was words on a panel: `attach_target` set host_id and nothing
    # ever read it at deploy time, so an app onboarded through the wizard failed preflight with
    # "no ssh_key bound to this target" while its host sat verified two panels away.
    #
    # Resolved through the host rather than COPIED into the target on attach, deliberately.
    # A copy is a second writable home for one credential: rotate the host key and every
    # target still points at the retired one. Same reasoning that makes `target_ref` derived.
    if name == "ssh_key" and target.get("host_id") and connection is not None:
        row = connection.execute(
            sql("SELECT key_secret_ref FROM deployment_hosts WHERE id = :i"),
            {"i": target["host_id"]}).mappings().first()
        if row and row["key_secret_ref"]:
            return resolve_secret_ref(connection, row["key_secret_ref"], settings)
    return None


def fingerprint_ssh_public_key(material: str) -> Optional[str]:
    """SHA256 fingerprint of a private key's public half, for display and comparison.

    Lets an operator answer "is the key BOSS holds the one on the host?" by comparing against
    `ssh-keygen -lf`, without BOSS ever showing the secret. Returns None rather than raising:
    a fingerprint is a convenience, and failing to compute one must never fail a deployment.
    """
    import subprocess
    import tempfile

    try:
        fd, path = tempfile.mkstemp()
        try:
            with os.fdopen(fd, "w") as handle:
                handle.write(material if material.endswith("\n") else material + "\n")
            os.chmod(path, 0o600)
            out = owned_process.run(["ssh-keygen", "-lf", path], capture_output=True,
                                 text=True, timeout=15)
            if out.returncode != 0:
                return None
            parts = (out.stdout or "").split()
            return next((p for p in parts if p.startswith("SHA256:")), None)
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass
    except Exception:  # noqa: BLE001
        return None
