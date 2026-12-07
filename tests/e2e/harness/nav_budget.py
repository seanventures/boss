"""The console NAVIGATION budget: what a person waits for, in a real browser. Blocks a release.

    scripts/e2e.sh up                     # a stack
    scripts/e2e.sh budget --seed          # seed volume, then walk and check the budgets below
    scripts/e2e.sh all                    # runs this after the console walk; a breach fails it

Why a browser and not the render timings in perf.py: the operator's "Loading Factory…" for 20 s
(2026-10-10, reported ~10 times) was invisible to every server-side measure — the server answered
the area in under a second, and the browser never committed it (Next's router left the refresh
pending until the 20 s background poll). Only a click in a browser, timed until the area is on
screen, sees that. Measured before the fix on a seeded stack: first clicks on the Factory after a
load took 20.1-20.2 s in 4 of 6 tries.

What it checks, signed in as the Owner with a STALE second factor (older than the step-up window,
so any write a page sends by itself would be refused step_up_required — the state the operator was
in when "Confirm it's you" popped up on a plain refresh):

  * NAVIGATION: for each main area, a fresh browser loads the Command Center, waits as a person
    does (1-3 s — the window where the router hang lived), and clicks the area in the rail. The
    time until that area's content is on screen (its section shown, no "Loading …") is one
    sample. p95 over every sample of every area must be <= NAV_P95_MS.
  * CALLS PER PAGE LOAD: each area loaded cold (a document load of `?area=X`, then 2 s for the
    panels' first reads). API requests made for the signed-in person in that window, from the API's
    own request log (server render and browser together), must be <= CALLS_PER_LOAD.
  * NO POLLING STORM: every area opened once, then the Command Center left on screen for
    IDLE_SECONDS; browser requests in that time must be <= IDLE_REQUESTS (areas off screen poll
    nothing; app/area-frame.tsx).
  * NO STEP-UP ON VIEW: at no point in any of the above may the step-up sheet appear.
  * REPO CLICKS (BOSSAPP-1577, T14): on a project with a repository, files, a commit, blame for a
    file (the README's, and ANY file's: Go to file, type its name, Blame), and a diff between two
    refs are each <= REPO_CLICKS presses from the project page (the Repo tab is the first; typing
    is not a press), and the journey "review a change from the repo tab" (Repo › Compare ›
    Review PR, or Repo › Pull requests › Review) reaches the change page in <= REVIEW_CLICKS.
    `--project` names the project; without it the first project whose repository reads is used.
    A stack with no such project reports the journeys as skipped (named in the report).

  * PROJECT JOBS (BOSSAPP-1575, T10's journeys): from a project's page, Preview, the last good run,
    the run history, Change and Build each take <= PROJECT_CLICKS presses (`--project <id>`).
    Each journey starts on a freshly loaded project page and counts presses until the job's
    surface is on screen (the Your app card, the run view, the Runs list, the composer, the
    build cockpit drawer). Read only: it presses no Start, Open app, Approve or Merge.

The tab must be visible (a hidden automation tab never finishes streaming the console — a
harness artefact, not the product); the walk checks `document.visibilityState` and fails loudly
if it is not "visible".
"""
from __future__ import annotations

import json
import random
import statistics
import sys
import time
from pathlib import Path
from typing import Any, Optional

from . import REPO_ROOT
from .stack import StackState

ORG = "org_boss"

#: Budgets on the seeded local stack. Measured after the fix (2026-10-11, this laptop, headless
#: Chrome, 3 clicks per area): navigation p50 361 ms, p95 387 ms (before: first clicks 0.6-20.2 s,
#: most at 20.1 s); API calls per page load max 28 (Workflows; Command Center 19); idle 18 browser
#: requests in 30 s (before, every area mounted: 81). The headroom is for a slower machine, not
#: for a regression: a panel that starts polling from off screen, or a render that starts asking
#: for the same feed twice, fails here.
NAV_P95_MS = 1000.0
CALLS_PER_LOAD = 35
IDLE_SECONDS = 30
IDLE_REQUESTS = 25

#: The project page's repo jobs (T11 wireframes, T14 acceptance): each <= 2 presses from the
#: project page; reviewing a change from the Repo tab <= 3 (tab, Compare, Review PR).
REPO_CLICKS = 2
REVIEW_CLICKS = 3

