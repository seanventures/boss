// @vitest-environment happy-dom
/**
 * THE NEW PROJECT PAGE (BOSSAPP-1575, T12; wireframes W1, W1b, W2a/b, W4b, W5; decisions G1–G4),
 * clicked control by control on the real ProjectPage with the engine's answers stubbed:
 *
 *   Overview   the preview hero (Your app), Last good run (Open run: 1 press) or "No run has
 *              succeeded yet" with where it stopped, Change (the composer, N), the Build chip
 *              (the cockpit as a drawer: 1 press), latest activity, All runs, and the Journey,
 *              About and Captain folds (G3: one press opens each; nothing removed)
 *   Tabs       ten, in order (G2), each with an icon and a tooltip; arrow keys walk them
 *   Runs       filters in the address (status, workflow, words), a row opens the run in place,
 *              ← Runs keeps the filters, ‹ › step, Full run, Ask, You on a waiting row
 *   Repo       T14's repo browser mounted under tab=repo; Knowledge keeps the repositories card
 *   Knowledge  the repositories card only (the history is Repo's)
 *   Switch     BOSS_PROJECT_PAGE_V2 off (overview page.v2 false): eight tabs and "New work"
 *   G4         the old commit page address opens Repo › Compare on that commit (T14 repoCommitHref)
 * The nav budget: Preview, last good run, run history, Change and Build are each one press.
 */
import React, { act } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ refresh: vi.fn(), push: vi.fn(), replace: vi.fn() }),
  useSearchParams: () => new URLSearchParams(window.location.search),
  usePathname: () => "/",
}));
// The cockpit is Code Tasks' own component, reused unchanged: here it only has to be the one drawn.
vi.mock("../app/factory/cockpit", () => ({
  Cockpit: (p: { runId: string; onClose: () => void; onOpenBuild: (id: string) => void }) => (
    <div data-testid="cockpit-stub" data-run={p.runId}>
      <button type="button" data-testid="cockpit-stub-other" onClick={() => p.onOpenBuild("crun_99")}>other attempt</button>
      <button type="button" data-testid="cockpit-stub-close" onClick={p.onClose}>close</button>
    </div>
  ),
}));

import { ProjectPage } from "../app/projects/project-page";
import { CommitRedirect, repoCommitHref } from "../app/projects/[projectId]/commits/[sha]/commit-redirect";
import { latestBuild, buildChipWords } from "../app/projects/run-cards";
import { readRunsUrl, stoppedWords } from "../app/projects/tab-runs";
import { parseRuns, tookWords, TABS, TAB_WORDS, pageV2, tabsFor } from "../lib/project-experience";
import { FX_DEPLOYMENTS, FX_HEALTH, FX_KNOWLEDGE, FX_ONBOARDING, FX_OVERVIEW, FX_ROADMAP, FX_SETTINGS, FX_SUMMARY, FX_WORK } from "../lib/project-experience-fixtures";
import { codeOnly, cssOnly } from "./_helpers/source";
import { $$, choose, mountAs, stubFetch, tid, unmount, type Call } from "./_helpers/multirepo-fixtures";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const P = "helpdesk-ai-demo";
const settle = async (n = 10) => { for (let i = 0; i < n; i++) await act(async () => { await new Promise((r) => setTimeout(r, 0)); }); };
const press = async (el: Element | null) => { if (!el) throw new Error("nothing to press"); await act(async () => { (el as HTMLElement).click(); }); await settle(); };
const params = () => new URLSearchParams(window.location.search);
const ago = (ms: number) => new Date(Date.now() - ms).toISOString();
const WORK = FX_WORK.items as unknown as Record<string, unknown>[];

const step = (id: string, name: string, state: string, sub = "") => ({ id, name, kind: "capability", capability: id, stage: "build", state, started_at: "", completed_at: "", sub, refs: {} });
const run = (from: Record<string, unknown>, over: Record<string, unknown>) => ({ ...from, workflow: "Minor Feature", workflow_key: "minor_feature", took_s: null, stopped_at: null, actions: [], ...over });
const RERUN = { key: "rerun", label: "Run this workflow again", enabled: true, reason: "" };
const WAITING = run(WORK[0], { id: "wfr_43", run_number: 7, bucket: "waiting", label: "Visual refresh finish",
  steps: [step("plan", "Plan", "done"), step("build", "Build", "done"), step("deploy", "Deploy", "waiting")],
  stopped_at: { step_id: "deploy", name: "Deploy", state: "waiting", sub: "", index: 3, of: 3 }, created_at: ago(5 * 86_400_000) });
