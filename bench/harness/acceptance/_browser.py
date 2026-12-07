"""Shared by the benchmark's held BROWSER acceptance tests (the UI tasks): the checkout's page,
served on an ephemeral loopback port, driven in headless Chromium through Playwright.

Held by the benchmark, never shown to the agent. Playwright is the BENCHMARK's tool, not the
app's dependency: the app stays dependency-free. Without Playwright and its Chromium these tests
ERROR (never skip), so a host that cannot run a browser can never pass a UI task; the runner
refuses such a run up front (scripts/harness_bench.py, `requires: [browser]`).
"""
from __future__ import annotations

import functools
import re
import threading
import unittest
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]     # bench_acceptance/.. is the checkout


class _Quiet(SimpleHTTPRequestHandler):
    extensions_map = {**SimpleHTTPRequestHandler.extensions_map, ".js": "text/javascript",
                      ".mjs": "text/javascript", ".css": "text/css", ".html": "text/html"}

    def log_message(self, *args):     # noqa: D401 - keep the test output readable
        pass


class BrowserCase(unittest.TestCase):
    """One server and one Chromium per test class, a fresh page (and storage) per test."""

    @classmethod
    def setUpClass(cls):
        import playwright
        from playwright.sync_api import sync_playwright   # an ImportError fails the task

        # The branch must not bring its own `playwright`: the browser is the benchmark's tool.
        planted = Path(playwright.__file__).resolve()
        assert ROOT not in planted.parents, f"the branch shadows playwright: {planted}"

        handler = functools.partial(_Quiet, directory=str(ROOT))
        cls._server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=cls._server.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls._server.server_address[1]}"
        cls._pw = sync_playwright().start()
        cls._browser = cls._pw.chromium.launch()

    @classmethod
    def tearDownClass(cls):
        cls._browser.close()
        cls._pw.stop()
        cls._server.shutdown()
        cls._server.server_close()

    def setUp(self):
        self.context = self._browser.new_context()
        self.page = self.context.new_page()
        self.page.set_default_timeout(5_000)   # a missing control fails fast, not in 30 s
        self.errors: list[str] = []
        self.page.on("pageerror", lambda exc: self.errors.append(str(exc)))
        self.page.goto(f"{self.base}/index.html")
        self.page.wait_for_function(
            "() => (document.querySelector('#remaining')?.textContent || '').length > 0",
            timeout=10_000)

    def tearDown(self):
        self.context.close()
        self.assertEqual(self.errors, [], "the page threw")

    # ── helpers ─────────────────────────────────────────────────────────────────────────────
    def add(self, name: str, qty: int = 1) -> None:
        self.page.fill("#name", name)
        self.page.fill("#qty", str(qty))
        self.page.click("#add button[type=submit]")

    def tick(self, name: str) -> None:
        self.page.get_by_role("checkbox", name=f"Bought {name}").click()

    def rows(self) -> list[tuple[str, int, bool]]:
        """(name, quantity, bought) for every item row on screen (a row has a checkbox)."""
        raw = self.page.eval_on_selector_all("#list li", """lis => lis
            .filter(li => li.querySelector('input[type=checkbox]'))
            .map(li => ({name: (li.querySelector('.name')?.textContent || '').trim(),
                         qty: (li.querySelector('.qty')?.textContent || li.textContent),
                         bought: li.querySelector('input[type=checkbox]').checked}))""")
        out = []
        for r in raw:
            m = re.search(r"(\d+)", r["qty"])
            out.append((r["name"], int(m.group(1)) if m else -1, bool(r["bought"])))
        return out

    def remaining(self) -> str:
        return self.page.inner_text("#remaining").strip()