#: Areas with a rail entry that render inside the console page (route areas such as Identity
#: open their own page and are measured by perf.py).
SKIP_AREAS = {"enterprise"}

STEP_UP = "[data-testid='step-up-sheet']"
LOADING = "[data-testid='area-loading']"


def _shown_js(area: str) -> str:
    return (
        "(() => { if (document.querySelector(\"" + LOADING.replace('"', '\\"') + "\")) return false;"
        f" const main = document.querySelector('main.bx-content');"
        f" if (!main || main.dataset.active !== '{area}') return false;"
        f" return [...main.querySelectorAll('section')].some(s => (s.dataset.area === '{area}'"
        f" || s.querySelector('[data-area=\"{area}\"]')) && s.getClientRects().length > 0); }})()"
    )


def _pct(values: list[float], p: float) -> float:
    ordered = sorted(values)
    if not ordered:
        return 0.0
    k = min(len(ordered) - 1, max(0, int(round(p / 100 * (len(ordered) - 1)))))
    return ordered[k]


def _log_size(log: Path) -> int:
    return log.stat().st_size if log.exists() else 0


def _log_since(log: Path, start: int) -> list[dict[str, Any]]:
    if not log.exists():
        return []
    with open(log, "rb") as fh:
        fh.seek(start)
        rows = []
        for line in fh.read().decode("utf-8", "replace").splitlines():
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
        return rows


def age_second_factor(state: StackState, page: Any, origin: str, minutes: int = 11) -> None:
    """Make this session's second factor older than the step-up window (10 min)."""
    import psycopg

    me = page.evaluate("async () => (await fetch('/v1/identity/me', {cache: 'no-store'})).json()")
    principal, session = me.get("principal_id"), me.get("session_id")
    if not principal or not session:
        raise RuntimeError(f"/v1/identity/me did not name the session: {sorted(me)}")
    url = state.database_url.replace("postgresql+psycopg", "postgresql")
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute("UPDATE identity_sessions SET mfa_at = now() - make_interval(mins => %s) "
                     "WHERE id = %s AND principal_id = %s", (minutes, session, principal))


class StepUpSeen(AssertionError):
    pass


def _no_step_up(page: Any, where: str) -> None:
    if page.locator(STEP_UP).count() or "Confirm it’s you" in (page.evaluate(
            "document.body ? document.body.innerText : ''") or "").replace("'", "’"):
        raise StepUpSeen(f"the step-up sheet opened with nobody pressing anything: {where}")


def _wait(page: Any, js: str, limit_s: float, where: str) -> Optional[float]:
    t0 = time.perf_counter()
    while time.perf_counter() - t0 < limit_s:
        if page.evaluate(js):
            return (time.perf_counter() - t0) * 1000
        _no_step_up(page, where)
        page.wait_for_timeout(25)
    return None


def _repo_tab_selector(pg: Any) -> str:
    """The Repo tab (T12), or until it exists the Repo & knowledge tab that holds the Repo view."""
    for testid in ("px-tab-repo", "px-tab-knowledge"):
        if pg.locator(f"[data-testid='{testid}']").count():
            return f"[data-testid='{testid}']"
    raise RuntimeError("the project page shows neither a Repo nor a Repo & knowledge tab")


def _repo_project(pg: Any, wanted: Optional[str]) -> Optional[str]:
    """The project to walk: `wanted`, or the first whose repository the Repo API can read."""
    if wanted:
        return wanted
    return pg.evaluate("""async () => {
      const r = await fetch('/v1/projects', {cache: 'no-store'}); if (!r.ok) return null;
      const body = await r.json(); const items = Array.isArray(body) ? body : (body.items || body.projects || []);
      for (const p of items) { const id = p.id || p.project_id; if (!id) continue;
        const refs = await fetch(`/v1/projects/${encodeURIComponent(id)}/repo/refs`, {cache: 'no-store'});
        if (refs.ok) { const b = await refs.json(); if ((b.branches || []).length > 1) return id; } }
      return null; }""")