const GOOD = run(WORK[7], { id: "wfr_41", run_number: 6, bucket: "done", status: "completed", state: "done", label: "Add SLA timers to tickets", took_s: 3 * 3600 + 32 * 60,
  cost_usd: 1.51, steps: [step("plan", "Plan", "done"), step("build", "Build", "done"), step("review", "Review", "done")], actions: [RERUN],
  links: { ...(WORK[7].links as object), pr: { number: 3, external_url: "https://github.com/acme/helpdesk/pull/3" } } });
const FAILED = run(WORK[8], { id: "wfr_38", run_number: 5, bucket: "failed", status: "failed", state: "failed", label: "Agents can merge duplicate tickets",
  steps: [step("plan", "Plan", "done"), step("test", "Test", "failed", "3 failing in merge_test.py")],
  stopped_at: { step_id: "test", name: "Test", state: "failed", sub: "3 failing in merge_test.py", index: 2, of: 2 },
  actions: [{ ...RERUN, enabled: false, reason: "the run is stopped at a failed step: retry it, or stop it first" },
            { key: "retry_step", label: "Retry", enabled: true, reason: "", step_id: "test", title: "Run Test again" }] });
const ALL = [WAITING, GOOD, FAILED];

function runsBody(items: Record<string, unknown>[], search: string, lastGood: Record<string, unknown> | null = GOOD) {
  const q = new URLSearchParams(search);
  const st = q.get("status");
  const listed = items.filter((r) => (!st || r.bucket === st) && (!q.get("wf") || r.workflow_key === q.get("wf"))
    && (!q.get("q") || JSON.stringify([r.label, r.id]).toLowerCase().includes(String(q.get("q")).toLowerCase())));
  const count = (b: string) => items.filter((r) => r.bucket === b).length;
  return { enabled: true, items: listed, counts: { all: items.length, running: count("running"), waiting: count("waiting"), done: count("done"), failed: count("failed"), stopped: count("stopped") },
           workflows: [{ key: "minor_feature", name: "Minor Feature", count: items.length }], last_good: lastGood, latest: items[0] ?? null, total: items.length, cost_usd: 4.29 };
}

const HISTORY = { repository: "acme/helpdesk", source: "github", branch: "main",
  items: [{ sha: "011527a9f00d", parents: ["aa11"], merge: false, author: "Fern", date: ago(3_600_000), message: "Add SLA timers", change: null }] };

/** The Workflows area's own reads (its proxy), for the run page embedded in Runs. */
const DW_RUN = { id: "wfr_41", project_id: P, status: "completed", finished: true, workflow_key: "minor_feature", workflow_name: "Minor Feature", version: 1,
  steps_done: 2, step_count: 2, created_at: ago(86_400_000), input: { title: "Add SLA timers to tickets" }, actions: [],
  steps: [{ step_id: "plan", step_kind: "capability", status: "succeeded", attempt: 1, output: {}, started_at: ago(86_400_000), completed_at: ago(86_000_000) },
          { step_id: "build", step_kind: "capability", status: "succeeded", attempt: 1, output: {}, started_at: ago(86_000_000), completed_at: ago(80_000_000) }] };
function dwAnswer(c: Call): { body: unknown } | undefined {
  if (c.path !== "/api/delivery-workflows" || c.method !== "GET") return undefined;
  const view = new URLSearchParams(c.search).get("view");
  const table: Record<string, unknown> = { capabilities: { capabilities: [], manual_approval_risk_floor: 2 }, catalogue: { items: [] }, installed: { items: [] },
    runs: { runs: [DW_RUN] }, runs_with_tests: { runs: [DW_RUN] }, custom_steps: { steps: [] }, schedules: { schedules: [] } };
  return view && view in table ? { body: table[view] } : undefined;
}

