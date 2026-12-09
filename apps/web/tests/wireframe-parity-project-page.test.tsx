// @vitest-environment happy-dom
/**
 * WIREFRAME PARITY, THE PROJECT PAGE (audit 2026-12-08, release 1.4.0): every control the audit
 * found missing, pressed on the real ProjectPage against the routes it calls, in the state it is
 * drawn for, and held (hidden or disabled) without the permission.
 *
 *   P1-1  start card F / G9: a viewer opens New work read-only (Change → View, the bar, N);
 *         Start and Add to Next are held with the reason, and nothing is started
 *   P1-4  Runs › Run a workflow: the Workflows area's own Start form (gated workflow_run:start)
 *   P1-6  the empty Last good run card: Retry step (POST retry_step, gated workflow_run:control)
 *   P2    the header History chip opens Repo › Commits; the build drawer is `build:<id>` (the
 *         older `cockpit:<id>` still opens it); the Runs filter is `wf` (`flow` still read) and
 *         `step` stays on Runs; a sample's stand-in environment is labelled "sample"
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
import { RUNS_URL_KEYS, forgetInstalledWorkflows, readRunsUrl } from "../app/projects/tab-runs";
import { leaveTabsUrl } from "../app/projects/tab-url";
import { FX_DEPLOYMENTS, FX_HEALTH, FX_KNOWLEDGE, FX_ONBOARDING, FX_OVERVIEW, FX_ROADMAP, FX_SETTINGS, FX_SUMMARY, FX_WORK } from "../lib/project-experience-fixtures";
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

async function openProject(q = "", role: "owner" | "operator" | "viewer" | "auditor" = "owner") {
  window.history.replaceState(null, "", `/?org=org_1&project_id=${P}&area=project${q}`);
  await mountAs(<ProjectPage projectId={P} actor="ceo" orgId="org_1" />, role);
  await settle(14);
}

beforeEach(() => { window.history.replaceState(null, "", "/"); });
afterEach(() => { unmount(); vi.restoreAllMocks(); });

const posts = (calls: Call[]) => calls.filter((c) => c.method === "POST");
const starts = (calls: Call[]) => posts(calls).filter((c) => c.path === "/api/delivery-workflows" || /\/work$/.test(c.path) || /\/work\/plan/.test(c.path));
/** Where a console link went (lib navigateTo presses an anchor): the hrefs, in order. */
function followLinks(): string[] {
  const went: string[] = [];
  vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (this: HTMLAnchorElement) { went.push(this.getAttribute("href") ?? ""); });
  return went;
}