#: (job, steps after opening the project page, what is on screen when it is done). A step is a
#: press (a selector) or typing ("@type:<selector>", which types the job's file name; not a press).
REPO_JOBS: list[tuple[str, list[str], str]] = [
    ("files", ["@tab"], "[data-testid='rp-tree-file']"),
    ("commit", ["@tab", "[data-testid='rp-latest-sha']"], "[data-testid='rp-compare'] [data-testid='change-set-diff']"),
    ("blame", ["@tab", "[data-testid='rp-mode-blame']"], "[data-testid='rp-blame-body']"),
    ("blame_any_file", ["@tab", "@type:[data-testid='rp-goto']", "[data-testid='rp-goto-blame']"], "[data-testid='rp-blame-body']"),
    ("diff", ["@tab", "[data-testid='rp-view-compare']"], "[data-testid='rp-compare'] [data-testid='change-set-diff']"),
]


def presses(steps: list[str]) -> int:
    """The clicks in a job's steps: typing is not one."""
    return sum(1 for s in steps if not s.startswith("@type:"))


def _deep_file(pg: Any, pid: str) -> Optional[str]:
    """A file inside a folder (one the tree does not show until opened), by name: the any-file job."""
    return pg.evaluate("""async (pid) => {
      const r = await fetch(`/v1/projects/${encodeURIComponent(pid)}/repo/tree?recursive=true`, {cache: 'no-store'});
      if (!r.ok) return null; const b = await r.json();
      const deep = (b.items || []).filter(i => i.type === 'blob' && i.path.includes('/'));
      return deep.length ? deep[deep.length - 1].path.split('/').pop() : null; }""", pid)


def repo_journeys(fresh: Any, project: Optional[str]) -> dict[str, Any]:
    """Count the presses for each repo job, and walk 'review a change from the repo tab'."""
    out: dict[str, Any] = {"project": None, "jobs": {}, "review": None}
    ctx, pg, _ = fresh(f"/?org={ORG}&area=overview")
    pid = _repo_project(pg, project)
    ctx.close()
    if not pid:
        out["skipped"] = "no project on this stack has a readable repository with two branches"
        return out
    out["project"] = pid
    home = f"/?org={ORG}&project_id={pid}&area=project"

    def press(pg: Any, sel: str) -> None:
        sel = _repo_tab_selector(pg) if sel == "@tab" else sel
        pg.wait_for_selector(sel, state="visible", timeout=30_000)
        pg.click(sel)

    for job, steps, done in REPO_JOBS:
        ctx, pg, _ = fresh(home)
        pg.wait_for_selector("[data-testid='px-tabs']", timeout=30_000)
        name = _deep_file(pg, pid) if any(s.startswith("@type:") for s in steps) else None
        if any(s.startswith("@type:") for s in steps) and not name:
            out["jobs"][job] = {"clicks": presses(steps), "skipped": "the repository has no file inside a folder"}
            ctx.close()
            continue
        t0 = time.perf_counter()
        for sel in steps:
            if sel.startswith("@type:"):
                target = sel[len("@type:"):]
                pg.wait_for_selector(target, state="visible", timeout=30_000)
                pg.fill(target, name or "")
                continue
            press(pg, sel)
        pg.wait_for_selector(done, state="visible", timeout=30_000)
        _no_step_up(pg, f"repo job {job}")
        out["jobs"][job] = {"clicks": presses(steps), "ms": round((time.perf_counter() - t0) * 1000, 1),
                            "url": pg.url.replace(pg.url.split("/?")[0], "")}
        ctx.close()

    # REVIEW A CHANGE FROM THE REPO TAB: Compare names the PR that covers it; otherwise the Pull
    # requests list does. Either way it ends on the existing change page (review is never rebuilt).
    ctx, pg, _ = fresh(home)
    pg.wait_for_selector("[data-testid='px-tabs']", timeout=30_000)
    t0 = time.perf_counter()
    route = ["@tab", "[data-testid='rp-view-compare']"]
    for sel in route:
        press(pg, sel)
    pg.wait_for_selector("[data-testid='rp-review-pr'], [data-testid='rp-no-pr']", timeout=30_000)
    if pg.locator("[data-testid='rp-review-pr']").count():
        route.append("[data-testid='rp-review-pr']")
    else:
        route = ["@tab", "[data-testid='rp-view-pulls']", "[data-testid='rp-pr-review']"]
        press(pg, route[1])
    press(pg, route[-1])
    pg.wait_for_selector("[data-testid='change-set']", timeout=30_000)
    _no_step_up(pg, "review a change from the repo tab")
    out["review"] = {"clicks": len(route), "route": route, "ms": round((time.perf_counter() - t0) * 1000, 1)}
    ctx.close()
    return out