function engine(opts: { overview?: Record<string, unknown>; runs?: Record<string, unknown>[]; lastGood?: Record<string, unknown> | null; work?: unknown; over?: (c: Call) => { status?: number; body: unknown } | undefined } = {}) {
  return stubFetch((c) => {
    const o = opts.over?.(c);
    if (o) return o;
    const dw = dwAnswer(c);
    if (dw) return dw;
    if (c.method !== "GET") return { body: { ok: true } };
    if (c.path === "/v1/projects/summary") return { body: FX_SUMMARY };
    if (c.path === `/v1/projects/${P}/runs`) return { body: runsBody(opts.runs ?? ALL, c.search, opts.lastGood === undefined ? GOOD : opts.lastGood) };
    if (c.path === `/v1/projects/${P}/history`) return { body: HISTORY };
    const m = c.path.match(/^\/v1\/projects\/([^/]+)\/(overview|work|knowledge|deployments|onboarding|settings|health|captain)$/);
    if (m) {
      const table: Record<string, unknown> = { overview: opts.overview ?? FX_OVERVIEW, work: opts.work ?? FX_WORK, knowledge: FX_KNOWLEDGE, deployments: FX_DEPLOYMENTS,
        onboarding: { ...FX_ONBOARDING, state: "ready" }, settings: FX_SETTINGS, health: FX_HEALTH };
      return { body: table[m[2]] };
    }
    if (c.path === "/v1/ambient/roadmap") return { body: FX_ROADMAP };
    return undefined;
  });
}

async function openProject(q = "") {
  window.history.replaceState(null, "", `/?org=org_1&project_id=${P}&area=project${q}`);
  await mountAs(<ProjectPage projectId={P} actor="ceo" orgId="org_1" />, "owner");
  await settle(14);
}

beforeEach(() => { window.history.replaceState(null, "", "/"); });
afterEach(() => { unmount(); vi.restoreAllMocks(); });

describe("the parts", () => {
  it("ten tabs in order (G2); the switch off keeps the eight; an engine that does not say is on", () => {
    expect(tabsFor(true).map((t) => TAB_WORDS[t])).toEqual(["Overview", "Runs", "Repo", "Work", "Findings", "Roadmap", "Knowledge", "Deployments", "Health", "Settings"]);
    expect(tabsFor(false)).toHaveLength(8);
    expect(TABS).toHaveLength(10);
    expect(pageV2(null)).toBe(true);
    expect(pageV2({ page: { v2: false } })).toBe(false);
  });
  it("durations, where a run stopped, the latest build and the Runs address read in words", () => {
    expect(tookWords(3 * 3600 + 32 * 60)).toBe("3h 32m");
    expect(tookWords(45 * 60)).toBe("45m");
    expect(tookWords(null)).toBe("");
    const runs = parseRuns(runsBody(ALL, ""));
    expect(stoppedWords(runs.items.find((r) => r.id === "wfr_38")!)).toBe("Test: 3 failing in merge_test.py");
    expect(stoppedWords(runs.items.find((r) => r.id === "wfr_43")!)).toBe("Deploy needs you");
    expect(latestBuild(FX_WORK.items as never)).toMatchObject({ id: "crun_43", state: "needs_you" });
    // The chip says when, too (P-8): "Build · waiting for you · 3h".
    expect(buildChipWords(latestBuild(FX_WORK.items as never))).toMatch(/^Build · waiting for you( · .+)?$/);
    expect(buildChipWords(null)).toBe("No build yet");
    expect(readRunsUrl("?tab=runs&status=failed&flow=minor_feature&rq=dup&run=wfr_1")).toEqual({ status: "failed", flow: "minor_feature", q: "dup", run: "wfr_1" });
    expect(readRunsUrl("?status=bogus").status).toBe("all");
  });
});

