"""Shared helpers for the Vigil source tests: a recording fake for the HTTP wire."""
from __future__ import annotations

import json
import urllib.parse
from typing import Any, Callable


class FakeWire:
    """Stands in for vigil.sources.base.http_json: records calls, answers from a router."""

    def __init__(self, router: Callable[[str, str, Any], Any]):
        self.router = router
        self.calls: list[dict[str, Any]] = []

    def __call__(self, url, *, method="GET", body=None, headers=None, timeout_s=20.0, source=""):
        parts = urllib.parse.urlsplit(url)
        params = urllib.parse.parse_qs(parts.query)
        self.calls.append({"url": url, "path": parts.path, "params": params, "method": method,
                           "body": json.loads(json.dumps(body)) if body is not None else None,
                           "headers": dict(headers or {}), "timeout_s": timeout_s})
        return self.router(parts.path, method, {"params": params, "body": body})


def install(monkeypatch, router) -> FakeWire:
    from boss_engine.vigil.sources import base, grafana, prometheus

    wire = FakeWire(router)
    for mod in (base, prometheus, grafana):
        monkeypatch.setattr(mod, "http_json", wire)
    return wire
