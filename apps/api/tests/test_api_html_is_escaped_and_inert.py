"""Security audit C-01: no HTML the API answers runs what a caller sent it.

The channel OAuth callback is public (a provider redirects the browser there) and printed its
`provider` path segment, its `error` query parameter, the exception text and the channel title
into HTML unescaped: a crafted link ran script on the API's origin — and through the console's
/v1 proxy, on the console's. The fix is a class, not the one page:

* every OAuth callback renders through ONE escaping renderer (html_pages.callback_page) and sends
  a no-script CSP;
* every other text/html answer that sets no policy of its own gets a default no-script CSP from
  HtmlCspMiddleware;
* the other HTML-from-strings sites (an alert email's ack page, the preview fallbacks) escape.
"""
from __future__ import annotations

import pathlib

import pytest
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, Response
from fastapi.testclient import TestClient

from apps.api.app.html_pages import (CALLBACK_CSP, DEFAULT_HTML_CSP, HtmlCspMiddleware,
                                     callback_page, text_page)

ROOT = pathlib.Path(__file__).resolve().parents[3]

#: Script, attribute-breaking and URL payloads.
PAYLOADS = [
    "<script>alert(1)</script>",
    "\"><img src=x onerror=alert(1)>",
    "'><svg/onload=alert(1)>",
    "javascript:alert(document.cookie)",
    "<a href=\"javascript:alert(1)\">x</a>",
    "</p></div><iframe src=//evil.example>",
]

#: Tags that must never reach the page as markup (escaped, "onerror=" is only text).
RAW_MARKERS = ("<script", "<img", "<svg", "<iframe", "<a ")


def _inert(response) -> None:
    body = response.text
    for marker in RAW_MARKERS:
        assert marker not in body.lower(), (marker, body)
    for payload in PAYLOADS:
        if "<" in payload or '"' in payload:
            assert payload not in body, (payload, body)
    assert response.headers.get("content-security-policy"), "an HTML answer without a CSP"
    assert "script-src" not in response.headers["content-security-policy"]
    assert "default-src 'none'" in response.headers["content-security-policy"]


# ── the renderer ──────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("payload", PAYLOADS)
def test_the_callback_renderer_escapes_every_argument(payload):
    page = callback_page(payload, payload, False, tab_title=payload, close_to=payload)
    body = page.body.decode()
    for marker in RAW_MARKERS:
        assert marker not in body.lower(), (marker, body)
    assert page.headers["content-security-policy"] == CALLBACK_CSP
    assert page.headers["x-content-type-options"] == "nosniff"
    assert page.headers["cache-control"] == "no-store"
    if "<" in payload or '"' in payload or "'" in payload:
        assert payload not in body
        assert "&lt;" in body or "&quot;" in body or "&#x27;" in body


def test_the_text_page_escapes_and_carries_a_policy():
    page = text_page("<script>x</script>", status_code=410)
    assert "<script>" not in page.body.decode()
    assert page.headers["content-security-policy"] == DEFAULT_HTML_CSP
    assert page.status_code == 410


# ── the routes ───────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("payload", PAYLOADS)
def test_the_channel_callback_escapes_the_provider_in_the_path(client, payload):
    from urllib.parse import quote

    r = client.get(f"/v1/channels/{quote(payload, safe='')}/callback")
    assert r.status_code in (400, 404), r.text
    if r.status_code == 400:
        _inert(r)


@pytest.mark.parametrize("payload", PAYLOADS)
def test_the_channel_callback_escapes_the_providers_error(client, payload):
    r = client.get("/v1/channels/youtube/callback", params={"error": payload})
    assert r.status_code == 400
    assert "Not connected" in r.text
    _inert(r)


@pytest.mark.parametrize("payload", PAYLOADS)
def test_the_channel_callback_escapes_the_exception_text(client, monkeypatch, payload):
    from boss_engine.services import channel_oauth

    def refuse(*_a, **_k):
        raise channel_oauth.ChannelOAuthError(payload)

    monkeypatch.setattr(channel_oauth, "complete", refuse)
    r = client.get("/v1/channels/youtube/callback", params={"code": "c", "state": "s"})
    assert r.status_code == 400
    _inert(r)