def walk(state: StackState, *, rounds: int = 3, headed: bool = False, seed: int = 7,
         areas: Optional[list[str]] = None, repo_project: Optional[str] = None) -> dict[str, Any]:
    from playwright.sync_api import sync_playwright

    from .identity import load_accounts, sign_in

    rng = random.Random(seed)
    origin = f"http://127.0.0.1:{state.web_port}"
    log = Path(state.run_dir) / "api-requests.jsonl"
    owner = load_accounts(Path(state.accounts_file))["owner"]
    report: dict[str, Any] = {"nav": {}, "calls": {}, "idle": {}, "step_up": None}
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=not headed)
        signer = browser.new_context(viewport={"width": 1600, "height": 1000})
        page = signer.new_page()
        sign_in(page, origin, owner, next_path=f"/?org={ORG}")
        age_second_factor(state, page, origin)
        storage = signer.storage_state()
        signer.close()

        def fresh(path: str) -> tuple[Any, Any, list[Any]]:
            ctx = browser.new_context(storage_state=storage, viewport={"width": 1600, "height": 1000})
            pg = ctx.new_page()
            seen: list[Any] = []
            pg.on("request", lambda r: seen.append(r))
            pg.goto(origin + path, wait_until="domcontentloaded")
            vis = pg.evaluate("document.visibilityState")
            if vis != "visible":
                raise RuntimeError(f"the automation tab is {vis!r}: a hidden tab never finishes "
                                   "streaming the console, so nothing it measures is real")
            return ctx, pg, seen

        try:
            ctx, pg, _ = fresh(f"/?org={ORG}&area=overview")
            if _wait(pg, _shown_js("overview"), 30, "Command Center, first load") is None:
                raise RuntimeError("the Command Center never showed")
            rail = [a for a in pg.evaluate(
                "[...document.querySelectorAll('[data-area-nav]')].map(e => e.dataset.areaNav)")
                if a not in SKIP_AREAS and a != "overview"]
            ctx.close()
            if areas:
                rail = [a for a in rail if a in areas]
            report["areas"] = rail

            # 1. NAVIGATION: a rail click, timed until the area is on screen.
            samples: list[float] = []
            for area in rail:
                got = []
                for _ in range(rounds):
                    ctx, pg, _ = fresh(f"/?org={ORG}&area=overview")
                    _wait(pg, _shown_js("overview"), 30, "Command Center")
                    pg.wait_for_timeout(rng.randint(1000, 3000))
                    pg.click(f"[data-area-nav='{area}']")
                    ms = _wait(pg, _shown_js(area), 30, f"rail click on {area}")
                    got.append(round(ms if ms is not None else 30_000.0, 1))
                    pg.wait_for_timeout(500)
                    _no_step_up(pg, f"after opening {area}")
                    ctx.close()
                report["nav"][area] = got
                samples.extend(got)
            report["nav_p50_ms"] = round(statistics.median(samples), 1) if samples else 0
            report["nav_p95_ms"] = round(_pct(samples, 95), 1)
            report["nav_max_ms"] = round(max(samples), 1) if samples else 0

            # 2. CALLS PER PAGE LOAD: the area loaded cold, then 2 s for its panels' first reads.
            for area in ["overview", *rail]:
                start = _log_size(log)
                ctx, pg, seen = fresh(f"/?org={ORG}&area={area}")
                _wait(pg, _shown_js(area), 30, f"cold load of {area}")
                pg.wait_for_timeout(2000)
                _no_step_up(pg, f"cold load of {area}")
                rows = [r for r in _log_since(log, start) if r.get("cred") == "session"]
                # Reported, not failed: a page may re-check stale rows by itself (Setup),
                # and must then never ask for a second factor — the step-up check above is the
                # gate. A server action's read is a POST to …/load and changes nothing.
                writes = [f"{r['method']} {r['path']}" for r in rows
                          if r.get("method") != "GET" and not str(r.get("path", "")).endswith("/load")]
                browser_v1 = [r.url for r in seen if "/v1/" in r.url or "/api/" in r.url]
                report["calls"][area] = {"api": len(rows), "browser": len(browser_v1),
                                         "writes": writes}
                ctx.close()
            report["calls_max"] = max((v["api"] for v in report["calls"].values()), default=0)

            # 3. NO POLLING STORM: every area opened once, then the Command Center on screen.
            ctx, pg, seen = fresh(f"/?org={ORG}&area=overview")
            _wait(pg, _shown_js("overview"), 30, "Command Center")
            for area in rail:
                pg.click(f"[data-area-nav='{area}']")
                _wait(pg, _shown_js(area), 30, f"opening {area}")
                pg.wait_for_timeout(300)
            pg.click("[data-area-nav='overview']")
            _wait(pg, _shown_js("overview"), 30, "back to the Command Center")
            pg.wait_for_timeout(3000)
            n0 = len(seen)
            deadline = time.time() + IDLE_SECONDS
            while time.time() < deadline:
                _no_step_up(pg, "idle on the Command Center")
                pg.wait_for_timeout(1000)
            idle = [r for r in seen[n0:] if r.resource_type in ("fetch", "xhr")]
            by: dict[str, int] = {}
            for r in idle:
                key = r.url.split("?", 1)[0].replace(origin, "")
                by[key] = by.get(key, 0) + 1
            report["idle"] = {"seconds": IDLE_SECONDS, "requests": len(idle),
                              "by_path": dict(sorted(by.items(), key=lambda kv: -kv[1]))}
            ctx.close()

            # 4. REPO CLICKS (T14): each repo job from the project page, and reviewing a change.
            report["repo"] = repo_journeys(fresh, repo_project)
        except StepUpSeen as seen_it:
            report["step_up"] = str(seen_it)
        finally:
            browser.close()
    return report