describe("W1 Overview: the app first", () => {
  it("draws the hero, Last good run, Change and Build, latest activity and the folds", async () => {
    engine();
    await openProject();
    expect(tid("px-overview")!.hasAttribute("data-v2")).toBe(true);
    expect(tid("px-ov-hero")).not.toBeNull();
    expect(tid("px-ov-app-none") ?? tid("px-ov-app")).not.toBeNull();
    const lg = tid("px-ov-lastgood")!;
    expect(lg.getAttribute("data-state")).toBe("good");
    expect(lg.textContent).toContain("Add SLA timers to tickets");
    expect(tid("px-ov-lastgood-meta")!.textContent).toContain("3h 32m");
    expect(tid("px-ov-lastgood-pr")!.getAttribute("href")).toBe("https://github.com/acme/helpdesk/pull/3");
    expect(tid("px-ov-change")!.textContent).toContain("Change");
    expect(tid("px-ov-build")!.textContent).toMatch(/^Build · waiting for you( · .+)?$/);
    expect(document.getElementById("px-ov-rw")!.textContent).toBe("Latest activity");
    // Folded by default (G3): their cards are not drawn until opened.
    expect(tid("px-tiles")).toBeNull();
    expect(tid("px-ov-captain")).toBeNull();
  });

  it("Last good run › Open run is one press: the run, in place, under Runs", async () => {
    engine();
    await openProject();
    await press(tid("px-ov-lastgood-open"));
    expect(params().get("tab")).toBe("runs");
    expect(params().get("run")).toBe("wfr_41");
    expect(tid("px-run-view")).not.toBeNull();
    // The Workflows area's own run page, embedded: its step map and who did each step; the
    // project page keeps the way back (no "Back to runs" / "Exit full page" of its own).
    expect(tid("px-run-panel")!.querySelector("[data-testid='run-full-page']")).not.toBeNull();
    expect(tid("run-full-back")).toBeNull();
    expect(tid("exit-full-page")).toBeNull();
    expect(params().get("area")).toBe("project");
  });

  it("W1b: no run has succeeded — says so, where the latest stopped, Open the run and Why it failed", async () => {
    engine({ runs: [FAILED], lastGood: null });
    await openProject();
    const lg = tid("px-ov-lastgood")!;
    expect(lg.getAttribute("data-state")).toBe("none");
    expect(lg.textContent).toContain("No run has succeeded yet");
    expect(tid("px-ov-lastgood-where")!.textContent).toContain("Test: 3 failing in merge_test.py");
    await press(tid("px-ov-lastgood-why"));
    expect(params().get("drawer")).toBe("work:wfr_38");
    window.history.replaceState(null, "", `/?org=org_1&project_id=${P}&area=project`);
    await act(async () => { window.dispatchEvent(new PopStateEvent("popstate")); });
    await settle();
    await press(tid("px-ov-lastgood-open-latest"));
    expect(params().get("run")).toBe("wfr_38");
  });

  it("R4-17: a stopped run says where once, and a title cut mid-word reads in whole words", async () => {
    const cut = "Add a priority dashboard for helpdesk with SLA badges per ticket (urgent 1h, hig"; // the engine's 80-character cut
    engine({ runs: [{ ...FAILED, bucket: "stopped", status: "cancelled", title: cut,
      stopped_at: { step_id: "deploy", name: "Deploy", state: "stopped", sub: "Stopped at Deploy", index: 2, of: 2 } }], lastGood: null });
    await openProject();
    const where = tid("px-ov-lastgood-where")!.textContent!;
    expect(where).toContain("stopped at Deploy.");
    expect(where).not.toMatch(/stopped: Stopped/i);
    expect(where.match(/stopped at deploy/gi)).toHaveLength(1);
    expect(where).toContain("SLA badges per ticket…");
    expect(where).not.toContain("(urgent 1h, hig");
  });

  it("a first run still going reads 'First run in progress', never 'none succeeded'", async () => {
    engine({ runs: [{ ...WAITING, bucket: "running", stopped_at: { ...(WAITING.stopped_at as unknown as object), state: "now" } }], lastGood: null });
    await openProject();
    expect(tid("px-ov-lastgood")!.getAttribute("data-state")).toBe("first");
    expect(tid("px-ov-lastgood")!.textContent).toContain("First run in progress");
    expect(tid("px-ov-lastgood-where")!.textContent).toContain("step 3 of 3");
    expect(tid("px-ov-lastgood-why")).toBeNull();
  });

  it("Change is one press: the composer on this page (header, Overview, and N)", async () => {
    engine();
    await openProject();
    expect(tid("px-head-new-work")!.textContent).toContain("Change");
    expect(tid("px-head-new-work")!.getAttribute("title")).toContain("(N)");
    await press(tid("px-ov-change"));
    expect(tid("px-composer")).not.toBeNull();
    await act(async () => { tid("px-composer")!.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true })); });
    await settle();
    await press(tid("px-head-new-work"));
    expect(tid("px-composer")).not.toBeNull();
  });

  it("Build is one press: the cockpit as a drawer here; another attempt, the full cockpit, close", async () => {
    engine();
    await openProject();
    expect(tid("px-head-build")!.getAttribute("data-state")).toBe("needs_you");
    await press(tid("px-ov-build"));
    expect(params().get("drawer")).toBe("build:crun_43");
    expect(tid("px-drawer-cockpit")).not.toBeNull();
    expect(tid("cockpit-stub")!.getAttribute("data-run")).toBe("crun_43");
    expect(tid("px-drawer-cockpit-full")!.getAttribute("href")).toContain("area=code_tasks");
    expect(tid("px-drawer-cockpit-full")!.getAttribute("href")).toContain("build=crun_43");
    await press(tid("cockpit-stub-other"));
    expect(params().get("drawer")).toBe("build:crun_99");
    await press(tid("cockpit-stub-close"));
    expect(params().get("drawer")).toBeNull();
    await press(tid("px-head-build"));
    expect(params().get("drawer")).toBe("build:crun_43");
  });

  it("with nothing built, the Build chip says so and opens Change", async () => {
    engine({ work: { items: [] } });
    await openProject();
    expect(tid("px-ov-build")!.textContent).toBe("No build yet");
    await press(tid("px-ov-build"));
    expect(tid("px-composer")).not.toBeNull();
  });

  it("each fold opens with one press and keeps its cards and actions; All runs opens Runs", async () => {
    engine();
    await openProject();
    const jt = tid("px-ov-fold-journey-toggle")!;
    expect(jt.getAttribute("aria-expanded")).toBe("false");
    expect(jt.getAttribute("title")).toBe("Show Journey");
    await press(jt);
    expect(jt.getAttribute("aria-expanded")).toBe("true");
    expect(tid("px-tiles")).not.toBeNull();
    expect(tid("px-ov-needs")).not.toBeNull();
    expect($$("[data-testid^='px-journey-']").length).toBeGreaterThan(0);
    await press(tid("px-tile-work"));
    expect(params().get("tab")).toBe("work");
    window.history.replaceState(null, "", `/?org=org_1&project_id=${P}&area=project`);
    await act(async () => { window.dispatchEvent(new PopStateEvent("popstate")); });
    await settle();
    await press(tid("px-ov-fold-captain-toggle"));
    expect(tid("px-ov-captain")).not.toBeNull();
    expect(tid("px-ov-next")).not.toBeNull();
    await press(tid("px-ov-fold-captain-toggle"));
    expect(tid("px-ov-captain")).toBeNull();
    await press(tid("px-ov-all-runs"));
    expect(params().get("tab")).toBe("runs");
  });
});

