"""THE PERFORMANCE BUDGET TIER: is the console still fast, on a realistic install, idle and busy?

    scripts/e2e-gate.sh perf_budget                  boot a disposable stack from this checkout
    scripts/e2e-gate.sh perf_budget --boss-root DIR  the BOSS under test from another checkout
    scripts/perf-budget.sh --stack latest            against the stack `scripts/e2e.sh up` left

Born 2027-01-01. Every merge gate (cloud_gate.sh, the laptop gate, CI's e2e jobs) checked that
features WORK; nothing checked that they are FAST. A change that made a console page take 60 s
passed every one of them, in front of the operator. This tier fails that change.

What it does, on the e2e harness's disposable stack (real API, worker and console from
`next build`, the scripted engine and model stub: no spend, no outside network):

  setup    the core smoke's own setup (tests/e2e/core/smoke.py): the Owner signs in through
           /login, takes the approval seats, connects the GitHub fake's repository, and one
           forked fast_fix runs its build to a PR on the scripted engine (the build page's build)
  seed     a realistic dataset straight into the stack's database (seed.py): ~30 projects, a
           few thousand jobs, panels, and a ~1M-edge knowledge graph on the project the pages
           open, plus the harness's perf volume (tasks, decisions, builds, workflow runs, events)
  idle     every key page (PAGES) loaded LOADS times in headless Chromium, timed to interactive
           (its area on screen, no "Loading…", skeleton or aria-busy); every read API call the
           browser made while loading them is timed, and each is replayed REPLAYS more times
  load     the same, WHILE a knowledge.repository.index job (forced, re-requested when it ends)
           and two scripted builds (restarted as they finish) run in the background; each page
           sample records what was running at that moment
  verdict  each page's median and each read route's p95 against tests/e2e/perf_budget/
           budgets.yaml (2.5 s a page, 400 ms a route, per-item overrides with a reason); a table
           of the slowest items; the database's slowest statements (GET /v1/system/queries,
           pg_stat_statements) so a failure names its query

Exit 1 when any item is over budget (unless budgets.yaml lists it as KNOWN, printed KNOWN-OVER),
when a page never loads, when a setup step fails, or when the load pass ran with nothing running.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import secrets
import sys
import threading
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from e2e.core import smoke as core  # noqa: E402
from e2e.perf_budget import budget as bud  # noqa: E402

PROJECT = core.PROJECT
ORG = core.ORG
LOADS = int(os.environ.get("BOSS_PERF_LOADS", "3"))
REPLAYS = int(os.environ.get("BOSS_PERF_REPLAYS", "8"))
#: A page that is not interactive within this is recorded as never loaded (NaN: it fails).
PAGE_TIMEOUT_MS = 60_000
#: At most this many distinct read URLs are replayed per pass (the slowest-looking first).
MAX_REPLAY_URLS = 80
#: Load builds at once, and at most this many in all.
LOAD_BUILDS, MAX_LOAD_BUILDS = 2, 6
BUILD_TERMINAL = ("succeeded", "failed", "cancelled", "blocked", "done", "completed")


@dataclass
class Page:
    name: str
    path: str                     # {org} {build} placeholders
    area: str                     # main[data-active=<area>] marks the console area as shown
    also: Optional[str] = None    # and this is on screen too


PAGES = [
    Page("home", "/?org={org}&area=overview", "overview"),
    Page("projects", "/?org={org}&area=projects", "projects"),
    Page("project", f"/?org={{org}}&area=project&project_id={PROJECT}", "project"),
    Page("build", "/?org={org}&area=code_tasks&build={build}", "code_tasks"),
    Page("setup", "/?org={org}&area=setup", "setup"),
    Page("meetings", "/?org={org}&area=meetings", "meetings"),
    Page("decisions", "/?org={org}&area=decisions", "decisions"),
    # The code browser: the project's Repo tab on Code (apps/web/app/projects/repo/repo-tab.tsx).
    Page("code_browser", f"/?org={{org}}&area=project&project_id={PROJECT}&tab=repo&rv=code",
         "project", '[data-testid="rp"], [data-testid="rp-refused"]'),
]


# ---- measuring ----------------------------------------------------------------------------------

@dataclass
class PassResult:
    name: str
    loads: dict[str, list[float]] = field(default_factory=dict)       # page -> ms (NaN: never)
    notes: dict[str, list[str]] = field(default_factory=dict)         # page -> what happened
    calls: dict[str, list[float]] = field(default_factory=dict)       # route -> ms
    statuses: dict[str, set[int]] = field(default_factory=dict)       # route -> HTTP statuses
    urls: dict[str, str] = field(default_factory=dict)                # url -> route
    load_seen: list[str] = field(default_factory=list)                # per page sample


class Meter:
    """Times pages and read calls in the core smoke's signed-in browser (core.Browser)."""

    def __init__(self, browser: "core.Browser", known_ids: list[str]):
        self.b = browser
        self.origin = browser.origin
        self.known_ids = known_ids
        self._seen: list[tuple[str, float]] = []
        browser.page.on("requestfinished", self._finished)

    def _finished(self, request) -> None:
        try:
            if request.method != "GET" or request.resource_type not in ("fetch", "xhr"):
                return
            if "text/event-stream" in (request.headers.get("accept") or ""):
                return
            if not bud.is_read_api(request.url, self.origin):
                return
            # responseEnd: ms from the request's start to its last byte, as the browser saw it
            end = float((request.timing or {}).get("responseEnd", -1))
            if end >= 0:
                self._seen.append((request.url, end))
        except Exception:  # noqa: BLE001 — a request the browser could not describe is not timed
            pass

    def _interactive(self, page: Page, timeout_ms: int) -> None:
        p = self.b.page
        deadline = time.time() + timeout_ms / 1000
        p.wait_for_selector(f'main[data-active="{page.area}"]', timeout=timeout_ms)
        left = lambda: max(100, int((deadline - time.time()) * 1000))  # noqa: E731
        p.wait_for_selector('[data-testid="console-loading"]', state="detached", timeout=left())
        if page.also:
            p.wait_for_selector(page.also, timeout=left())
        p.wait_for_function("""() => {
            const vis = (e) => !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length);
            return !Array.from(document.querySelectorAll('[aria-busy=true], [data-loading=true]')).some(vis);
        }""", timeout=left())

    def load(self, page: Page, values: dict[str, str]) -> tuple[float, str]:
        path = page.path
        for k, v in values.items():
            path = path.replace("{" + k + "}", v)
        if "{" in path:
            return math.nan, f"nothing to open for {path}"
        p = self.b.page
        p.goto("about:blank")
        self._seen = []
        t0 = time.perf_counter()
        p.goto(self.origin + path, wait_until="commit", timeout=PAGE_TIMEOUT_MS)
        try:
            self._interactive(page, PAGE_TIMEOUT_MS)
            ms = (time.perf_counter() - t0) * 1000
            note = ""
        except Exception as exc:  # noqa: BLE001
            ms, note = math.nan, f"never interactive in {PAGE_TIMEOUT_MS // 1000}s: {str(exc).splitlines()[0][:160]}"
        try:
            p.wait_for_load_state("networkidle", timeout=3_000)
        except Exception:  # noqa: BLE001 — live panels poll; what loaded is what counts
            pass
        return ms, note

    def take_calls(self) -> list[tuple[str, float]]:
        seen, self._seen = self._seen, []
        return seen

    #: A replay is the page's own fetch (same cookies, Origin, Sec-Fetch headers and CSRF the
    #: console sends), timed in the page: Playwright's context.request is answered 401 by the
    #: session guard (CI run 2, 2027-01-02: every replay was a 401, so the p95s timed refusals).
    _REPLAY_JS = """async ([url, times]) => {
        const out = [];
        for (let i = 0; i < times; i++) {
            const ctl = new AbortController();
            const timer = setTimeout(() => ctl.abort(), 30000);
            const t0 = performance.now();
            let status = 0, stream = false;
            try {
                const r = await fetch(url, {credentials: "same-origin", cache: "no-store", signal: ctl.signal,
                                            headers: {Accept: "application/json"}});
                status = r.status;
                stream = (r.headers.get("content-type") || "").includes("text/event-stream");
                if (stream) { ctl.abort(); } else { await r.arrayBuffer(); }
            } catch (e) { status = status || 0; }
            clearTimeout(timer);
            out.push([performance.now() - t0, status, stream]);
            if (stream) break;
        }
        return out;
    }"""

    def replay(self, url: str, times: int) -> tuple[list[float], set[int]]:
        try:
            got = self.b.page.evaluate(self._REPLAY_JS, [url, times])
        except Exception:  # noqa: BLE001 — the page navigated away, or the evaluation itself failed
            return [], {0}
        if any(stream for _, _, stream in got):
            return [], set()
        return [float(ms) for ms, _, _ in got], {int(st) for _, st, _ in got}