#: T10's nav budget after T12 (CLICK_AUDIT.md): each job one press from the project page.
PROJECT_CLICKS = 1

#: (job, presses in order, what is on screen when the job's surface is reached). A press is a CSS
#: selector; the Build chip opens the cockpit drawer, or the composer when nothing is built yet.
PROJECT_JOURNEYS: list[tuple[str, list[str], str]] = [
    # The preview hero's Open (the new page), the old Your app card's, or no app yet.
    ("preview", [], "[data-testid='px-hero-open'], [data-testid='px-ov-app-open'], [data-testid='px-ov-app-none']"),
    ("last_good_run", ["[data-testid='px-ov-lastgood-open'], [data-testid='px-ov-lastgood-open-latest']"],
     "[data-testid='px-run-view']"),
    ("run_history", ["[data-testid='px-tab-runs']"], "[data-testid='px-runs'], [data-testid='px-runs-list']"),
    ("change", ["[data-testid='px-head-new-work']"], "[data-testid='px-composer']"),
    ("build", ["[data-testid='px-head-build']"], "[data-testid='px-drawer-cockpit'], [data-testid='px-composer']"),
]


def project_walk(state: StackState, project_id: str, *, headed: bool = False) -> dict[str, Any]:
    """Presses and time for each project job, from a loaded project page (read only)."""
    from playwright.sync_api import sync_playwright

    from .identity import load_accounts, sign_in

    origin = f"http://127.0.0.1:{state.web_port}"
    owner = load_accounts(Path(state.accounts_file))["owner"]
    page_path = f"/?org={ORG}&project_id={project_id}&area=project"
    out: dict[str, Any] = {}
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=not headed)
        try:
            ctx = browser.new_context(viewport={"width": 1600, "height": 1000})
            page = ctx.new_page()
            sign_in(page, origin, owner, next_path=page_path)
            for job, steps, target in PROJECT_JOURNEYS:
                page.goto(origin + page_path, wait_until="domcontentloaded")
                page.wait_for_selector("[data-testid='px-overview']", timeout=30_000)
                t0 = time.perf_counter()
                clicks = 0
                for sel in steps:
                    page.wait_for_selector(sel, timeout=15_000)
                    page.locator(sel).first.click()
                    clicks += 1
                try:
                    page.wait_for_selector(target, timeout=15_000)
                    reached = True
                except Exception:  # noqa: BLE001 — reported as not reached, never a crash
                    reached = False
                out[job] = {"clicks": clicks, "reached": reached,
                            "ms": round((time.perf_counter() - t0) * 1000, 1)}
            ctx.close()
        finally:
            browser.close()
    return out