describe("W1 the preview hero", () => {
  const APP = { run_id: "crun_43", name: "HelpDesk", title: "", version: "main", version_label: "main @ 011527a", version_words: "Main",
    pr_number: null, pr_url: "", preview_id: "prev_abc", state: "running", words: "Running", href: "/v1/previews/prev_abc/web/", error: "",
    recreate: false, live_url: "https://staging.example.test" };

  it("frames the running app, with Open, Restart, Log and Staging; Restart is Infra's own restart", async () => {
    const calls = engine({ overview: { ...FX_OVERVIEW, app: APP } });
    await openProject();
    const frame = tid("px-hero-frame") as HTMLIFrameElement;
    expect(frame.getAttribute("src")).toBe("/v1/previews/prev_abc/web/");
    expect(frame.getAttribute("sandbox")).toContain("allow-scripts");
    expect(tid("px-hero-open")!.textContent).toContain("Open preview");
    expect(tid("px-hero-staging")!.getAttribute("href")).toBe("https://staging.example.test");
    expect(tid("px-hero-version")!.textContent).toContain("main @ 011527a");
    await press(tid("px-hero-restart"));
    expect(calls.some((c) => c.method === "POST" && c.path === "/v1/infra/previews/prev_abc/restart")).toBe(true);
    expect(tid("px-hero-said")!.textContent).toContain("Restarting");
    await press(tid("px-hero-log"));
    expect(tid("inf-preview-log")).not.toBeNull();
  });

  it("with nothing running, the frame offers Start preview and no Restart", async () => {
    engine({ overview: { ...FX_OVERVIEW, app: { ...APP, state: "stopped", href: "", recreate: true } } });
    await openProject();
    expect(tid("px-hero-frame")).toBeNull();
    expect(tid("px-hero-empty")!.textContent).toContain("No preview running");
    expect(tid("px-hero-start")!.textContent).toContain("Recreate preview");
    expect(tid("px-hero-restart")).toBeNull();
  });

  it("the console may frame only the preview's own origin, never be framed itself", async () => {
    const { contentSecurityPolicy, previewFrameSources } = await import("../middleware");
    expect(previewFrameSources("boss.example.test:3000", "https", {})).toEqual(["https://boss.example.test:3001", "https://*.boss.example.test:3001"]);
    expect(previewFrameSources("192.0.2.10:3000", "http", { port: "4001" })).toEqual(["http://192.0.2.10:4001", "http://*.localhost:4001"]);
    expect(previewFrameSources("x:3000", "http", { port: "off" })).toEqual([]);
    expect(previewFrameSources("x", "http", { origin: "https://previews.example.test" })).toEqual(["https://previews.example.test", "https://*.previews.example.test"]);
    // A configured origin whose host is not a plain name never widens frame-src or ends it early.
    for (const bad of ["http://*", "http://*.example.test", "http://a;script-src", "http://a%3bb", "javascript:alert(1)", "data:text/html,x"]) {
      expect(previewFrameSources("boss.example.test", "https", { origin: bad })).toEqual([]);
    }
    expect(previewFrameSources("x", "http", { origin: "http://[::1]:3001" })).toEqual(["http://[::1]:3001", "http://*.localhost:3001"]);
    const csp = contentSecurityPolicy("n", false, [], previewFrameSources("boss.example.test", "https", {}));
    expect(csp).toContain("frame-src 'self' https://boss.example.test:3001 https://*.boss.example.test:3001");
    expect(csp).toContain("frame-ancestors 'none'");
  });
});