def run_pass(name: str, meter: Meter, values: dict[str, str],
             snapshot: Optional[Callable[[], str]] = None) -> PassResult:
    res = PassResult(name)
    for page in PAGES:
        for i in range(LOADS):
            ms, note = meter.load(page, values)
            res.loads.setdefault(page.name, []).append(ms)
            if note:
                res.notes.setdefault(page.name, []).append(note)
            if snapshot is not None:
                res.load_seen.append(snapshot())
            for url, call_ms in meter.take_calls():
                route = bud.route_of(url, meter.known_ids)
                res.urls.setdefault(url, route)
                res.calls.setdefault(route, []).append(call_ms)
        shown = ", ".join("—" if math.isnan(x) else f"{x:.0f}" for x in res.loads[page.name])
        print(f"  {name:<5} page {page.name:<13} {shown} ms"
              + (f"  ({res.notes[page.name][-1]})" if page.name in res.notes else ""), flush=True)
    # One URL per route is enough to replay (the slowest observed route first).
    by_route: dict[str, str] = {}
    for url, route in res.urls.items():
        by_route.setdefault(route, url)
    ranked = sorted(by_route.items(), key=lambda kv: -max(res.calls.get(kv[0], [0])))
    # Replays are fetched from a loaded console page (same origin as the console's own calls).
    meter.load(PAGES[0], values)
    meter.take_calls()
    for route, url in ranked[:MAX_REPLAY_URLS]:
        samples, statuses = meter.replay(url, REPLAYS)
        res.calls.setdefault(route, []).extend(samples)
        res.statuses.setdefault(route, set()).update(statuses)
    print(f"  {name:<5} {len(by_route)} read routes timed ({sum(len(v) for v in res.calls.values())} samples)",
          flush=True)
    return res