describe("P1-1 start card F / G9: a viewer sees who would do each step, read-only", () => {
  it("Change reads View for a viewer and opens New work; Start and Add to Next are held with the reason; nothing starts", async () => {
    const calls = engine();
    await openProject("", "viewer");
    const door = tid("px-head-new-work")!;
    expect(door.getAttribute("aria-disabled")).toBeNull();
    expect(door.getAttribute("data-mode")).toBe("view");
    expect(door.textContent).toContain("View");
    expect(door.title).toContain("workflow_run:start");
    await press(door);
    expect(tid("px-composer")).not.toBeNull();
    const start = tid("px-compose-start")!;
    expect(start.getAttribute("aria-disabled")).toBe("true");
    expect(start.getAttribute("data-permission")).toBe("workflow_run:start");
    expect(start.title).toMatch(/\S/);
    expect(tid("px-nw-next")!.getAttribute("aria-disabled")).toBe("true");
    expect(tid("px-nw-viewonly")!.textContent).toContain("workflow_run:start");
    // The card itself: the read is project:read, so the start card's line is drawn for a viewer.
    await settle(10);
    await press(start);
    await act(async () => { document.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", metaKey: true, bubbles: true })); });
    await settle();
    expect(starts(calls)).toEqual([]);
  });

  it("the Overview's Change and the Work tab's bar open it too; an owner's Change is the primary Change", async () => {
    engine();
    await openProject("&tab=work", "viewer");
    const bar = tid("px-nw-bar-input")!;
    expect(bar.getAttribute("aria-disabled")).toBeNull();
    expect(bar.getAttribute("data-mode")).toBe("view");
    await press(bar);
    expect(tid("px-composer")).not.toBeNull();
    unmount();
    engine();
    await openProject("", "owner");
    const door = tid("px-head-new-work")!;
    expect(door.getAttribute("data-kind")).toBe("primary");
    expect(door.getAttribute("data-mode")).toBeNull();
    expect(door.textContent).toContain("Change");
    await press(door);
    expect(tid("px-nw-viewonly")).toBeNull();
    expect(tid("px-compose-start")!.getAttribute("aria-disabled")).toBeNull();
  });
});

describe("P1-4 Runs › Run a workflow", () => {
  const INSTALLED = { items: [{ id: "d1", workflow_key: "minor_feature", name: "Minor Feature", is_catalogue: false, forked_from_version_id: null, namespace: "p" },
                              { id: "d2", workflow_key: "incident_response", name: "Incident Response", is_catalogue: true, forked_from_version_id: null, namespace: "boss" }] };
  const installed = (c: Call) => (c.path === "/api/delivery-workflows" && new URLSearchParams(c.search).get("view") === "installed" ? { body: INSTALLED } : undefined);

  beforeEach(() => forgetInstalledWorkflows());

  it("lists this project's installed workflows and opens the chosen one in this project's own Start form (R4-8)", async () => {
    const calls = engine({ over: installed });
    await openProject("&tab=runs");
    const went = followLinks();
    const run = tid("px-runs-run")!;
    expect(run.getAttribute("data-permission")).toBe("workflow_run:start");
    expect(run.querySelector("svg")).not.toBeNull();
    expect(run.title).toContain("Start form");
    // READ ONCE, AHEAD OF THE PRESS: the list is there when the menu opens.
    const reads = () => calls.filter((c) => c.method === "GET" && c.path === "/api/delivery-workflows" && c.search.includes("view=installed")).length;
    expect(reads()).toBe(1);
    await press(run);
    expect(tid("px-runs-run-menu")).not.toBeNull();
    expect(tid("px-runs-run-menu")!.textContent).not.toContain("Reading the workflows");
    expect(tid("px-runs-run-menu")!.className).toContain("px-runs-menu");
    await press(run);
    await press(run);
    expect(reads()).toBe(1);
    await press(tid("px-runs-run-incident_response"));
    // STAYS IN THE PROJECT: New work opens here, on that workflow; nothing navigates away.
    expect(went).toEqual([]);
    expect(params().get("project_id")).toBe(P);
    expect(params().get("area")).not.toBe("delivery_workflows");
    expect(tid("px-composer")).not.toBeNull();
    expect(calls.some((c) => c.method === "GET" && /\/work\/plan$/.test(c.path) && c.search.includes("workflow_key=incident_response"))).toBe(true);
  });

  it("a workflow added from the Library (a console write) shows in the menu without a reload", async () => {
    let added = false;
    const SRE = { id: "d3", workflow_key: "sre_incident", name: "SRE Incident", is_catalogue: true, forked_from_version_id: null, namespace: "boss" };
    const calls = engine({ over: (c: Call) => (c.path === "/api/delivery-workflows" && new URLSearchParams(c.search).get("view") === "installed"
      ? { body: { items: added ? [...INSTALLED.items, SRE] : INSTALLED.items } } : undefined) });
    await openProject("&tab=runs");
    const reads = () => calls.filter((c) => c.method === "GET" && c.path === "/api/delivery-workflows" && c.search.includes("view=installed")).length;
    await press(tid("px-runs-run"));
    expect(tid("px-runs-run-sre_incident")).toBeNull();
    await press(tid("px-runs-run"));
    // Library › Add to project lands: every successful console write ends the kept answers.
    added = true;
    const { pxChanged } = await import("../lib/px-cache");
    await act(async () => { pxChanged(); });
    await press(tid("px-runs-run"));
    expect(reads()).toBe(2);
    expect(tid("px-runs-run-sre_incident")).not.toBeNull();
  });

  it("with a workflow picked in the filter it opens that one's form at once, in the project", async () => {
    const calls = engine({ over: installed });
    await openProject("&tab=runs&wf=minor_feature");
    const went = followLinks();
    await press(tid("px-runs-run"));
    expect(tid("px-runs-run-menu")).toBeNull();
    expect(went).toEqual([]);
    expect(tid("px-composer")).not.toBeNull();
    expect(calls.some((c) => c.method === "GET" && /\/work\/plan$/.test(c.path) && c.search.includes("workflow_key=minor_feature"))).toBe(true);
    expect(calls.some((c) => c.search.includes("view=installed"))).toBe(false);
  });

  it("is held without workflow_run:start", async () => {
    const calls = engine({ over: installed });
    await openProject("&tab=runs", "viewer");
    const run = tid("px-runs-run")!;
    expect(run.getAttribute("aria-disabled")).toBe("true");
    await press(run);
    expect(tid("px-runs-run-menu")).toBeNull();
    expect(calls.some((c) => c.search.includes("view=installed"))).toBe(false);
  });
});

describe("P1-6 the empty Last good run card: Retry step", () => {
  const FAILED_ONLY = { runs: [FAILED], lastGood: null };

  it("retries the step the latest run stopped at, through the Workflows area's retry_step", async () => {
    const calls = engine({ ...FAILED_ONLY, over: (c) => (c.path === "/api/delivery-workflows" && c.method === "POST" ? { body: { ok: true } } : undefined) });
    await openProject("", "operator");
    expect(tid("px-ov-lastgood")!.getAttribute("data-state")).toBe("none");
    const retry = tid("px-ov-lastgood-retry")!;
    expect(retry.getAttribute("data-permission")).toBe("workflow_run:control");
    expect(retry.title).toBe("Run Test again");
    expect(retry.querySelector("svg")).not.toBeNull();
    await press(retry);
    const sent = posts(calls).find((c) => c.path === "/api/delivery-workflows");
    expect(sent!.body).toMatchObject({ action: "retry_step", project_id: P, run_id: "wfr_38", step_id: "test" });
  });

  it("is held without workflow_run:control, and absent while the first run is still going", async () => {
    const calls = engine(FAILED_ONLY);
    await openProject("", "viewer");
    const retry = tid("px-ov-lastgood-retry")!;
    expect(retry.getAttribute("aria-disabled")).toBe("true");
    await press(retry);
    expect(posts(calls).filter((c) => c.path === "/api/delivery-workflows")).toEqual([]);
    unmount();
    engine({ runs: [WAITING], lastGood: null });
    await openProject("", "operator");
    expect(tid("px-ov-lastgood")!.getAttribute("data-state")).toBe("first");
    expect(tid("px-ov-lastgood-retry")).toBeNull();
  });

  it("a retry the run does not offer now is disabled with the run's own reason", async () => {
    const stuck = { ...FAILED, actions: [{ key: "retry_step", label: "Retry", enabled: false, reason: "the step is still running", step_id: "test", title: "" }] };
    engine({ runs: [stuck], lastGood: null });
    await openProject("", "operator");
    const retry = tid("px-ov-lastgood-retry") as HTMLButtonElement;
    expect(retry.disabled).toBe(true);
    expect(retry.title).toBe("Not available: the step is still running");
  });
});

describe("P2s on the project page", () => {
  it("the header History chip opens Repo › Commits", async () => {
    engine();
    await openProject();
    const chip = tid("px-head-history")!;
    expect(new URLSearchParams(chip.getAttribute("href")!.split("?")[1]).get("rv")).toBe("commits");
    expect(chip.title).toContain("Repo › Commits");
    await press(chip);
    expect(params().get("tab")).toBe("repo");
    expect(params().get("rv")).toBe("commits");
  });

  it("the build drawer is build:<id>; an older cockpit:<id> link still opens it", async () => {
    engine();
    await openProject("&drawer=build:crun_43");
    expect(tid("px-drawer-cockpit")).not.toBeNull();
    expect(tid("cockpit-stub")!.getAttribute("data-run")).toBe("crun_43");
    unmount();
    engine();
    await openProject("&drawer=cockpit:crun_43");
    expect(tid("px-drawer-cockpit")).not.toBeNull();
  });

  it("the Runs workflow filter is wf (an old flow= link still filters); step stays on Runs", () => {
    expect(readRunsUrl("?tab=runs&wf=minor_feature").flow).toBe("minor_feature");
    expect(readRunsUrl("?tab=runs&flow=minor_feature").flow).toBe("minor_feature");
    expect(readRunsUrl("?tab=runs&wf=a&flow=b").flow).toBe("a");
    expect(RUNS_URL_KEYS).toEqual(expect.arrayContaining(["wf", "flow", "step"]));
    expect(leaveTabsUrl("overview")).toMatchObject({ wf: null, flow: null, step: null, run: null });
    expect(leaveTabsUrl("runs").step).toBeUndefined();
  });

  it("leaving Runs drops the open run's step from the address", async () => {
    engine();
    await openProject("&tab=runs&run=wfr_41&step=build");
    await press(tid("px-tab-overview") ?? $$("[role='tab']")[0]);
    expect(params().get("step")).toBeNull();
    expect(params().get("run")).toBeNull();
  });

  it("a sample's stand-in environment says sample; a real one does not", async () => {
    const env = (FX_DEPLOYMENTS as unknown as { environments: Record<string, unknown>[] }).environments[0];
    engine({ over: (c) => (c.method === "GET" && c.path === `/v1/projects/${P}/deployments`
      ? { body: { ...FX_DEPLOYMENTS, environments: [{ ...env, key: "production", label: "Production", sample: true }, { ...env, key: "staging" }] } } : undefined) });
    await openProject("&tab=deployments");
    const tag = tid("px-env-sample-production")!;
    expect(tag.textContent).toContain("sample");
    expect(tag.title).toContain("stand-in");
    expect(tid("px-env-sample-staging")).toBeNull();
  });
});
