"""Single-operator host companion authorization; upstream sessions never leave the host."""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
import base64
import hashlib
import hmac
from html import escape
import json
import re
import secrets
import time
from urllib.parse import parse_qs, urlencode, urlsplit

from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from . import mcp_companion_ui as ui


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


class HostAuthorization:
    client_id = "boss-host-companion"
    scope = "tools:read"

    def __init__(self, issuer: str, browser_origin: str, redirect_uri: str,
                 approval_code: str, tools: list[str], ttl: float, renewal_hours: int = 8,
                 *, write_tools=(), pairing=None, connector="", provider_label="Your provider", provider_sign_in_url=None):
        for origin in (issuer, browser_origin):
            parsed = urlsplit(origin)
            if (parsed.scheme != "https" or not parsed.hostname or parsed.username
                    or parsed.password or parsed.path or parsed.query or parsed.fragment):
                raise ValueError("Companion origins must be exact HTTPS origins")
        browser = urlsplit(browser_origin)
        if browser.hostname not in {"localhost", "127.0.0.1"}:
            raise ValueError("Consent must open on laptop loopback")
        redirect = urlsplit(redirect_uri)
        if (not redirect.hostname or redirect.username or redirect.password
                or redirect.query or redirect.fragment
                or redirect.path != "/v1/mcp/oauth/callback"
                or not (redirect.scheme == "https" or (
                    redirect.scheme == "http" and redirect.hostname in {"localhost", "127.0.0.1"}))):
            raise ValueError("An exact BOSS callback URL is required")
        if len(approval_code) < 32 or not 0 < ttl <= 3600:
            raise ValueError("Invalid authorization bounds")
        if type(renewal_hours) is not int or not 0 <= renewal_hours <= 168:
            raise ValueError("renewal_hours must be between zero and 168")
        if provider_sign_in_url:
            login = urlsplit(provider_sign_in_url)
            if login.scheme != "https" or not login.hostname or login.username or login.password or login.fragment:
                raise ValueError("Configure a provider HTTPS sign-in URL")
        self.provider_sign_in_url = provider_sign_in_url
        self.provider_label = provider_label
        self.renewal_hours = renewal_hours
        self.refresh_digest = None
        self.spent = set()
        self.grant_until = 0
        self.issuer = issuer
        self.browser_origin = browser_origin
        self.redirect_uri = redirect_uri
        self.resource = issuer + "/mcp"
        self.approval_hash = digest(approval_code)
        self.pairing = pairing
        self.connector = connector
        self.browser_path = "/connect/" + connector if pairing else ""
        self.tools = tuple(tools)
        self.write_tools = tuple(write_tools)
        if self.write_tools:
            self.scope = "tools:read tools:write"
        self.token_ttl = min(ttl, 1800)
        self.pending = {}
        self.codes = {}
        self.tokens = {}
        self.failed_approvals = 0
        self.locked_until = 0
        self.generation = 0
        self.store = None

    def persist_in(self, path, profile):
        from .mcp_grant_store import GrantStore
        binding = [self.issuer, self.browser_origin, self.redirect_uri, self.connector,
                   self.client_id, self.renewal_hours, self.token_ttl, profile]
        if self.pairing is None:
            binding.append(self.approval_hash)
        self.store = GrantStore(path, digest(json.dumps(binding, sort_keys=True)))

    @contextmanager
    def session(self):
        with self.store.session() if self.store else nullcontext():
            if self.store:
                state = self.store.load()
                offset = time.monotonic() - time.time()
                self.tokens = {key: expires + offset for key, expires in state.get("tokens", {}).items()}
                self.grant_until = state.get("until", 0) + offset
                self.refresh_digest = state.get("refresh")
                self.spent = set(state.get("spent", []))
                self.prune()
            yield

    def save_grant(self):
        if self.store:
            offset = time.time() - time.monotonic()
            self.store.save({"until": self.grant_until + offset, "refresh": self.refresh_digest,
                             "spent": sorted(self.spent),
                             "tokens": {key: expires + offset for key, expires in self.tokens.items()}})


    def renewal_active(self):
        return self.refresh_digest is not None and time.monotonic() < self.grant_until

    def valid(self, token: str) -> bool:
        return time.monotonic() < self.tokens.get(digest(token), 0)

    def prune(self):
        now = time.monotonic()
        if self.refresh_digest and now >= self.grant_until:
            self.refresh_digest = None
            self.spent.clear()
        if self.locked_until and now >= self.locked_until:
            self.failed_approvals = 0
            self.locked_until = 0
        for records in (self.pending, self.codes):
            for key in list(records):
                if records[key]["expires"] <= now:
                    del records[key]
        for key in list(self.tokens):
            if self.tokens[key] <= now:
                del self.tokens[key]

    def attach(self, app):
        headers = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
                   "X-Frame-Options": "DENY", "X-Content-Type-Options": "nosniff",
                   "Content-Security-Policy": "default-src 'none'; style-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"}

        def failure(code="invalid_request", status=400, description=None):
            body = {"error": code}
            if description:
                body["error_description"] = description
            return JSONResponse(body, status_code=status, headers=headers)

        def consent_cookie(nonce):
            return "__Host-boss-companion-" + digest(self.resource + nonce)[:24]

        async def form(request):
            import asyncio

            if request.headers.get("content-type", "").split(";", 1)[0] != "application/x-www-form-urlencoded":
                raise ValueError
            raw = bytearray()
            async with asyncio.timeout(5):
                async for chunk in request.stream():
                    raw.extend(chunk)
                    if len(raw) > 8192:
                        raise ValueError
            values = parse_qs(raw.decode(), keep_blank_values=True, max_num_fields=16)
            if any(len(value) != 1 for value in values.values()):
                raise ValueError
            return {key: value[0] for key, value in values.items()}

        @app.middleware("http")
        async def guard(request: Request, call_next):
            expected = {urlsplit(self.issuer).netloc, urlsplit(self.browser_origin).netloc}
            if request.headers.get("host") not in expected:
                return failure("invalid_request", 403)
            self.prune()
            return await call_next(request)

        @app.get("/companion.css")
        def stylesheet():
            return Response(ui.CSS, media_type="text/css", headers=headers)

        @app.get("/.well-known/oauth-protected-resource")
        def resource_metadata():
            return JSONResponse({"resource": self.resource, "authorization_servers": [self.issuer],
                                 "scopes_supported": self.scope.split()}, headers=headers)

        @app.get("/.well-known/oauth-authorization-server")
        def authorization_metadata():
            return JSONResponse({"issuer": self.issuer,
                                 "authorization_endpoint": self.browser_origin + self.browser_path + "/authorize",
                                 "token_endpoint": self.issuer + "/token",
                                 "registration_endpoint": self.issuer + "/register",
                                 "revocation_endpoint": self.issuer + "/revoke",
                                 "response_types_supported": ["code"],
                                 "grant_types_supported": ["authorization_code"] + (["refresh_token"] if self.renewal_hours else []),
                                 "code_challenge_methods_supported": ["S256"],
                                 "token_endpoint_auth_methods_supported": ["none"],
                                 "scopes_supported": self.scope.split()}, headers=headers)

        @app.post("/register")
        async def register(request: Request):
            import asyncio

            if "origin" in request.headers:
                return failure("access_denied", 403)
            if request.headers.get("content-type", "").split(";", 1)[0] != "application/json":
                return failure()
            try:
                raw = bytearray()
                async with asyncio.timeout(5):
                    async for chunk in request.stream():
                        raw.extend(chunk)
                        if len(raw) > 8192:
                            raise ValueError
                values = json.loads(raw)
            except (ValueError, TimeoutError):
                return failure()
            if (not isinstance(values, dict) or values.get("redirect_uris") != [self.redirect_uri]
                    or values.get("token_endpoint_auth_method") != "none"
                    or values.get("response_types") != ["code"]
                    or values.get("scope", self.scope) != self.scope):
                return failure("invalid_client_metadata")
            return JSONResponse({"client_id": self.client_id, "redirect_uris": [self.redirect_uri],
                                 "token_endpoint_auth_method": "none", "response_types": ["code"],
                                 "grant_types": ["authorization_code"] + (["refresh_token"] if self.renewal_hours else []), "scope": self.scope},
                                status_code=201, headers=headers)

        @app.get("/authorize")
        def authorize(request: Request):
            if self.pairing and not request.scope.get("root_path"):
                return RedirectResponse(self.browser_origin + self.browser_path + "/authorize?" +
                                        urlencode(request.query_params.multi_items()), status_code=303, headers=headers)
            if request.headers.get("host") != urlsplit(self.browser_origin).netloc:
                return failure("invalid_request", 403)
            params = dict(request.query_params)
            if len(params) != len(request.query_params.multi_items()):
                return failure()
            if (params.get("client_id") != self.client_id
                    or params.get("redirect_uri") != self.redirect_uri
                    or params.get("resource") != self.resource
                    or params.get("response_type") != "code"
                    or params.get("code_challenge_method") != "S256"
                    or not re.fullmatch(r"[A-Za-z0-9_-]{43}", params.get("code_challenge", ""))
                    or params.get("scope", self.scope) != self.scope
                    or not 16 <= len(params.get("state", "")) <= 512):
                return failure()
            if len(self.pending) >= 16 or self.failed_approvals >= 5:
                return failure("temporarily_unavailable", 429)
            # WHO IS ASKING. BOSS names the person whose sign-in this is (login_hint); the page
            # shows it, and a paired workstation serves only the person it is bound to.
            asker = params.get("login_hint", "")
            if self.pairing is not None:
                try:
                    self.pairing.bind_check(asker)
                except ValueError as refused:
                    return failure("access_denied", 403, str(refused))
            nonce = secrets.token_urlsafe(32)
            browser_secret = secrets.token_urlsafe(32)
            self.pending[digest(nonce)] = {"params": params, "browser": digest(browser_secret),
                                           "expires": time.monotonic() + 300}
            tool_list = "".join(f"<li>{escape(tool)}</li>" for tool in self.tools)
            write_consent = ""
            if self.write_tools:
                write_list = "".join(f"<li>{escape(tool)}</li>" for tool in self.write_tools)
                write_consent = f'<p>Allow BOSS to request changes using your account.</p><ul class="tool-list">{write_list}</ul>'
            allow_label = "Allow listed tools" if self.write_tools else "Allow read tools"
            paired = self.pairing is not None
            title = "Connect " + self.connector if paired else "Connect your workstation"
            content = ui.pair_form(self.pairing.names) if paired else ""
            renewal = (f"BOSS renews this connection for up to {self.renewal_hours} hours after approval."
                       if self.renewal_hours else "This connection requires approval again when access expires.")
            content += (f'<p class="asker">Requested by BOSS user <strong>{escape(asker)}</strong></p>'
                        if asker else '<p class="asker">BOSS did not say which person is asking.</p>')
            content += (f'<form id="consent" method="post" action="{self.browser_path}/consent"'
                        + (' hidden' if paired else '') + '>'
                        f'<p>Allow BOSS to use these read tools.</p><ul class="tool-list">{tool_list}</ul>{write_consent}'
                        f'<p>Return to <code>{escape(self.redirect_uri)}</code>. Only approve a request '
                        'you started in your own BOSS account.</p>'
                        f'<small>{renewal} {escape(self.provider_label)} may ask you to sign in.</small>'
                        f'<input type="hidden" name="request" value="{nonce}">')
            if self.provider_sign_in_url:
                content += (f'<p><a class="provider-link" href="{escape(self.provider_sign_in_url)}" '
                            f'target="_blank" rel="noopener noreferrer">Open {escape(self.provider_label)} sign-in ↗</a></p>')
            content += ('<input type="hidden" name="paired_session">' if paired else
                        '<label>Local companion approval code<input type="password" name="approval_code" '
                        'autocomplete="off" required></label>')
            content += (f'<div class="actions"><button name="decision" value="allow">{allow_label}</button>'
                        '<button class="secondary" name="decision" value="deny" formnovalidate>Deny</button></div></form>')
            page = ui.page(title, content, self.connector, paired)
            consent_headers = {**headers, "Referrer-Policy": "same-origin",
                               "Content-Security-Policy": headers["Content-Security-Policy"].replace(
                                   "form-action 'self'", f"form-action 'self' {self.redirect_uri}")}
            if paired:
                consent_headers["Content-Security-Policy"] += "; script-src 'self'; connect-src 'self'"
            response = HTMLResponse(page, headers=consent_headers)
            response.set_cookie(consent_cookie(nonce), browser_secret, secure=True,
                                httponly=True, samesite="strict", max_age=300)
            return response

        @app.post("/consent")
        async def consent(request: Request):
            if (request.headers.get("origin") != self.browser_origin
                    or request.headers.get("host") != urlsplit(self.browser_origin).netloc):
                return failure("access_denied", 403,
                               "Browser origin verification failed. Close this page and reconnect from BOSS. Do not bypass certificate warnings.")
            try:
                values = await form(request)
            except (ValueError, TimeoutError):
                return failure()
            nonce = values.get("request", "")
            pending = self.pending.pop(digest(nonce), None)
            if not pending:
                return failure("access_denied", 403,
                               "This consent request expired or was already used. Close this page and reconnect from BOSS.")
            if not hmac.compare_digest(pending["browser"],
                                       digest(request.cookies.get(consent_cookie(nonce), ""))):
                return failure("access_denied", 403,
                               "The consent cookie is missing or does not match. Allow cookies for this trusted localhost companion, then reconnect from BOSS.")
            params = pending["params"]
            query = {"state": params["state"]}
            if values.get("decision") == "deny":
                query["error"] = "access_denied"
            elif (values.get("decision") == "allow" and self.failed_approvals < 5
                  and (self.pairing.allowed(values.get("paired_session", ""), self.connector) if self.pairing else
                       hmac.compare_digest(digest(values.get("approval_code", "")), self.approval_hash))):
                if self.pairing is not None:
                    try:
                        self.pairing.bind(params.get("login_hint", ""))
                    except ValueError as refused:
                        return failure("access_denied", 403, str(refused))
                code = secrets.token_urlsafe(32)
                self.codes.clear()
                self.codes[digest(code)] = {"params": params,
                                           "grant_until": time.monotonic() + self.renewal_hours * 3600,
                                           "expires": time.monotonic() + 60}
                query["code"] = code
            else:
                self.failed_approvals += 1
                if self.failed_approvals >= 5:
                    self.locked_until = time.monotonic() + 300
                return failure("access_denied", 403,
                               "The local approval code was rejected or approvals are locked. After five failures, wait five minutes and reconnect using the current companion's code.")
            response = RedirectResponse(self.redirect_uri + "?" + urlencode(query), status_code=303, headers=headers)
            response.delete_cookie(consent_cookie(nonce), secure=True, httponly=True, samesite="strict")
            return response

        @app.post("/token")
        async def token(request: Request):
            if "origin" in request.headers:
                return failure("access_denied", 403)
            try:
                values = await form(request)
            except (ValueError, TimeoutError):
                return failure()
            if values.get("grant_type") == "refresh_token" and self.renewal_hours:
                supplied = digest(values.get("refresh_token", ""))
                if (values.get("client_id") != self.client_id or values.get("resource") != self.resource
                        or values.get("scope", self.scope) != self.scope):
                    return failure("invalid_grant")
                if supplied in self.spent:
                    self.tokens.clear()
                    self.spent.clear()
                    self.refresh_digest = None
                    self.save_grant()
                    return failure("invalid_grant")
                if self.refresh_digest != supplied or time.monotonic() >= self.grant_until:
                    return failure("invalid_grant")
                self.spent.add(supplied)
                return issue_tokens()
            if values.get("grant_type") != "authorization_code":
                return failure("unsupported_grant_type")
            grant = self.codes.pop(digest(values.get("code", "")), None)
            verifier = values.get("code_verifier", "")
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
            if (not grant or values.get("client_id") != self.client_id
                    or values.get("redirect_uri") != self.redirect_uri
                    or values.get("resource") != self.resource
                    or not re.fullmatch(r"[A-Za-z0-9._~-]{43,128}", verifier)
                    or not hmac.compare_digest(challenge, grant["params"]["code_challenge"])):
                return failure("invalid_grant")
            # Replace the prior grant only after the BOSS callback redeems the new code.
            # A second tab or an abandoned callback must not disconnect the current run.
            self.tokens.clear()
            self.spent.clear()
            self.refresh_digest = None
            self.grant_until = grant["grant_until"]
            self.generation += 1
            return issue_tokens()

        def issue_tokens():
            access_token = secrets.token_urlsafe(32)
            expires = time.monotonic() + self.token_ttl
            renewal = {}
            if self.renewal_hours:
                expires = min(expires, self.grant_until)
                refresh = secrets.token_urlsafe(32)
                self.refresh_digest = digest(refresh)
                renewal["refresh_token"] = refresh
            self.tokens[digest(access_token)] = expires
            self.save_grant()
            return JSONResponse({"access_token": access_token, "token_type": "Bearer",
                                 "expires_in": max(1, int(expires - time.monotonic())),
                                 "scope": self.scope, **renewal}, headers=headers)

        @app.post("/revoke")
        async def revoke(request: Request):
            if "origin" in request.headers:
                return failure("access_denied", 403)
            try:
                values = await form(request)
            except (ValueError, TimeoutError):
                return failure()
            if values.get("client_id") != self.client_id:
                return failure("invalid_client")
            supplied = digest(values.get("token", ""))
            if supplied == self.refresh_digest or supplied in self.tokens or supplied in self.spent:
                self.tokens.clear()
                self.spent.clear()
                self.refresh_digest = None
                self.save_grant()
            return JSONResponse({}, headers=headers)