# ---- the background load ------------------------------------------------------------------------

class Load(threading.Thread):
    """A repository index and two scripted builds, kept going while the load pass measures.

    The index is asked for as the console's "Index now" asks (POST /v1/knowledge/repositories/
    index, force) and asked again when it ends; the builds are forks of fast_fix started through
    Start, their plan approvals and grants answered by the core smoke's BuildCards (as people do,
    in Approvals), and a new one is started when one finishes, up to MAX_LOAD_BUILDS."""

    def __init__(self, u: "core.Under", api: Any, login: Callable[[str], str], owner_principal: str):
        super().__init__(daemon=True, name="perf-load")
        self.u, self.login, self.owner = u, login, owner_principal
        self.f = core.Flow(u, api)
        self.f.notes["login"] = login
        self.stop = threading.Event()
        self.runs: list[str] = []
        self.cards: list[Any] = []
        self.errors: list[str] = []
        self.index_requests = 0
        self.key = ""
        self.t0 = time.time()

    # what is running now, in one line (recorded with every page sample of the load pass)
    def snapshot(self) -> str:
        try:
            with self.u.db() as conn:
                jobs = conn.execute(
                    "SELECT kind, count(*) FROM jobs WHERE status IN ('leased', 'running') "
                    "AND id NOT LIKE 'job_perfb_%%' GROUP BY kind ORDER BY kind").fetchall()
                builds = conn.execute(
                    "SELECT count(*) FROM code_task_runs WHERE finalize_ctx->>'workflow_run_id' = ANY(%s) "
                    "AND status <> ALL(%s)", (self.runs or [""], list(BUILD_TERMINAL))).fetchone()[0]
            parts = [f"{k}×{n}" for k, n in jobs] + ([f"builds×{builds}"] if builds else [])
            return " ".join(parts) or "idle"
        except Exception as exc:  # noqa: BLE001
            return f"unknown ({type(exc).__name__})"

    def _index(self) -> None:
        body = {"project_id": PROJECT, "actor": self.owner, "force": True}
        try:
            self.f.api.post("/v1/knowledge/repositories/index", body)
        except core.ApiError:
            # Whatever the console names as the actor, the graph's own queue takes a due row: the
            # next knowledge tick (every 30 s) enqueues it.
            with self.u.db() as conn:
                conn.execute("UPDATE kg_repo_index SET due = true, force = true, reason = 'requested', "
                             "updated_at = now() WHERE project_id = %s", (PROJECT,))
        self.index_requests += 1

    def _index_running(self) -> bool:
        with self.u.db() as conn:
            return bool(conn.execute(
                "SELECT 1 FROM jobs WHERE kind = 'knowledge.repository.index' AND project_id = %s "
                "AND status IN ('queued', 'leased', 'running') LIMIT 1", (PROJECT,)).fetchone())

    def _active_builds(self) -> int:
        with self.u.db() as conn:
            done = {r[0] for r in conn.execute(
                "SELECT id FROM workflow_runs WHERE id = ANY(%s) AND status = ANY(%s)",
                (self.runs or [""], list(core.TERMINAL))).fetchall()}
            built = {r[0] for r in conn.execute(
                "SELECT finalize_ctx->>'workflow_run_id' FROM code_task_runs WHERE "
                "finalize_ctx->>'workflow_run_id' = ANY(%s) AND status = ANY(%s)",
                (self.runs or [""], list(BUILD_TERMINAL))).fetchall()}
        return sum(1 for r in self.runs if r not in done and r not in built)

    def _start_build(self) -> None:
        from e2e.harness.drive import template_input
        from e2e.harness.stack import E2E_REPO_NAME, E2E_REPO_OWNER

        if not self.key:
            forked = self.f.api.post("/v1/delivery-workflows/fork", self.f.body(
                workflow_key=core.TEMPLATE_KEY, new_name=f"Perf load {secrets.token_hex(3)}"))
            self.key = str((forked.get("definition") or {}).get("workflow_key") or "")
            core.need(self.key, f"fork answered no copy: {json.dumps(forked)[:300]}")
        stamp = f"perf{len(self.runs)}{time.strftime('%H%M%S')}"
        run_input = {**template_input(core.TEMPLATE_KEY, stamp),
                     "repository": f"{E2E_REPO_OWNER}/{E2E_REPO_NAME}"}
        run_id = self.f.start(self.key, run_input)
        self.runs.append(run_id)
        self.cards.append(core.BuildCards(self.f, run_id, self.login))

    def run(self) -> None:
        try:
            self._index()
        except Exception as exc:  # noqa: BLE001
            self.errors.append(f"index: {exc}"[:300])
        while not self.stop.is_set():
            try:
                if self._active_builds() < LOAD_BUILDS and len(self.runs) < MAX_LOAD_BUILDS:
                    self._start_build()
                for cards in self.cards:
                    cards.tick()
                if self.index_requests < 4 and not self._index_running():
                    self._index()
            except Exception as exc:  # noqa: BLE001 — recorded; the measuring goes on
                self.errors.append(f"{type(exc).__name__}: {exc}"[:300])
                if len(self.errors) > 20:
                    return
            self.stop.wait(2.0)

    def end(self) -> None:
        self.stop.set()
        self.join(timeout=60)
        for run_id in self.runs:
            try:
                self.f.api.post(f"/v1/workflow-runs/{run_id}/cancel",
                                self.f.body(reason="perf budget: load pass over", compensate=False))
            except Exception:  # noqa: BLE001 — already ended
                pass


