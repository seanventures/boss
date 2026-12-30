"""The BOSS API as the soak's one caller, signed in ONCE per process.

Three ways in, chosen by the environment (never a credential on the command line or in a log):

  BOSS_SOAK_API_KEY
      A bearer key (a CI stack's owner key). Read from the environment only.
  BOSS_SOAK_OWNER_CLIENT=<path to an owner-client module>
      A local-owner session client of your own: a module with `load()` (reuse a saved session,
      else sign in once, MFA included) and `call(method, path, **requests_kwargs)` returning a
      requests Response.
  THE DEFAULT: the install's local OWNER, from the seeded test accounts
      (BOSS_SOAK_ACCOUNTS_FILE, else BOSS_E2E_ACCOUNTS_FILE, else ~/.boss/e2e/seed-accounts.json;
      0600, written by `boss_engine.identity.cli seed-test-accounts`). The session cookie is kept
      in BOSS_SOAK_SESSION_FILE (default ~/.boss/soak/session.json, 0600) and reused while the API
      still answers it, so a soak, its preflight and its drills sign in at most once between
      them. Localhost only.

Every way signs in AT MOST ONCE per process (MFA is rate-limited, and the API refuses a replayed
code): a session that stops answering later is recorded as `auth_lost`, never signed in again.
A 401 step_up_required is answered with the authenticator (a step-up, not a sign-in) and the
call sent once more.

Nothing this module prints or records holds a header, a cookie or a key.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import importlib.util
import json
import os
import struct
import threading
import time
from urllib import error as urlerror
from urllib import parse as urlparse
from urllib import request as urlrequest
from pathlib import Path
from typing import Any, Optional


class ApiDown(RuntimeError):
    """The API did not answer (connection refused, reset, timeout): expected during a drill."""


class Api:
    def __init__(self, base_url: str, *, timeout: float = 30.0, sign_in: bool = True):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.auth_lost = False
        self.auth_error = ""
        self._lock = threading.Lock()
        self._client = None
        self._owner: Optional[OwnerSession] = None
        self._key = os.environ.get("BOSS_SOAK_API_KEY") or None
        client_path = os.environ.get("BOSS_SOAK_OWNER_CLIENT") or ""
        if client_path and not self._key:
            self._client = _load_module(Path(client_path).expanduser())
            if hasattr(self._client, "API"):
                self._client.API = self.base_url
            self._client.load()          # THE one sign-in of this process
        elif not self._key and sign_in:
            accounts = accounts_file()
            if accounts.is_file():
                self._owner = OwnerSession(self, accounts, session_file())
                try:
                    self._owner.start()  # reuse the saved session, else THE one sign-in
                except (AuthError, ApiDown) as exc:
                    self.auth_error = str(exc)
                    self._owner = None
            else:
                self.auth_error = (f"no seeded accounts at {accounts}: seed them on the host "
                                   "(boss_engine.identity.cli seed-test-accounts) or set "
                                   "BOSS_SOAK_ACCOUNTS_FILE / BOSS_SOAK_API_KEY")
        self.principal = ""
        try:
            session = self.get("/v1/auth/session")[1] or {}
        except ApiDown:
            session = {}                 # preflight reports health: false
        self.principal = str(((session.get("principal") or {}).get("id")) or "") if isinstance(session, dict) else ""

    @property
    def mode(self) -> str:
        if self._client or self._owner:
            return "owner-session"
        return "api-key" if self._key else "anonymous"

    # -- transport ------------------------------------------------------------------------------
    def request(self, method: str, path: str, body: Any = None,
                params: Optional[dict[str, Any]] = None,
                timeout: Optional[float] = None) -> tuple[int, Any]:
        """(status, json-or-text). Raises ApiDown when nothing answered."""
        status, out = self._request(method, path, body, params, timeout)
        if (status == 401 and self._owner is not None and isinstance(out, dict)
                and out.get("error") == "step_up_required"):
            self._owner.step_up()
            status, out = self._request(method, path, body, params, timeout)
        if status == 401:
            self.auth_lost = True
        return status, out

    def _request(self, method: str, path: str, body: Any, params: Optional[dict[str, Any]],
                 timeout: Optional[float]) -> tuple[int, Any]:
        timeout = timeout or self.timeout
        if self._client is not None:
            import requests  # the owner client's own dependency

            kw: dict[str, Any] = {"timeout": timeout}
            if body is not None:
                kw["json"] = body
            if params:
                kw["params"] = params
            try:
                with self._lock:            # the client's cookie jar is shared state
                    r = self._client.call(method, path, **kw)
            except (requests.ConnectionError, requests.Timeout) as exc:
                raise ApiDown(f"{method} {path}: {type(exc).__name__}") from None
            status, text = r.status_code, r.text
        else:
            url = self.base_url + path
            if params:
                url += "?" + urlparse.urlencode(params)
            data = None if body is None else json.dumps(body).encode()
            headers = {"Accept": "application/json"}
            if data is not None:
                headers["Content-Type"] = "application/json"
            if self._key:
                headers["Authorization"] = f"Bearer {self._key}"
            elif self._owner is not None:
                headers.update(self._owner.headers(method))
            req = urlrequest.Request(url, data=data, method=method, headers=headers)
            try:
                with urlrequest.urlopen(req, timeout=timeout) as resp:
                    status, text = resp.status, resp.read().decode(errors="replace")
                    resp_headers = resp.headers
            except urlerror.HTTPError as exc:
                status, text = exc.code, exc.read().decode(errors="replace")
                resp_headers = exc.headers
            except (urlerror.URLError, ConnectionError, TimeoutError, OSError) as exc:
                raise ApiDown(f"{method} {path}: {type(exc).__name__}") from None
            if self._owner is not None and resp_headers is not None:
                self._owner.keep(resp_headers.get_all("Set-Cookie") or [])
        try:
            return status, json.loads(text) if text else None
        except json.JSONDecodeError:
            return status, text[:2000]

    def get(self, path: str, **kw: Any) -> tuple[int, Any]:
        return self.request("GET", path, **kw)

    def post(self, path: str, body: Any = None, **kw: Any) -> tuple[int, Any]:
        return self.request("POST", path, body=body if body is not None else {}, **kw)

    # -- helpers --------------------------------------------------------------------------------
    def healthy(self) -> bool:
        try:
            status, body = self.get("/health", timeout=5)
        except ApiDown:
            return False
        return status == 200 and isinstance(body, dict) and body.get("status") == "ok"

    def wait_healthy(self, timeout: float = 300.0) -> float:
        """Seconds until /health answered ok; raises TimeoutError."""
        start = time.monotonic()
        while time.monotonic() - start < timeout:
            if self.healthy():
                return round(time.monotonic() - start, 1)
            time.sleep(2)
        raise TimeoutError(f"/health not ok within {timeout:.0f}s")


def _load_module(path: Path):
    spec = importlib.util.spec_from_file_location("boss_soak_owner_client", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"BOSS_SOAK_OWNER_CLIENT: cannot import {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    for name in ("load", "call"):
        if not callable(getattr(mod, name, None)):
            raise RuntimeError(f"BOSS_SOAK_OWNER_CLIENT: {path.name} has no {name}()")
    return mod


# -- the local owner's session -------------------------------------------------------------------

class AuthError(RuntimeError):
    """A sign-in step that did not work, in words with no credential in them."""


def accounts_file() -> Path:
    raw = (os.environ.get("BOSS_SOAK_ACCOUNTS_FILE") or os.environ.get("BOSS_E2E_ACCOUNTS_FILE")
           or str(Path.home() / ".boss" / "e2e" / "seed-accounts.json"))
    return Path(raw).expanduser()


def session_file() -> Path:
    raw = os.environ.get("BOSS_SOAK_SESSION_FILE") or str(Path.home() / ".boss" / "soak" / "session.json")
    return Path(raw).expanduser()


def totp(secret_b32: str, step: int) -> str:
    clean = secret_b32.replace(" ", "").upper()
    key = base64.b32decode(clean + "=" * (-len(clean) % 8))
    digest = hmac.new(key, struct.pack(">Q", step), hashlib.sha1).digest()
    o = digest[-1] & 0x0F
    return f"{(struct.unpack('>I', digest[o:o + 4])[0] & 0x7FFFFFFF) % 1_000_000:06d}"


def is_private(mode: int) -> bool:
    """Only its owner can read or write it (0600 or tighter)."""
    return not mode & 0o077


def _localhost(url: str) -> bool:
    host = (urlparse.urlparse(url).hostname or "").lower()
    return host in ("localhost", "127.0.0.1", "::1")


class OwnerSession:
    """The seeded local owner, signed in as the console does (password, then the authenticator),
    its cookie and CSRF token kept in a 0600 file and reused. Never prints or raises a value."""

    def __init__(self, api: "Api", accounts: Path, state: Path):
        self.api, self.accounts, self.state = api, accounts, state
        self.origin = os.environ.get("BOSS_SOAK_ORIGIN") or "http://localhost:3000"
        self.cookies: dict[str, str] = {}
        self.csrf = ""
        self.signed_in = 0              # sign-ins THIS process made: never more than one
        self._last_step = -1

    # the account, read when needed and never kept in a field a repr could show
    def _owner(self) -> dict[str, Any]:
        if not is_private(self.accounts.stat().st_mode):
            raise AuthError(f"{self.accounts} is readable by others; chmod 600 it first")
        text = self.accounts.read_text()
        doc = json.loads(text[text.index("{"):])
        for person in doc.get("people", []):
            if person.get("role") == "owner":
                return person
        raise AuthError(f"{self.accounts} has no owner account")

    def headers(self, method: str) -> dict[str, str]:
        h = {"Origin": self.origin}
        if self.cookies:
            h["Cookie"] = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
        if method != "GET" and self.csrf:
            h["X-Boss-CSRF"] = self.csrf
        return h

    def keep(self, set_cookies: list[str]) -> None:
        for line in set_cookies:
            name, _, rest = line.partition("=")
            value = rest.split(";", 1)[0]
            expired = "max-age=0" in rest.lower().replace(" ", "")
            if value and not expired:
                self.cookies[name.strip()] = value
            else:
                self.cookies.pop(name.strip(), None)

    def _session(self) -> dict[str, Any]:
        status, body = self.api._request("GET", "/v1/auth/session", None, None, 15)
        return body if status == 200 and isinstance(body, dict) else {}

    def start(self) -> None:
        if not _localhost(self.api.base_url):
            raise AuthError(f"the owner's seeded credentials go to localhost only, not {self.api.base_url}")
        if self._restore():
            return
        self.cookies.clear()
        self.csrf = ""
        self.sign_in()

    def _restore(self) -> bool:
        try:
            saved = json.loads(self.state.read_text())
        except (OSError, ValueError):
            return False
        if not (isinstance(saved, dict) and saved.get("api") == self.api.base_url):
            return False
        self.cookies = dict(saved.get("cookies") or {})
        self.csrf = str(saved.get("csrf") or "")
        self._last_step = int(saved.get("last_step") or -1)
        s = self._session()
        if (s.get("principal") or {}).get("id"):
            self.csrf = str(s.get("csrf") or self.csrf)
            return True
        return False

    def _save(self) -> None:
        self.state.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp = self.state.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"api": self.api.base_url, "cookies": self.cookies, "csrf": self.csrf,
                       "last_step": self._last_step}, f)
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.state)

    def _code(self, secret: str) -> str:
        step = int(time.time() // 30)
        if step <= self._last_step:          # the API refuses a replayed step
            time.sleep(31 - time.time() % 30)
            step = int(time.time() // 30)
        self._last_step = step
        return totp(secret, step)

    def sign_in(self) -> None:
        if self.signed_in:
            raise AuthError("already signed in once in this process (MFA is rate-limited)")
        self.signed_in += 1
        who = self._owner()
        status, out = self.api._request("POST", "/v1/auth/login",
                                        {"email": who["email"], "password": who["password"]}, None, 60)
        if status != 200 or not isinstance(out, dict):
            raise AuthError(f"sign-in refused: {status}")
        if out.get("next") == "mfa":
            if not who.get("totp_secret"):
                raise AuthError("the owner was asked for a code and the seed file has no TOTP secret")
            status, out = self.api._request("POST", "/v1/auth/mfa/totp",
                                            {"code": self._code(who["totp_secret"])}, None, 60)
            if status != 200 or not isinstance(out, dict):
                raise AuthError(f"the authenticator code was refused: {status}")
        if out.get("next") not in (None, "done"):
            raise AuthError(f"sign-in stopped at {out.get('next')!r}")
        s = self._session()
        if not (s.get("principal") or {}).get("id"):
            raise AuthError("signed in, but /v1/auth/session names no principal")
        self.csrf = str(s.get("csrf") or "")
        self._save()

    def step_up(self) -> None:
        secret = self._owner().get("totp_secret")
        if not secret:
            return
        status, _ = self.api._request("POST", "/v1/auth/step-up",
                                      {"method": "totp", "code": self._code(secret)}, None, 60)
        if status == 200:
            s = self._session()
            self.csrf = str(s.get("csrf") or self.csrf)
            self._save()
