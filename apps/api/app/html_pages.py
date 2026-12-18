"""HTML the API answers itself: one safe renderer, and a CSP on every HTML answer.

The API is a JSON service, but a few routes answer a page because a PERSON is looking at the
tab: the OAuth callbacks (a provider redirects the browser back here) and an alert email's
acknowledge link. Those routes are public by necessity, and everything they print — a provider
name from the path, an ``error`` from the query, an exception message — is attacker-chosen. One
of them interpolated those values unescaped (security audit C-01: reflected XSS).

So the class of bug is closed in two places, not one:

1. :func:`callback_page` is the only way a callback builds its page. Every value is escaped,
   and the page carries :data:`CALLBACK_CSP`, which runs no script at all.
2. :class:`HtmlCspMiddleware` gives every ``text/html`` answer that did not choose its own
   policy :data:`DEFAULT_HTML_CSP`. A future route that forgets to escape still runs nothing.
   Routes with their own policy (the preview sandbox, the OIDC pages, extension frames, Vigil
   reports) keep theirs; the framework's /docs pages load their CDN script and are left alone.

The console's ``/v1`` proxy relays the API's CSP, and adds the same default when an HTML answer
arrives without one (apps/web/app/v1/[...path]/route.ts), so these pages are inert on the
console's origin too.
"""

from __future__ import annotations

import html
from typing import Any, Awaitable, Callable, MutableMapping

from fastapi.responses import Response

#: A callback page: inline style only; no script, no form, no frame, no base.
CALLBACK_CSP = ("default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; "
                "form-action 'none'; frame-ancestors 'none'")

#: Any other HTML the API answers without a policy of its own. A same-origin form may post (the
#: alert email's acknowledge button does); nothing may run.
DEFAULT_HTML_CSP = ("default-src 'none'; style-src 'unsafe-inline'; img-src data:; "
                    "base-uri 'none'; form-action 'self'; frame-ancestors 'none'")

#: Starlette's own pages, which load their script from a CDN; not BOSS's HTML.
_FRAMEWORK_PAGES = frozenset({"/docs", "/docs/oauth2-redirect", "/redoc"})

_OK, _FAILED = "#34d399", "#f2647a"


def callback_page(title: str, body: str, ok: bool, *, tab_title: str = "BOSS",
                  close_to: str = "BOSS") -> Response:
    """The page a browser lands on after an OAuth redirect. Every argument is escaped."""
    e = html.escape
    colour = _OK if ok else _FAILED
    content = (
        "<!doctype html><meta charset='utf-8'>"
        f"<title>BOSS — {e(tab_title)}</title>"
        "<style>body{background:#090d17;color:#e6edf3;font:16px/1.6 system-ui,sans-serif;"
        "display:grid;place-items:center;height:100vh;margin:0}"
        "div{max-width:32rem;padding:2rem}"
        f"h1{{color:{colour};font-size:1.25rem;margin:0 0 .75rem}}"
        "p{margin:.5rem 0;opacity:.85}</style>"
        f"<div><h1>{e(str(title))}</h1><p>{e(str(body))}</p>"
        f"<p>You can close this tab and return to {e(close_to)}.</p></div>"
    )
    return Response(content=content, media_type="text/html; charset=utf-8",
                    status_code=200 if ok else 400, headers=callback_headers())


def callback_headers() -> dict[str, str]:
    return {"Content-Security-Policy": CALLBACK_CSP, "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}


def text_page(message: str, *, status_code: int = 200) -> Response:
    """A one-line HTML answer (escaped), for routes a person opens from an email link."""
    return Response(content=f"<!doctype html><meta charset=utf-8><p>{html.escape(str(message))}</p>",
                    media_type="text/html; charset=utf-8", status_code=status_code,
                    headers={"Content-Security-Policy": DEFAULT_HTML_CSP,
                             "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"})


Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]


class HtmlCspMiddleware:
    """Pure ASGI: adds :data:`DEFAULT_HTML_CSP` (and ``nosniff``) to an HTML answer that set no
    Content-Security-Policy of its own. Streams untouched; only the start message is read."""

    def __init__(self, app: Callable[..., Awaitable[None]]) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Callable, send: Callable) -> None:
        if scope.get("type") != "http" or scope.get("path") in _FRAMEWORK_PAGES:
            await self.app(scope, receive, send)
            return

        async def guarded(message: Message) -> None:
            if message.get("type") == "http.response.start":
                headers = list(message.get("headers") or [])
                names = {bytes(k).lower() for k, _ in headers}
                ctype = b""
                for k, v in headers:
                    if bytes(k).lower() == b"content-type":
                        ctype = bytes(v).lower()
                if ctype.startswith(b"text/html") and b"content-security-policy" not in names:
                    headers.append((b"content-security-policy", DEFAULT_HTML_CSP.encode()))
                    if b"x-content-type-options" not in names:
                        headers.append((b"x-content-type-options", b"nosniff"))
                    message["headers"] = headers
            await send(message)

        await self.app(scope, receive, guarded)
