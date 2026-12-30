"""The BOSS API as the soak's one caller, signed in ONCE per process.

Two ways in, chosen by the environment (never a credential on the command line or in a log):

  BOSS_SOAK_OWNER_CLIENT=<path to an owner-client module>
      A local-owner session client: a module with `load()` (reuse a saved session, else sign in
      once, MFA included) and `call(method, path, **requests_kwargs)` returning a requests
      Response. `load()` is called exactly once, here; the harness never signs in again (MFA is
      rate-limited). A session that stops answering is recorded as `auth_lost`, not retried.
  BOSS_SOAK_API_KEY
      A bearer key (a CI stack's owner key). Read from the environment only.

Nothing this module prints or records holds a header, a cookie or a key.
"""
from __future__ import annotations

import importlib.util
import json
import os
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
    def __init__(self, base_url: str, *, timeout: float = 30.0):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.auth_lost = False
        self._lock = threading.Lock()
        self._client = None
        self._key = os.environ.get("BOSS_SOAK_API_KEY") or None
        client_path = os.environ.get("BOSS_SOAK_OWNER_CLIENT") or ""
        if client_path and not self._key:
            self._client = _load_module(Path(client_path).expanduser())
            if hasattr(self._client, "API"):
                self._client.API = self.base_url
            self._client.load()          # THE one sign-in of this process
        self.principal = ""
        session = self.get("/v1/auth/session")[1] or {}
        self.principal = str(((session.get("principal") or {}).get("id")) or "") if isinstance(session, dict) else ""

    @property
    def mode(self) -> str:
        return "owner-session" if self._client else ("api-key" if self._key else "anonymous")

    # -- transport ------------------------------------------------------------------------------
    def request(self, method: str, path: str, body: Any = None,
                params: Optional[dict[str, Any]] = None,
                timeout: Optional[float] = None) -> tuple[int, Any]:
        """(status, json-or-text). Raises ApiDown when nothing answered."""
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
            req = urlrequest.Request(url, data=data, method=method, headers=headers)
            try:
                with urlrequest.urlopen(req, timeout=timeout) as resp:
                    status, text = resp.status, resp.read().decode(errors="replace")
            except urlerror.HTTPError as exc:
                status, text = exc.code, exc.read().decode(errors="replace")
            except (urlerror.URLError, ConnectionError, TimeoutError, OSError) as exc:
                raise ApiDown(f"{method} {path}: {type(exc).__name__}") from None
        if status == 401:
            self.auth_lost = True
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