@pytest.mark.parametrize("payload", PAYLOADS)
def test_the_channel_callback_escapes_the_channel_title_and_reason(client, monkeypatch, payload):
    from boss_engine.services import channel_oauth

    monkeypatch.setattr(channel_oauth, "complete",
                        lambda *_a, **_k: {"channel": {"verified": True, "title": payload}})
    r = client.get("/v1/channels/youtube/callback", params={"code": "c", "state": "s"})
    assert r.status_code == 200
    assert "Channel connected" in r.text
    _inert(r)
    monkeypatch.setattr(channel_oauth, "complete",
                        lambda *_a, **_k: {"channel": {"verified": False, "reason": payload}})
    r = client.get("/v1/channels/youtube/callback", params={"code": "c", "state": "s"})
    assert r.status_code == 200
    _inert(r)


@pytest.mark.parametrize("payload", PAYLOADS)
def test_the_ticket_callback_escapes_the_providers_error(client, payload):
    r = client.get("/v1/ticket-systems/oauth/callback",
                   params={"error": "access_denied", "error_description": payload})
    assert r.status_code == 400
    _inert(r)


@pytest.mark.parametrize("payload", PAYLOADS)
def test_the_mcp_sign_in_callback_escapes_what_it_was_sent(client, payload):
    r = client.get("/v1/mcp/oauth/callback", params={"error": payload, "state": payload})
    assert r.status_code == 400
    _inert(r)


def test_an_alert_ack_link_page_carries_a_policy(client):
    r = client.get("/v1/alert-actions/not-a-token-boss-sent")
    assert r.status_code in (404, 410)
    _inert(r)


# ── the class: no other HTML, and the middleware's default ──────────────────────────────────


def test_every_oauth_callback_renders_through_the_one_renderer():
    """A callback page built by hand is how the unescaped one got in."""
    for rel in ("apps/api/app/main.py", "apps/api/app/routers/mcp_credentials.py",
                "apps/api/app/routers/ticket_sync.py"):
        source = (ROOT / rel).read_text()
        assert "callback_page(" in source, rel
        assert "<h1>{" not in source and "<p>{" not in source, rel


def test_no_api_module_interpolates_into_html_without_escaping():
    """Any f-string that opens a tag and interpolates in apps/api/app must escape (html.escape) or
    go through html_pages. A literal-only page is fine."""
    import re

    offenders = []
    for path in (ROOT / "apps/api/app").rglob("*.py"):
        if path.name == "html_pages.py":
            continue
        for n, line in enumerate(path.read_text().splitlines(), 1):
            if re.search(r"""f["'][^"']*<(p|h1|h2|div|b|li|code|span|title)>[^"']*\{""", line) and \
                    "escape(" not in line and "{colour}" not in line:
                offenders.append(f"{path.relative_to(ROOT)}:{n}: {line.strip()}")
    assert offenders == []


def _mini_app() -> FastAPI:
    app = FastAPI()

    @app.get("/bare")
    def bare():
        return HTMLResponse("<p>hi</p>")

    @app.get("/own")
    def own():
        return HTMLResponse("<p>hi</p>", headers={"Content-Security-Policy": "sandbox"})

    @app.get("/json")
    def as_json():
        return {"ok": True}

    @app.get("/docs-like")
    def plain():
        return Response("x", media_type="text/plain")

    app.add_middleware(HtmlCspMiddleware)
    return app


def test_the_middleware_gives_html_without_a_policy_the_default():
    c = TestClient(_mini_app())
    r = c.get("/bare")
    assert r.headers["content-security-policy"] == DEFAULT_HTML_CSP
    assert r.headers["x-content-type-options"] == "nosniff"
    assert c.get("/own").headers["content-security-policy"] == "sandbox"
    assert "content-security-policy" not in c.get("/json").headers
    assert "content-security-policy" not in c.get("/docs-like").headers


def test_the_api_app_runs_the_middleware():
    from apps.api.app import main

    assert any(m.cls is HtmlCspMiddleware for m in main.app.user_middleware)