# ---- the run ------------------------------------------------------------------------------------

def _items(res: PassResult, budgets: bud.Budgets) -> list[bud.Item]:
    items = []
    for p in PAGES:
        loads = res.loads.get(p.name, [])
        # A load that never became interactive counts as the whole timeout; a page that never did
        # in any load has no number at all (NO-DATA, which fails).
        judged = [] if all(math.isnan(x) for x in loads) else \
            [float(PAGE_TIMEOUT_MS) if math.isnan(x) else x for x in loads]
        items.append(bud.judge_page(p.name, res.name, judged, budgets,
                                    "; ".join(sorted(set(res.notes.get(p.name, []))))[:160]))
    for route, samples in sorted(res.calls.items()):
        bad = sorted(s for s in res.statuses.get(route, set()) if s >= 400 or s == 0)
        items.append(bud.judge_route(route, res.name, samples, budgets,
                                     f"HTTP {','.join(map(str, bad))}" if bad else ""))
    return items


def top_queries(api: Any) -> tuple[str, list[str]]:
    got = api.get("/v1/system/queries", limit=10, order="total")
    if not got.get("available"):
        raise core.CheckFailed(f"GET /v1/system/queries: not available: {got.get('reason')}")
    lines = [f"{q['total_ms']:>9.0f}ms {q['calls']:>7} calls {q['mean_ms']:>8.1f}ms mean  "
             f"{q['query'][:150]}" for q in got.get("queries") or []]
    core.need(lines, "GET /v1/system/queries listed no statements after two measured passes")
    return f"{len(lines)} statements; the slowest {got['queries'][0]['total_ms']:.0f} ms in all", lines


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="scripts/e2e-gate.sh perf_budget", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--stack", choices=["new", "latest"], default="new")
    parser.add_argument("--keep", action="store_true", help="leave the stack up afterwards")
    parser.add_argument("--no-load", action="store_true", help="only the idle pass")
    parser.add_argument("--budgets", default=str(bud.BUDGETS_FILE))
    parser.add_argument("--report", help="write every item and setup check as JSON here")
    parser.add_argument("--known", action="append", default=[],
                        help="a setup check expected to fail (KNOWN-FAIL); also BOSS_PERF_KNOWN")
    parser.add_argument("--enterprise-env", help=argparse.SUPPRESS)   # the cloud gate passes it to every tier
    args = parser.parse_args(argv)
    args.api_only = False
    started = time.time()
    budgets = bud.load_budgets(Path(args.budgets))
    known = {k.strip() for k in os.environ.get("BOSS_PERF_KNOWN", "").split(",") + args.known if k.strip()}
    smoke = core.Smoke(known=known)
    # The API as an install runs it: Server-Timing on (cheap), no per-request SQL text kept.
    extra = json.loads(os.environ.get("BOSS_E2E_SERVICE_ENV") or "{}")
    extra.setdefault("BOSS_METRICS_KEEP_SQL", "0")
    os.environ["BOSS_E2E_SERVICE_ENV"] = json.dumps(extra)

    under: Optional[core.Under] = None
    browser: Optional[core.Browser] = None
    load: Optional[Load] = None
    items: list[bud.Item] = []
    code = 1
    try:
        under = core.boot(args, smoke)
        if under is None or not getattr(under, "ok", True):
            return smoke.summary()
        u = under
        holder: dict[str, Any] = {}

        def sign_in() -> str:
            holder["b"] = core.Browser(u)
            holder["cookie"] = holder["b"].sign_in()
            return "signed in through /login as the seeded Owner"
        if not smoke.run("setup.sign_in", sign_in):
            return smoke.summary()
        browser = holder["b"]
        origin = u.target.console_url.rstrip("/")
        session = core.SessionApi(u.target.api_url, holder["cookie"], origin)
        f = core.Flow(u, session)
        f.notes["login"] = browser.cookie_for
        smoke.run("setup.catalogue_and_repository", lambda: core.check_catalogue(f))
        smoke.run("setup.build_to_pr", lambda: core.check_from_template(f))

        def seed() -> str:
            from e2e.harness.perf_seed import seed as harness_seed, seed_guarded
            from e2e.perf_budget.seed import seed as perf_seed

            seed_guarded(u.state.database_url)
            a = harness_seed(u.state.database_url)
            b = perf_seed(u.state.database_url)
            return ", ".join(f"{k} {v}" for k, v in {**a, **b}.items())
        smoke.run("setup.seed_dataset", seed)

        build = f.notes.get("build_run")
        if not build:        # the setup build failed: a seeded build still gives the page a subject
            with u.db() as conn:
                row = conn.execute("SELECT id FROM code_task_runs WHERE project_id = %s "
                                   "ORDER BY created_at DESC LIMIT 1", (PROJECT,)).fetchone()
            build = row[0] if row else None
        values = {"org": ORG, "build": build or "{build}"}
        meter = Meter(browser, [PROJECT, ORG] + ([build] if build else []))

        print("\n── idle pass", flush=True)
        idle = run_pass("idle", meter, values)
        items += _items(idle, budgets)

        if not args.no_load:
            from e2e.harness.identity import load_accounts

            people = load_accounts(Path(u.target.accounts_file or ""))
            login = lambda role: core.http_sign_in(u.target.api_url, origin, people[role])  # noqa: E731
            load = Load(u, session, login, people["owner"].principal_id)
            load.start()

            def busy() -> str:
                deadline = time.time() + 120
                while time.time() < deadline:
                    now = load.snapshot()
                    if "knowledge.repository.index" in now or "builds×" in now:
                        return f"running: {now}"
                    time.sleep(1)
                raise core.CheckFailed("nothing ran within 120 s of starting the load "
                                       f"(index requests {load.index_requests}, builds {len(load.runs)}): "
                                       + "; ".join(load.errors[-3:]))
            smoke.run("load.started", busy)
            print("\n── load pass (repository index + scripted builds running)", flush=True)
            loaded = run_pass("load", meter, values, snapshot=load.snapshot)
            items += _items(loaded, budgets)
            load.end()
            samples = loaded.load_seen
            busy_share = sum(1 for s in samples if s != "idle" and not s.startswith("unknown")) / max(1, len(samples))

            def under_load() -> str:
                core.need(busy_share >= 0.5, f"only {busy_share:.0%} of the load pass's page samples had "
                          f"the index or a build running ({', '.join(sorted(set(samples)))[:300]})")
                return (f"{busy_share:.0%} of page samples under load; {len(load.runs)} builds started, "
                        f"{load.index_requests} index requests"
                        + (f"; load errors: {'; '.join(load.errors[-2:])}" if load.errors else ""))
            smoke.run("load.covered_the_pass", under_load)

        holder_q: dict[str, list[str]] = {}

        def queries() -> str:
            said, lines = top_queries(session)
            holder_q["lines"] = lines
            return said
        smoke.run("system.top_queries", queries)

        code, notes = bud.verdict(items, budgets)
        print("\n── the slowest items (value = a page's median load / a route's p95)")
        print(bud.table(items, limit=40))
        over = [it for it in items if it.status in ("FAIL", "NO-DATA", "STALE")]
        if over:
            print(f"\nOVER BUDGET ({len(over)}):")
            for it in over:
                print(f"  {it.key} [{it.passname}] {it.value_ms:.0f} ms > {it.budget_ms:.0f} ms"
                      + (f" ({it.note})" if it.note else ""))
        for line in notes:
            print(line)
        if holder_q.get("lines"):
            print("\n── the database's slowest statements (GET /v1/system/queries, by total time)")
            for line in holder_q["lines"]:
                print("  " + line)
    except KeyboardInterrupt:
        smoke.results.append(core.Result("interrupted", "FAIL", 0.0, "interrupted"))
    except Exception as exc:  # noqa: BLE001 — a harness failure is a failed tier, said in a sentence
        smoke.results.append(core.Result("harness", "FAIL", 0.0,
                                         f"{type(exc).__name__}: {exc} | "
                                         + " ".join(traceback.format_exc().splitlines()[-3:])[:400]))
    finally:
        if load is not None and load.is_alive():
            load.end()
        if browser is not None:
            browser.close()
        if under is not None and args.stack == "new" and not args.keep:
            from e2e.harness.stack import stop_state

            left = stop_state(under.state)
            if left:
                smoke.results.append(core.Result("stack.down", "FAIL", 0.0, "; ".join(left)[:400]))
        elif under is not None and args.keep:
            print(f"kept the stack: {under.state.run_dir} (scripts/e2e.sh down stops it)")
    if args.report:
        Path(args.report).write_text(json.dumps({
            "checks": [r.__dict__ for r in smoke.results],
            "items": [{**it.__dict__, "key": it.key} for it in items],
            "seconds": round(time.time() - started, 1)}, indent=2, default=str))
    checks = smoke.summary()
    verdict = "PASS" if max(code, checks) == 0 else "FAIL"
    print(f"{verdict}: perf budget — {sum(it.status == 'PASS' for it in items)} within budget, "
          f"{sum(it.status in ('FAIL', 'NO-DATA') for it in items)} over, "
          f"{sum(it.status == 'STALE' for it in items)} stale known, "
          f"{sum(it.status == 'KNOWN-OVER' for it in items)} known; {int(time.time() - started)}s in all")
    return max(code, checks)


if __name__ == "__main__":
    sys.exit(main())
