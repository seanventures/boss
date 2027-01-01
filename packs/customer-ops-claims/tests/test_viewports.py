"""Every claims screen at phone (375 px) and tablet (768 px) widths, in a real browser: the page
body never scrolls sideways, every tap target is at least 44 px tall, and no text is smaller
than 12 px. Wide content (the queue table, code) must stack or scroll inside its own box.

Needs Chromium for Playwright. CI's packs job installs it and sets PACKS_REQUIRE_BROWSER=1, so
there a missing browser fails instead of skipping."""
from __future__ import annotations

import os
import socket
import threading
import time

import pytest
from conftest import fnol_payload, live_policy

WIDTHS = (375, 768)
SCREENS = ("queue", "fnol", "workspace", "approvals")

# What the page itself must satisfy, measured in the browser.
MEASURE = """() => {
  const doc = document.documentElement;
  const problems = [];
  if (doc.scrollWidth > window.innerWidth + 1)
    problems.push(`the page scrolls sideways: ${doc.scrollWidth}px wide in a ${window.innerWidth}px window`);
  const visible = (el) => {
    const r = el.getBoundingClientRect();
    const s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none';
  };
  const name = (el) => `${el.tagName.toLowerCase()}${el.name ? '[name=' + el.name + ']' : ''} "${(el.textContent || el.getAttribute('aria-label') || '').trim().slice(0, 40)}"`;
  for (const el of document.querySelectorAll('button, input, select, textarea, a, [role=tab]')) {
    if (!visible(el)) continue;
    let target = el;
    if (el.type === 'checkbox' || el.type === 'radio') target = el.closest('label') || el;
    const r = target.getBoundingClientRect();
    if (r.height < 44) problems.push(`tap target under 44px tall (${Math.round(r.height)}px): ${name(el)}`);
    if (r.right > window.innerWidth + 1 && !el.closest('.scroll-x'))
      problems.push(`off screen to the right: ${name(el)}`);
  }
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  while (walker.nextNode()) {
    const node = walker.currentNode;
    if (!node.textContent.trim() || !node.parentElement || !visible(node.parentElement)) continue;
    const size = parseFloat(getComputedStyle(node.parentElement).fontSize);
    if (size < 12) problems.push(`text under 12px (${size}px): "${node.textContent.trim().slice(0, 30)}"`);
  }
  return [...new Set(problems)];
}"""


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def browser():
    try:
        from playwright.sync_api import sync_playwright
        pw = sync_playwright().start()
        launched = pw.chromium.launch()
    except Exception as error:        # no browser on this machine
        if os.environ.get("PACKS_REQUIRE_BROWSER") == "1":
            raise
        pytest.skip(f"Chromium for Playwright is not available: {type(error).__name__}")
    yield launched
    launched.close()
    pw.stop()


@pytest.fixture
def desk(service, people, clock):
    """A live app on a loopback port with a claim in progress and a payout waiting."""
    import uvicorn
    from claims_app.api import create_app

    policy = live_policy(service, clock)
    claim = service.submit_fnol(people["intake"], fnol_payload(policy, clock, loss={
        "description": "A long synthetic description of the loss so the workspace wraps "
                       "its text across several lines on a narrow phone screen."}))
    service.assign(people["senior"], claim["id"], people["adjuster"]["id"])
    service.record_contact(people["adjuster"], claim["id"], "Called the policyholder.")
    service.set_reserve(people["adjuster"], claim["id"], 200_000, "Repair estimate.")
    service.request_payout(people["adjuster"], claim["id"], amount_minor=120_037,
                           payee_name=policy["holder_name"], payee_account="ZZ00EXAMPLE00001111",
                           final=True, reason="Repair invoice agreed.")
    service.submit_fnol(people["intake"], fnol_payload(policy, clock, loss={
        "injury": True, "amount_claimed_minor": 9_900_013}))
    app = create_app(service, session_secret="v" * 32, portal_token="p", demo_login=True)
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    yield {"base": f"http://127.0.0.1:{port}", "claim_id": claim["id"]}
    server.should_exit = True
    thread.join(timeout=5)


def _token(base: str) -> str:
    import httpx
    return httpx.post(f"{base}/api/session",
                      json={"staff_id": "stf_senior_adjuster_1"}).json()["token"]


@pytest.mark.parametrize("width", WIDTHS)
def test_every_screen_fits_a_phone_and_a_tablet(browser, desk, width):
    token = _token(desk["base"])
    context = browser.new_context(viewport={"width": width, "height": 900})
    context.add_init_script(f"sessionStorage.setItem('claims.session', {token!r})")
    page = context.new_page()
    hashes = {"queue": "#/queue", "fnol": "#/fnol", "approvals": "#/approvals",
              "workspace": f"#/claims/{desk['claim_id']}"}
    wait_for = {"queue": "table", "fnol": "form", "approvals": "[data-approval]",
                "workspace": ".ws-grid"}
    found = {}
    for screen in SCREENS:
        page.goto(f"{desk['base']}/{hashes[screen]}")
        page.wait_for_selector(wait_for[screen], timeout=10_000)
        problems = page.evaluate(MEASURE)
        if os.environ.get("CLAIMS_SHOTS"):          # for a reviewer's eyes, not the verdict
            os.makedirs(os.environ["CLAIMS_SHOTS"], exist_ok=True)
            page.screenshot(path=os.path.join(os.environ["CLAIMS_SHOTS"],
                                              f"{screen}-{width}.png"), full_page=True)
        if problems:
            found[screen] = problems
    context.close()
    assert not found, "\n".join(f"{width}px {s}: {p}" for s, ps in found.items() for p in ps)


def test_the_measure_catches_a_page_that_scrolls_sideways(browser):
    page = browser.new_page(viewport={"width": 375, "height": 600})
    page.set_content("<body style='margin:0'><div style='width:600px'>wide</div>"
                     "<button style='height:20px'>tiny</button></body>")
    problems = page.evaluate(MEASURE)
    page.close()
    assert any("scrolls sideways" in p for p in problems)
    assert any("under 44px" in p for p in problems)