describe("W2a row actions: Rerun and Retry, as the run offers them", () => {
  it("Rerun starts the same workflow with the run's input; Retry retries the stopped step; a refused one says why", async () => {
    const calls = engine({ over: (c) => (c.path === "/api/delivery-workflows" && c.method === "GET"
      ? { body: { id: "wfr_41", workflow_key: "minor_feature", input: { title: "SLA timers", adopt_code_task_run_id: "crun_1" } } }
      : c.path === "/api/delivery-workflows" ? { body: { id: "wfr_new" } } : undefined) });
    await openProject("&tab=runs");
    const rerun = tid("px-runs-rerun-wfr_41")!;
    expect(rerun.getAttribute("title")).toContain("Rerun");
    await press(rerun);
    const start = calls.find((c) => c.method === "POST" && (c.body as { action?: string })?.action === "start") as Call;
    expect(start.body).toMatchObject({ action: "start", workflow_key: "minor_feature", rerun_of: "wfr_41", input: { title: "SLA timers" } });
    expect((start.body as { input: Record<string, unknown> }).input.adopt_code_task_run_id).toBeUndefined();
    expect(params().get("run")).toBeNull();
    const refused = tid("px-runs-rerun-wfr_38")!;
    expect(refused.hasAttribute("disabled")).toBe(true);
    expect(refused.getAttribute("title")).toContain("Not available: the run is stopped at a failed step");
    await press(tid("px-runs-retry-wfr_38"));
    const retry = calls.find((c) => c.method === "POST" && (c.body as { action?: string })?.action === "retry_step") as Call;
    expect(retry.body).toMatchObject({ action: "retry_step", run_id: "wfr_38", step_id: "test" });
    expect(tid("px-runs-retry-wfr_43")).toBeNull();
  });
});