def check_project(jobs: dict[str, Any]) -> list[str]:
    failures = []
    for job, got in jobs.items():
        if not got.get("reached"):
            failures.append(f"project job {job}: never reached its surface")
        elif got.get("clicks", 0) > PROJECT_CLICKS:
            failures.append(f"project job {job}: {got['clicks']} presses > {PROJECT_CLICKS}")
    return failures


def check(report: dict[str, Any]) -> list[str]:
    failures = []
    if report.get("step_up"):
        failures.append(str(report["step_up"]))
        return failures
    if report.get("nav_p95_ms", 0) > NAV_P95_MS:
        slow = {a: v for a, v in report["nav"].items() if max(v) > NAV_P95_MS}
        failures.append(f"navigation p95 {report['nav_p95_ms']} ms > {NAV_P95_MS} ms (slow: {slow})")
    failures.extend(check_project(report.get("project", {})))
    for area, got in report.get("calls", {}).items():
        if got["api"] > CALLS_PER_LOAD:
            failures.append(f"{area}: {got['api']} API calls for one page load > {CALLS_PER_LOAD}")
    failures.extend(repo_failures(report.get("repo")))
    idle = report.get("idle", {})
    if idle.get("requests", 0) > IDLE_REQUESTS:
        failures.append(f"idle: {idle['requests']} requests in {idle['seconds']} s > {IDLE_REQUESTS} "
                        f"({list(idle.get('by_path', {}).items())[:6]})")
    return failures


def repo_failures(repo: Optional[dict[str, Any]]) -> list[str]:
    """The repo jobs over their click budget, and a review journey that took too many presses."""
    if not repo or repo.get("skipped"):
        return []
    out = [f"repo {job}: {got['clicks']} clicks from the project > {REPO_CLICKS}"
           for job, got in repo.get("jobs", {}).items() if got["clicks"] > REPO_CLICKS]
    missing = {j for j, _, _ in REPO_JOBS} - set(repo.get("jobs", {}))
    if missing:
        out.append(f"repo jobs not measured: {sorted(missing)}")
    review = repo.get("review")
    if not review:
        out.append("review a change from the repo tab: not walked")
    elif review["clicks"] > REVIEW_CLICKS:
        out.append(f"review a change from the repo tab: {review['clicks']} clicks > {REVIEW_CLICKS}")
    return out


def main(argv: list[str]) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="budget", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--seed", action="store_true", help="write perf_seed.py's volume first")
    parser.add_argument("--rounds", type=int, default=3, help="rail clicks per area")
    parser.add_argument("--headed", action="store_true")
    parser.add_argument("--only", action="append", default=[], help="limit to these areas")
    parser.add_argument("--out", default="")
    parser.add_argument("--no-budget", action="store_true", help="report only")
    parser.add_argument("--project", default=None,
                        help="the project for the repo journeys and the project jobs (BOSSAPP-1575)")
    parser.add_argument("--project-only", action="store_true", help="walk only the project's jobs")
    args = parser.parse_args(argv)
    state = StackState.load()
    if args.seed:
        from .perf_seed import seed

        print(json.dumps({"seeded": seed(state.database_url)}))
    log = Path(state.run_dir) / "api-requests.jsonl"
    if not log.exists():
        # The API's per-request log is what counts calls per load (perf.restart_api sets it).
        from .perf import restart_api

        restart_api(state, root=REPO_ROOT, log=log)
    report = ({} if args.project_only else
              walk(state, rounds=args.rounds, headed=args.headed, areas=args.only or None,
                   repo_project=args.project))
    if args.project:
        report["project"] = project_walk(state, args.project, headed=args.headed)
    text = json.dumps(report, indent=2)
    print(text)
    if args.out:
        Path(args.out).write_text(text)
    if args.no_budget:
        return 0
    failures = check(report)
    for f in failures:
        print(f"BUDGET: {f}", file=sys.stderr)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
