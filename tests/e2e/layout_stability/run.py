"""THE KEY PAGES HOLD STILL: a standalone walk that fails when a page's CLS is over budget.

    python3 tests/e2e/layout_stability/run.py --console http://localhost:3000
    python3 tests/e2e/layout_stability/run.py --console URL --session-file ~/.boss/soak/session.json
    python3 tests/e2e/layout_stability/run.py ... --budget 0.05 --only command_center,projects

Signs in through /login as the seeded Owner (tests/e2e/harness/identity.py, the 0600 accounts
file `seed-test-accounts` wrote), or reuses a saved owner session (`--session-file`, the soak
harness's: its cookies are loaded into the browser and never printed). Opens each key page in a
fresh context, waits for it to fill in (its area shown, the console's loading strip gone, no
skeleton or aria-busy left on screen) plus `--settle` seconds for a poll to land, and scores its
layout shift (cls.py). One line per page; exit 1 when any page is over `--budget` (default 0.1),
naming what moved most.

Read-only: it opens pages and presses nothing. The same check runs inside the core smoke's
console walk on every merge in the laptop's queue (tests/e2e/core/smoke.py).
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from e2e.layout_stability import cls  # noqa: E402

ORG = "org_boss"
PROJECT = "boss-dogfood"


@dataclass
class Page:
    name: str
    path: str        # {org} {project} {build} {decision}


def key_pages() -> list[Page]:
    p = "/?org={org}&area=project&project_id={project}"
    pages = [Page("command_center", "/?org={org}&area=overview"),
             Page("projects", "/?org={org}&area=projects"),
             Page("project", p)]
    pages += [Page(f"project_{t}", p + f"&tab={t}") for t in
              ("work", "runs", "repo", "findings", "roadmap", "knowledge", "deployments", "health", "settings")]
    pages += [Page("build", "/?org={org}&area=code_tasks&project_id={project}&build={build}"),
              Page("meetings", "/?org={org}&area=meetings&project_id={project}"),
              Page("decisions", "/?org={org}&area=decisions&project_id={project}"),
              Page("prd_review", "/?org={org}&area=decisions&project_id={project}&decision={decision}"),
              Page("setup", "/?org={org}&area=setup"),
              Page("workflows", "/?org={org}&area=delivery_workflows&project_id={project}")]
    return pages


FILLED_IN = """() => {
  const vis = (e) => !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length);
  if (!document.querySelector('main[data-active]')) return false;
  if (document.querySelector('[data-testid=console-loading], [data-testid=console-route-loading]')) return false;
  return !Array.from(document.querySelectorAll('[aria-busy=true], [data-loading=true], [data-skeleton]')).some(vis);
}"""


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--console", required=True, help="the console's origin, e.g. http://localhost:3000")
    ap.add_argument("--accounts", default=str(Path.home() / ".boss/e2e/seed-accounts.json"))
    ap.add_argument("--session-file", default="", help="reuse a saved owner session instead of signing in")
    ap.add_argument("--org", default=ORG)
    ap.add_argument("--project", default=PROJECT)
    ap.add_argument("--build", default="", help="a build (code task run) id for the build page")
    ap.add_argument("--decision", default="", help="a decision holding a PRD, for PRD review")
    ap.add_argument("--budget", type=float, default=cls.BUDGET)
    ap.add_argument("--settle", type=float, default=4.0, help="seconds watched after the page filled in")
    ap.add_argument("--max-wait", type=float, default=60.0, help="seconds a page may take to fill in")
    ap.add_argument("--width", type=int, default=1280)
    ap.add_argument("--only", default="")
    ap.add_argument("--json", default="", help="write every page's result here")
    a = ap.parse_args(argv)

    from playwright.sync_api import sync_playwright

    origin = a.console.rstrip("/")
    values = {"org": a.org, "project": a.project, "build": a.build, "decision": a.decision}
    pages = [p for p in key_pages() if not a.only or p.name in a.only.split(",")]
    results: dict[str, dict] = {}
    failures: list[str] = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        state = None
        host = origin.split("://", 1)[-1].split("/", 1)[0].split(":", 1)[0]
        if a.session_file:
            saved = json.loads(Path(a.session_file).expanduser().read_text())
            cookies = [{"name": k, "value": v, "domain": host, "path": "/", "secure": True,
                        "httpOnly": True, "sameSite": "Lax"} for k, v in (saved.get("cookies") or {}).items()]
        else:
            from e2e.harness.identity import load_accounts, sign_in

            ctx = browser.new_context()
            sign_in(ctx.new_page(), origin, load_accounts(Path(a.accounts))["owner"], next_path=f"/?org={a.org}")
            state = ctx.storage_state()
            ctx.close()
            cookies = None
        for page in pages:
            path = page.path
            for k, v in values.items():
                path = path.replace("{" + k + "}", v)
            if "{" in path or path.endswith("="):
                print(f"SKIP {page.name}: nothing to open (pass --build / --decision)", flush=True)
                continue
            ctx = browser.new_context(viewport={"width": a.width, "height": 800}, storage_state=state)
            if cookies:
                ctx.add_cookies(cookies)
            cls.install(ctx)
            tab = ctx.new_page()
            t0 = time.time()
            filled: Optional[float] = None
            try:
                tab.goto(origin + path, wait_until="commit", timeout=120_000)
                tab.wait_for_function(FILLED_IN, timeout=int(a.max_wait * 1000), polling=250)
                filled = time.time() - t0
            except Exception:  # noqa: BLE001 — a page still loading is scored as it stands
                pass
            tab.wait_for_timeout(int(a.settle * 1000))
            r = cls.read(tab)
            r["filled_s"] = round(filled, 1) if filled is not None else None
            ctx.close()
            results[page.name] = r
            bad = cls.verdict(page.name, r, a.budget)
            if bad:
                failures.append(bad)
            word = "FAIL" if bad else "PASS"
            moved = ", ".join(f"{w} {v:g}" for w, v in r["movers"])
            print(f"{word} {page.name:20} CLS {r['cls']}  filled in {r['filled_s']}s"
                  f"{'  moved: ' + moved if moved else ''}", flush=True)
        browser.close()
    if a.json:
        Path(a.json).write_text(json.dumps(results, indent=1))
    if failures:
        print("\n".join(["", f"{len(failures)} page(s) over the {a.budget:g} CLS budget:"] + failures))
        return 1
    print(f"\nevery key page within the {a.budget:g} CLS budget")
    return 0


if __name__ == "__main__":
    sys.exit(main())