describe("G2 the tab row", () => {
  it("ten tabs, each with an icon and a tooltip; arrow keys walk them; Runs and Repo are one press", async () => {
    engine();
    await openProject();
    const tabs = $$("[data-testid='px-tabs'] [role='tab']");
    const words = ["Overview", "Runs", "Repo", "Work", "Findings", "Roadmap", "Knowledge", "Deployments", "Health", "Settings"];
    expect(tabs).toHaveLength(10);
    tabs.forEach((t, i) => expect(t.textContent!.startsWith(words[i])).toBe(true));
    for (const t of tabs) { expect(t.getAttribute("title")).toBeTruthy(); expect(t.querySelector("svg")).not.toBeNull(); }
    await act(async () => { tid("px-tabs")!.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowRight", bubbles: true })); });
    await settle();
    expect(params().get("tab")).toBe("runs");
    await press(tid("px-tab-repo"));
    expect(params().get("tab")).toBe("repo");
    expect(tid("px-panel-repo")).not.toBeNull();
  });

  it("the header's repo and History chips open Repo", async () => {
    engine();
    await openProject();
    await press(tid("px-head-repo"));
    expect(params().get("tab")).toBe("repo");
    window.history.replaceState(null, "", `/?org=org_1&project_id=${P}&area=project`);
    await act(async () => { window.dispatchEvent(new PopStateEvent("popstate")); });
    await settle();
    await press(tid("px-head-history"));
    expect(params().get("tab")).toBe("repo");
    expect(params().get("rv")).toBe("commits");
  });
});

describe("W2 Runs", () => {
  it("lists every run with its status, counts on the filters and the total; the filters are the address", async () => {
    engine();
    await openProject("&tab=runs");
    expect($$("[data-testid^='px-runs-row-']")).toHaveLength(3);
    expect(tid("px-runs-f-all")!.textContent).toContain("3");
    expect(tid("px-runs-f-failed")!.textContent).toContain("1");
    expect(tid("px-runs-stopped-wfr_38")!.textContent).toBe("Test: 3 failing in merge_test.py");
    expect(tid("px-runs-foot")!.textContent).toContain("$4.29");
    await press(tid("px-runs-f-failed"));
    expect(params().get("status")).toBe("failed");
    expect(tid("px-runs-f-failed")!.getAttribute("aria-pressed")).toBe("true");
    await settle();
    expect($$("[data-testid^='px-runs-row-']").map((r) => r.getAttribute("data-testid"))).toEqual(["px-runs-row-wfr_38"]);
    await choose(tid("px-runs-flow"), "minor_feature");
    expect(params().get("wf")).toBe("minor_feature");
    expect(params().get("flow")).toBeNull();
    expect(params().get("status")).toBe("failed");
    await press(tid("px-runs-f-all"));
    expect(params().get("status")).toBeNull();
  });

  it("search runs by words (Enter); nothing matching offers Show all runs", async () => {
    engine();
    await openProject("&tab=runs");
    const input = tid("px-runs-search") as HTMLInputElement;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, "zzz-nothing");
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await act(async () => { input.form!.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })); });
    await settle();
    expect(params().get("rq")).toBe("zzz-nothing");
    expect(tid("px-runs-empty")).not.toBeNull();
    await press(tid("px-runs-clear"));
    expect(params().get("rq")).toBeNull();
    await settle();
    expect($$("[data-testid^='px-runs-row-']")).toHaveLength(3);
  });

  it("a row opens the run in place; ← Runs keeps the filters; ‹ › step; Full run and Ask", async () => {
    engine();
    await openProject("&tab=runs&status=done");
    await settle();
    await press(tid("px-runs-row-wfr_41"));
    expect(params().get("run")).toBe("wfr_41");
    expect(tid("px-run-view")).not.toBeNull();
    expect(tid("px-run-full")!.getAttribute("href")).toContain("wfr=wfr_41");
    expect(tid("px-run-full")!.getAttribute("href")).toContain("area=delivery_workflows");
    await press(tid("px-run-back"));
    expect(params().get("run")).toBeNull();
    expect(params().get("status")).toBe("done");
    await press(tid("px-runs-f-all"));
    await settle();
    await press(tid("px-runs-open-wfr_43"));
    expect(tid("px-run-prev")!.hasAttribute("disabled")).toBe(true);
    await press(tid("px-run-next"));
    expect(params().get("run")).toBe("wfr_41");
    await press(tid("px-run-prev"));
    expect(params().get("run")).toBe("wfr_43");
    await press(tid("px-run-ask"));
    expect(params().get("drawer")).toBe("captain");
  });

  it("a waiting run's You opens what it asks", async () => {
    engine();
    await openProject("&tab=runs");
    await press(tid("px-runs-you-wfr_43"));
    expect(params().get("drawer")).toBe("work:wfr_43");
    expect(params().get("run")).toBeNull();
  });

  it("an engine without the runs read says where runs are instead of failing", async () => {
    engine({ over: (c) => (c.path === `/v1/projects/${P}/runs` ? { status: 404, body: { detail: "Not Found" } } : undefined) });
    await openProject("&tab=runs");
    expect(tid("px-runs-workflows")!.getAttribute("href")).toContain("area=delivery_workflows");
  });
});

describe("Repo (T14's browser, mounted here) and Knowledge", () => {
  it("Repo is T14's repo tab; turned off on the install, the history list instead; Knowledge keeps the repositories only", async () => {
    engine();
    await openProject("&tab=repo");
    expect(tid("px-tab-repo")!.getAttribute("aria-selected")).toBe("true");
    expect(tid("px-panel-repo")!.querySelector("[data-testid='rp'], [data-testid='rp-refused']")).not.toBeNull();
    await press(tid("px-tab-knowledge"));
    expect(tid("px-knowledge")).not.toBeNull();
    expect(tid("px-kn-repos")).not.toBeNull();
    expect(tid("px-kn-add-repo")).not.toBeNull();
    expect(tid("px-history")).toBeNull();
    expect(tid("rp")).toBeNull();
  });

  it("repo browsing off on the install: the Repo tab shows the old History list", async () => {
    engine({ over: (c) => (c.path.startsWith(`/v1/projects/${P}/repo/`)
      ? { status: 404, body: { error: "repo_browse_off", message: "Repository browsing is turned off on this install." } } : undefined) });
    await openProject("&tab=repo");
    expect(tid("px-history")).not.toBeNull();
  });
});

describe("the switch (BOSS_PROJECT_PAGE_V2 off)", () => {
  it("eight tabs, '+ New work', no Build chip, the old Overview; a Runs link lands on the Overview", async () => {
    engine({ overview: { ...FX_OVERVIEW, page: { v2: false } } });
    await openProject("&tab=runs");
    expect($$("[data-testid='px-tabs'] [role='tab']")).toHaveLength(8);
    expect(tid("px-tab-knowledge")!.textContent).toContain("Repo & knowledge");
    expect(tid("px-head-new-work")!.textContent).toContain("New work");
    expect(tid("px-head-build")).toBeNull();
    expect(tid("px-phone-bar")).toBeNull();
    expect(tid("px-overview")!.hasAttribute("data-v2")).toBe(false);
    expect(tid("px-tiles")).not.toBeNull();
  });
});

describe("W5 phone and G4 the old commit address", () => {
  it("Change and Build sit in a bottom bar on a phone, hidden on a desktop", async () => {
    engine();
    await openProject();
    expect(tid("px-phone-build")).not.toBeNull();
    await press(tid("px-phone-change"));
    expect(tid("px-composer")).not.toBeNull();
    const css = cssOnly("app/projects/px.css");
    expect(css).toMatch(/\.px-phone-bar \{ display: none; \}/);
    expect(css).toMatch(/\.px-phone-bar \{ display: flex;[^}]*position: fixed;/);
  });

  it("opens Repo on that commit when the page is on; stays the commit page when off or unknown", async () => {
    expect(repoCommitHref(P, "011527a", null)).toMatch(/tab=repo.*rv=compare.*sha=011527a|tab=repo.*sha=011527a.*rv=compare/);
    expect(repoCommitHref(P, "011527a", "acme/x")).toContain("repo=acme%2Fx");
    const go = vi.fn();
    engine();
    await mountAs(<CommitRedirect projectId={P} sha="011527a" repo={null} onGo={go}><div data-testid="old-commit" /></CommitRedirect>);
    await settle();
    expect(go).toHaveBeenCalledWith(repoCommitHref(P, "011527a", null));
    unmount();
    const stay = vi.fn();
    engine({ over: (c) => (c.path === `/v1/projects/${P}/runs` ? { body: { enabled: false, items: [] } } : undefined) });
    await mountAs(<CommitRedirect projectId={P} sha="011527a" repo={null} onGo={stay}><div data-testid="old-commit" /></CommitRedirect>);
    await settle();
    expect(stay).not.toHaveBeenCalled();
    expect(tid("old-commit")).not.toBeNull();
    expect(codeOnly("app/projects/[projectId]/commits/[sha]/page.tsx")).toMatch(/<CommitRedirect/);
  });
});
