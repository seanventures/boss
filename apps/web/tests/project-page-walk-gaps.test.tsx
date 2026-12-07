// @vitest-environment happy-dom
/**
 * THE PROJECT PAGE, AS AN INDEPENDENT WALK FOUND IT (2026-12-07, GAPS.md P-1 … P-15, D-1), each
 * fixed as a class and held here:
 *
 *   P-1   Change lists REAL apps only (the engine's app_choices) and never sends the person to
 *         "the app's own page": one app → no picker, Start open; several → the picker asks here.
 *   P-4   the composer is "Change <app> onto <branch>", Picked for you folds into one line, and
 *         Who does what shows each step's agent before Start — swappable, sent as step_agents.
 *   P-5   the Last good run says the run's own title, each step's agent, its tests and its code.
 *   P-6   a run that stopped moving is Stalled on Runs too (one status, one source).
 *   P-7   the build chip says the build's own word (Blocked), and the drawer's Change it opens
 *         the composer here; every cockpit action has its icon.
 *   P-8   the chip never says "No build yet" before the work list is read, and says when.
 *   P-9   a run's stop reason is one quiet sentence with ids shortened; More shows the rest.
 *   P-10  Runs has a column header and a footer total.
 *   P-11  Runs search follows as you type; its filters never ride to another tab or area.
 *   P-12  Latest activity is a timeline with each title whole.
 *   P-13  a link that names a project and no area opens the project.
 *   D-1   a designed workflow that isn't here is a styled empty state with the ways on.
 */
import React, { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ refresh: vi.fn(), push: vi.fn(), replace: vi.fn() }),
  useSearchParams: () => new URLSearchParams(window.location.search),
  usePathname: () => "/",
}));

import { ProjectPage } from "../app/projects/project-page";
import { WhoDoesWhat } from "../app/projects/new-work";
import { buildChipWords, buildWord, latestBuild, testsWords } from "../app/projects/run-cards";
import { RUNS_URL_KEYS, leaveRunsUrl, runsFoot, SEARCH_PAUSE_MS } from "../app/projects/tab-runs";
import { activityWord } from "../app/projects/tab-overview";
import { DesignMissing } from "../app/workflows/design-review";
import { stopReasonParts } from "../app/workflows/stop-reason";
import { composerApp, pickedWords, parsePlanDetail, workBody } from "../lib/new-work";
import { RUN_BUCKETS, parseRuns, runName, type WorkItem } from "../lib/project-experience";
import { shownArea } from "../lib/shell-heading";
import { moveToArea } from "../app/url-intent";
import {
  FX_DEPLOYMENTS, FX_HEALTH, FX_KNOWLEDGE, FX_ONBOARDING, FX_OVERVIEW, FX_RUNS, FX_SETTINGS, FX_WORK, FX_WORK_PLAN,
} from "../lib/project-experience-fixtures";
import { mountAs, stubFetch, tid, unmount, type Call } from "./_helpers/multirepo-fixtures";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const P = "helpdesk-ai-demo";
const settle = async (n = 8) => { for (let i = 0; i < n; i++) await act(async () => { await new Promise((r) => setTimeout(r, 0)); }); };
const press = async (el: Element | null) => { if (!el) throw new Error("nothing to press"); await act(async () => { (el as HTMLElement).click(); }); await settle(); };
const type = async (el: Element | null, value: string) => {
  const proto = el instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
  await act(async () => {
    Object.getOwnPropertyDescriptor(proto, "value")!.set!.call(el, value);
    (el as HTMLElement).dispatchEvent(new Event("input", { bubbles: true }));
  });
  await settle();
};
const pick = async (el: Element | null, value: string) => {
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value")!.set!.call(el, value);
    (el as HTMLElement).dispatchEvent(new Event("change", { bubbles: true }));
  });
  await settle();
};

const HELM = { name: "Helm", role_key: "engineering_captain", avatar: {} };
const FERN = { name: "Fern", role_key: "frontend_engineer", avatar: {} };
const VERA = { name: "Vera", role_key: "adversarial_reviewer", avatar: {} };
const STEPS = [
  { id: "plan", label: "Plan", you: false, agent: HELM, swappable: false, why: "the workflow names this agent for the step" },
  { id: "build", label: "Build", you: false, agent: FERN, swappable: true, why: "the step's usual agent; you can change it" },
  { id: "deploy", label: "Deploy", you: true, approve: "the deploy", swappable: false },
];
const FIVE = ["Order Board", "Lead Inbox", "Ticket Desk", "Wiki", "Chat"].map((app, i) => ({ run_id: `crun_app${i}`, app }));

function engine(plan: (search: URLSearchParams) => Record<string, unknown>) {
  return stubFetch((c: Call) => {
    if (c.method === "GET" && c.path === `/v1/projects/${P}/work/plan`) {
      const q = new URLSearchParams(c.search);
      return { body: { ...FX_WORK_PLAN, steps: STEPS, crew: [HELM, FERN, VERA], kind: q.get("kind"), ...plan(q) } };
    }
    if (c.method === "POST" && c.path === `/v1/projects/${P}/work/understand`) return { body: { status: "empty" } };
    if (c.method === "GET" && c.path === `/v1/projects/${P}/runs`) return { body: FX_RUNS };
    if (c.method !== "GET") return { body: { ok: true, run_id: "wfr_new" } };
    const m = c.path.match(/^\/v1\/projects\/([^/]+)\/(overview|work|knowledge|deployments|onboarding|settings|health|captain)$/);
    if (m) {
      const table: Record<string, unknown> = { overview: FX_OVERVIEW, work: FX_WORK, knowledge: FX_KNOWLEDGE, deployments: FX_DEPLOYMENTS,
                                                onboarding: { ...FX_ONBOARDING, state: "ready" }, settings: FX_SETTINGS, health: FX_HEALTH };
      return { body: table[m[2]] };
    }
    return undefined;
  });
}

async function openComposer() {
  window.history.replaceState(null, "", `/?org=org_1&project_id=${P}&area=project&tab=overview&compose=1`);
  await mountAs(<ProjectPage projectId={P} actor="ceo" orgId="org_1" />, "owner");
  await settle(12);
  expect(tid("px-composer")).not.toBeNull();
}
const start = () => tid("px-compose-start") as HTMLButtonElement;

beforeEach(() => { window.history.replaceState(null, "", "/"); try { window.localStorage.clear(); } catch { /* none */ } });
afterEach(() => { unmount(); vi.unstubAllGlobals(); });

// ── P-1 / P-4: Change ────────────────────────────────────────────────────────────────────────
describe("P-1: Change builds onto this project's real app, from this page", () => {
  it("one app: no picker, the title names it and its branch, Start opens once there are words", async () => {
    engine(() => ({ app_choices: [{ run_id: "crun_hd", app: "HelpDesk" }],
                    anchor: { run_id: "crun_hd", app: "HelpDesk", branch: "main", pr_number: 3, pr_url: null, pr_state: "merged", mode: "new_change" } }));
    await openComposer();
    expect(tid("px-nw-title")!.textContent).toBe("Change HelpDesk onto main");
    expect(tid("px-nw-app")).toBeNull();
    expect(tid("px-nw-new-app")).not.toBeNull();                // Create a new app stays one press away
    await type(tid("px-compose-text"), "Show the SLA countdown on each ticket");
    expect(start().disabled).toBe(false);
    expect(tid("px-nw-held")).toBeNull();
  });

  it("several apps, none picked: the picker asks HERE (amber), never 'open the app's own page'", async () => {
    const calls = engine((q) => (q.get("app")
      ? { app_choices: FIVE, anchor: { run_id: q.get("app"), app: "Lead Inbox", branch: "boss/code/crun_app1", pr_number: 4, pr_url: null, pr_state: "open", mode: "continue" } }
      : { app_choices: FIVE, anchor: null, anchor_error: "This project has 5 apps (Order Board, Lead Inbox, Ticket Desk and 2 more). Pick one under Application in New work, or pick Create a new app." }));
    await openComposer();
    await type(tid("px-compose-text"), "Add a dark mode");
    expect(tid("px-nw-app")!.hasAttribute("data-choose")).toBe(true);
    const held = tid("px-nw-held")!.textContent ?? "";
    expect(held).toContain("Pick the one this changes under Application");
    expect(held).not.toMatch(/own page/i);
    expect(tid("px-nw-anchor")!.textContent).toContain("Pick the app");
    expect(start().disabled).toBe(true);
    await pick(tid("px-nw-app-select"), "crun_app1");
    await settle(6);
    expect(calls.some((c) => c.path.endsWith("/work/plan") && new URLSearchParams(c.search).get("app") === "crun_app1")).toBe(true);
    expect(start().disabled).toBe(false);
  });

  it("composerApp: the one rule for the picker and the held words", () => {
    expect(composerApp({ appChoices: [{ runId: "a", app: "A" }], appPick: "", anchorError: "", anchor: null }))
      .toEqual({ picker: false, choose: false, held: "" });
    const many = composerApp({ appChoices: FIVE.map((c) => ({ runId: c.run_id, app: c.app })), appPick: "", anchorError: "5 apps", anchor: null });
    expect(many.picker && many.choose).toBe(true);
    expect(many.held).not.toMatch(/own page/i);
    expect(composerApp({ appChoices: [], appPick: "__new__", anchorError: "", anchor: null }).picker).toBe(true);
  });
});

describe("P-4: the composer reads like W4a", () => {
  it("Picked for you is one line, opened by Change; Who does what shows each step's agent before Start", async () => {
    engine(() => ({ app_choices: [], anchor: null }));
    await openComposer();
    expect(tid("px-nw-picked-line")!.textContent).toMatch(/Normal/);
    expect(tid("px-nw-defs-box")!.hasAttribute("hidden")).toBe(true);
    await press(tid("px-nw-picked-toggle"));
    expect(tid("px-nw-defs-box")!.hasAttribute("hidden")).toBe(false);
    const chips = [...document.querySelectorAll("[data-testid='px-nw-who-chip']")].map((c) => c.textContent);
    expect(chips).toEqual(["1PlanHelm", "2BuildFern", "3DeployYou"]);
    // A workflow-named step and a gate cannot be swapped; a soft default can.
    expect(tid("px-nw-who-swap-plan")).toBeNull();
    expect(tid("px-nw-who-swap-deploy")).toBeNull();
    expect(tid("px-nw-who-swap-build")).not.toBeNull();
  });

  it("a swapped step agent goes with Start as step_agents (never with Add to Next)", async () => {
    const calls = engine(() => ({ app_choices: [], anchor: null }));
    await openComposer();
    await type(tid("px-compose-text"), "Add CSV export");
    await press(tid("px-nw-who-swap-build"));
    const vera = [...tid("px-nw-who-menu-build")!.querySelectorAll("button")].find((b) => b.textContent?.includes("Vera"));
    await press(vera ?? null);
    expect([...document.querySelectorAll("[data-testid='px-nw-who-chip']")][1].textContent).toContain("Vera");
    await press(start());
    const sent = calls.find((c) => c.method === "POST" && c.path === `/v1/projects/${P}/work`);
    expect((sent?.body as Record<string, unknown>)?.step_agents).toEqual({ build: "adversarial_reviewer" });
  });

  it("WhoDoesWhat says why in each tooltip; pickedWords folds the picks", () => {
    const host = document.createElement("div"); document.body.appendChild(host);
    const root: Root = createRoot(host);
    act(() => { root.render(<WhoDoesWhat steps={STEPS as never} />); });
    const tips = [...host.querySelectorAll(".px-nw-who-btn")].map((b) => b.getAttribute("title") ?? "");
    expect(tips[0]).toContain("the workflow names this agent");
    expect(tips[2]).toContain("You approve the deploy");
    act(() => { root.unmount(); }); host.remove();
    expect(pickedWords({ workflow: "Minor Feature", priority: "Normal", profile: "Balanced", quality: "Standard", issue: "no issue" }))
      .toBe("Minor Feature · Normal · Balanced · Standard · no issue");
    expect(workBody("feature", "x", { brief: null, priority: "normal", notify: "", issue: { mode: "none" }, step_agents: { build: "qa" } }).step_agents).toEqual({ build: "qa" });
    expect(parsePlanDetail({ steps: STEPS, crew: [HELM] }).crew?.[0].name).toBe("Helm");
  });
});

// ── P-5 / P-6 / P-10 / P-11: the last good run and Runs ──────────────────────────────────────
describe("P-5: the last good run is the run's own, with its proof", () => {
  it("one name for one run; the lane carries each step's agent; tests and code chips", () => {
    expect(runName({ title: "Route new tickets to a queue", label: "Queue Routing for New Tickets" })).toBe("Route new tickets to a queue");
    expect(runName({ title: "", label: "Queue Routing" })).toBe("Queue Routing");
    const runs = parseRuns({ ...FX_RUNS, last_good: { ...FX_RUNS.last_good, code_sha: "011527a9f00d", tests: { passed: true, count: 42, state: "passed" },
      steps: [{ id: "plan", name: "Plan", state: "done", agent: HELM, how: "named" }, { id: "ship", name: "Deploy", state: "done", you: true, how: "person" }] } });
    expect(runs.last_good?.code_sha).toBe("011527a9f00d");
    expect(runs.last_good?.steps?.[0].agent?.name).toBe("Helm");
    expect(runs.last_good?.steps?.[1].you).toBe(true);
    expect(testsWords({ passed: true, count: 42, state: "passed" })).toBe("42 tests pass");
    expect(testsWords({ passed: false, count: null, state: "failed" })).toBe("Tests failing");
  });

  it("the card on the Overview shows the title, faces on the lane, tests and Code at sha", async () => {
    stubFetch((c) => {
      if (c.path === `/v1/projects/${P}/runs`) return { body: { ...FX_RUNS, last_good: { ...FX_RUNS.last_good, title: "Add SLA timers to tickets", label: "SLA Timers",
        code_sha: "011527a9f00d", tests: { passed: true, count: 42, state: "passed" },
        steps: [{ id: "plan", name: "Plan", state: "done", agent: HELM }, { id: "build", name: "Build", state: "done", agent: FERN }] } } };
      const m = c.path.match(/^\/v1\/projects\/([^/]+)\/(overview|work|knowledge|deployments|onboarding|settings|health)$/);
      if (m) return { body: ({ overview: FX_OVERVIEW, work: FX_WORK, knowledge: FX_KNOWLEDGE, deployments: FX_DEPLOYMENTS,
                               onboarding: { ...FX_ONBOARDING, state: "ready" }, settings: FX_SETTINGS, health: FX_HEALTH } as Record<string, unknown>)[m[2]] };
      return undefined;
    });
    window.history.replaceState(null, "", `/?org=org_1&project_id=${P}&area=project`);
    await mountAs(<ProjectPage projectId={P} actor="ceo" orgId="org_1" />, "owner");
    await settle(12);
    expect(tid("px-ov-lastgood")).not.toBeNull();
    expect(tid("px-ov-lastgood-title")!.textContent).toBe("Add SLA timers to tickets");
    expect(tid("px-ov-lastgood-tests")!.textContent).toContain("42 tests pass");
    expect(tid("px-ov-lastgood-sha")!.textContent).toContain("Code at 011527a");
    expect(tid("px-ov-lastgood-lane")!.querySelectorAll("[role='listitem'] svg, [role='listitem'] img, [role='listitem'] [class*='av']").length).toBeGreaterThan(0);
    expect(tid("px-ov-lastgood-open")!.querySelector("svg")).not.toBeNull();
  });
});

describe("P-6, P-10, P-11: Runs", () => {
  it("Stalled is its own bucket, parsed and counted, never Running", () => {
    expect(RUN_BUCKETS).toContain("stalled");
    expect(parseRuns({ ...FX_RUNS, counts: { ...FX_RUNS.counts, stalled: 3 } }).counts.stalled).toBe(3);
    expect(parseRuns({ items: [{ id: "wfr_1", label: "x", bucket: "stalled" }] }).items[0].bucket).toBe("stalled");
  });

  it("the footer totals the cost, and says when none is on record", () => {
    expect(runsFoot(6, 4.29)).toBe("6 runs · $4.29 in total");
    expect(runsFoot(1, 0)).toBe("1 run · no cost recorded yet");
    expect(runsFoot(0, 0)).toBe("0 runs");
  });

  it("the list has a column header; search follows as you type", async () => {
    engine(() => ({}));
    window.history.replaceState(null, "", `/?org=org_1&project_id=${P}&area=project&tab=runs`);
    await mountAs(<ProjectPage projectId={P} actor="ceo" orgId="org_1" />, "owner");
    await settle(12);
    expect(tid("px-runs")).not.toBeNull();
    expect(tid("px-runs-head")!.textContent).toBe("StatusRun · stepsAgents · started · took · cost");
    await type(tid("px-runs-search"), "bump");
    await act(async () => { await new Promise((r) => setTimeout(r, SEARCH_PAUSE_MS + 50)); });
    await settle();
    expect(new URLSearchParams(window.location.search).get("rq")).toBe("bump");
    // Leaving Runs drops its place; another area drops it too.
    await press(tid("px-tab-work"));
    expect(new URLSearchParams(window.location.search).get("rq")).toBeNull();
  });

  it("a tab and an area keep their own place", () => {
    expect(Object.keys(leaveRunsUrl()).sort()).toEqual([...RUNS_URL_KEYS].sort());
    expect(Object.fromEntries(moveToArea(new URLSearchParams("area=delivery_workflows&tab=library&org=o"), "workforce"))).toEqual({ area: "workforce", org: "o" });
  });
});

// ── P-7 / P-8: the build chip ─────────────────────────────────────────────────────────────────
describe("P-7, P-8: the build chip says what the build says", () => {
  const item = (over: Partial<WorkItem>) => ({ ...FX_WORK.items[0], ...over }) as unknown as WorkItem;
  it("a blocked build reads Blocked, as its cockpit does, and says when", () => {
    const w = item({ state: "failed", source: "build", status: "blocked", links: { ...FX_WORK.items[0].links, build: "?area=code_tasks&build=crun_b1" } as never });
    const b = latestBuild([w])!;
    expect(buildWord(b)).toBe("blocked");
    expect(buildChipWords(b)).toMatch(/^Build · blocked/);
  });
});

// ── P-9: the stop reason ──────────────────────────────────────────────────────────────────────
describe("P-9: a run's stop reason is one quiet sentence", () => {
  it("raw ids are shortened and the rest waits behind More", () => {
    const { lead, rest } = stopReasonParts("Stopped at Build: crun_ad50ce9f01e14534b230 failed its tests. It ran 3 times and gave up after the third attempt.");
    expect(lead).toBe("Stopped at Build: build ad50ce9f failed its tests.");
    expect(rest).toBe("It ran 3 times and gave up after the third attempt.");
    expect(stopReasonParts("Short.").rest).toBe("");
  });
});

// ── P-12: Latest activity ─────────────────────────────────────────────────────────────────────
describe("P-12: Latest activity says what happened", () => {
  it("a word per state, the same words Runs and Work use", () => {
    const base = FX_WORK.items[0] as unknown as WorkItem;
    expect(activityWord({ ...base, state: "stalled", resolved: null, replaced_by: null })).toBe("Stalled");
    expect(activityWord({ ...base, state: "done", status: "cancelled", resolved: null, replaced_by: null })).toBe("Stopped");
  });
});

// ── P-13: a project link ──────────────────────────────────────────────────────────────────────
describe("P-13: a link naming a project opens it", () => {
  it("no area + a project: the project page, never the last area used", () => {
    const known = ["overview", "project", "budget"];
    expect(shownArea({ routeMode: false, routeArea: null, requested: null, stored: "budget", projectId: "helpdesk", known, fallback: "overview" })).toBe("project");
    expect(shownArea({ routeMode: false, routeArea: null, requested: "budget", stored: "budget", projectId: "helpdesk", known, fallback: "overview" })).toBe("budget");
    expect(shownArea({ routeMode: false, routeArea: null, requested: null, stored: "budget", projectId: null, known, fallback: "overview" })).toBe("budget");
  });
});

// ── D-1: a design that isn't here ─────────────────────────────────────────────────────────────
describe("D-1: a designed workflow that isn't here", () => {
  it("is a styled empty state with its icon and the ways on; a fault offers Try again", () => {
    const host = document.createElement("div"); document.body.appendChild(host);
    const root: Root = createRoot(host);
    const back = vi.fn(); const retry = vi.fn();
    act(() => { root.render(<DesignMissing status={404} error="Design draft not found" onBack={back} onRetry={retry} />); });
    const box = host.querySelector("[data-testid='design-load-error']")!;
    expect(box.getAttribute("data-kind")).toBe("missing");
    expect(box.querySelector(".wd-missing-ico svg")).not.toBeNull();
    expect(box.textContent).toContain("This design isn't here");
    for (const id of ["design-back", "design-approvals"]) {
      const b = host.querySelector(`[data-testid='${id}']`)!;
      expect(b.className).toContain("wf-btn");
      expect(b.querySelector("svg")).not.toBeNull();
      expect(b.getAttribute("data-tip")).toBeTruthy();
    }
    expect(host.querySelector("[data-testid='design-retry']")).toBeNull();
    act(() => { (host.querySelector("[data-testid='design-back']") as HTMLElement).click(); });
    expect(back).toHaveBeenCalled();
    act(() => { root.render(<DesignMissing status={500} error="BOSS is restarting" onBack={back} onRetry={retry} />); });
    act(() => { (host.querySelector("[data-testid='design-retry']") as HTMLElement).click(); });
    expect(retry).toHaveBeenCalled();
    act(() => { root.unmount(); }); host.remove();
  });
});

// ── every control → its real route, its error path, and a reload ──────────────────────────────
describe("controls call their real routes and say what happened", () => {
  const ONE = { app_choices: [{ run_id: "crun_hd", app: "HelpDesk" }],
                anchor: { run_id: "crun_hd", app: "HelpDesk", branch: "main", pr_number: 3, pr_url: null, pr_state: "merged", mode: "new_change" } };

  it("Change › Start: POST /v1/projects/{id}/work builds onto the app, the composer closes and says it started", async () => {
    const calls = engine(() => ONE);
    await openComposer();
    await type(tid("px-compose-text"), "Show the SLA countdown");
    await press(start());
    const sent = calls.find((c) => c.method === "POST" && c.path === `/v1/projects/${P}/work`);
    expect(sent?.body).toMatchObject({ kind: "feature", text: "Show the SLA countdown", app: "crun_hd" });
    expect(tid("px-composer")).toBeNull();
    expect(tid("px-said")?.textContent ?? "").toMatch(/Started/);
  });

  it("Change › Start refused by the server: the composer stays open with the server's words, the draft kept", async () => {
    stubFetch((c: Call) => {
      if (c.method === "POST" && c.path === `/v1/projects/${P}/work`) return { status: 500, body: { error: "boom", message: "The start door is down" } };
      if (c.method === "GET" && c.path === `/v1/projects/${P}/work/plan`) return { body: { ...FX_WORK_PLAN, steps: STEPS, crew: [], ...ONE } };
      if (c.method === "POST") return { body: { status: "empty" } };
      const m = c.path.match(/^\/v1\/projects\/([^/]+)\/(overview|work|knowledge|deployments|onboarding|settings|health)$/);
      if (m) return { body: ({ overview: FX_OVERVIEW, work: FX_WORK, knowledge: FX_KNOWLEDGE, deployments: FX_DEPLOYMENTS,
                               onboarding: { ...FX_ONBOARDING, state: "ready" }, settings: FX_SETTINGS, health: FX_HEALTH } as Record<string, unknown>)[m[2]] };
      return undefined;
    });
    await openComposer();
    await type(tid("px-compose-text"), "Show the SLA countdown");
    await press(start());
    expect(tid("px-composer")).not.toBeNull();
    expect(tid("px-composer")!.textContent).toMatch(/start door is down|didn.t start/i);
    expect((tid("px-compose-text") as HTMLTextAreaElement).value).toBe("Show the SLA countdown");
    expect(start().disabled).toBe(false);
  });

  it("New app › Start: POST …/work with new_app, never an app", async () => {
    const calls = engine((q) => (q.get("new_app") ? { app_choices: ONE.app_choices, anchor: null } : ONE));
    await openComposer();
    await press(tid("px-nw-new-app"));
    expect(tid("px-nw-title")!.textContent).toBe("New app");
    await type(tid("px-compose-text"), "A wiki for the support team");
    await press(start());
    const sent = calls.find((c) => c.method === "POST" && c.path === `/v1/projects/${P}/work`);
    expect(sent?.body).toMatchObject({ new_app: true });
    expect((sent?.body as Record<string, unknown>).app).toBeUndefined();
  });

  it("a door that names a build (the drawer's Change it, `app=`) reads the plan for it and Start sends it", async () => {
    const calls = engine((q) => ({ app_choices: FIVE, anchor: q.get("app")
      ? { run_id: q.get("app"), app: "Lead Inbox", branch: "boss/code/crun_app1", pr_number: 4, pr_url: null, pr_state: "open", mode: "continue" } : null }));
    window.history.replaceState(null, "", `/?org=org_1&project_id=${P}&area=project&compose=1&app=crun_app1`);
    await mountAs(<ProjectPage projectId={P} actor="ceo" orgId="org_1" />, "owner");
    await settle(12);
    expect(calls.some((c) => c.path.endsWith("/work/plan") && new URLSearchParams(c.search).get("app") === "crun_app1")).toBe(true);
    expect(tid("px-nw-title")!.textContent).toBe("Change Lead Inbox onto boss/code/crun_app1");
    await type(tid("px-compose-text"), "Add dark mode");
    await press(start());
    expect(calls.find((c) => c.method === "POST" && c.path === `/v1/projects/${P}/work`)?.body).toMatchObject({ app: "crun_app1" });
  });

  it("Last good run › Open run: the run opens in Runs, and a reload of that link opens it again", async () => {
    engine(() => ({}));
    window.history.replaceState(null, "", `/?org=org_1&project_id=${P}&area=project`);
    await mountAs(<ProjectPage projectId={P} actor="ceo" orgId="org_1" />, "owner");
    await settle(12);
    await press(tid("px-ov-lastgood-open"));
    const q = new URLSearchParams(window.location.search);
    expect([q.get("tab"), q.get("run")]).toEqual(["runs", FX_RUNS.last_good.id]);
    expect(tid("px-run-view")).not.toBeNull();
    const link = window.location.search;
    unmount();                                   // a reload: a fresh page on the same link
    window.history.replaceState(null, "", `/${link}`);
    engine(() => ({}));
    await mountAs(<ProjectPage projectId={P} actor="ceo" orgId="org_1" />, "owner");
    await settle(12);
    expect(tid("px-run-view")).not.toBeNull();
  });

  it("Runs › Stalled and search ask GET …/runs with status and q; a reload keeps both", async () => {
    const calls = engine(() => ({}));
    window.history.replaceState(null, "", `/?org=org_1&project_id=${P}&area=project&tab=runs&status=stalled&rq=bump`);
    await mountAs(<ProjectPage projectId={P} actor="ceo" orgId="org_1" />, "owner");
    await settle(12);
    const asked = calls.filter((c) => c.path === `/v1/projects/${P}/runs`).map((c) => new URLSearchParams(c.search));
    expect(asked.some((p) => p.get("status") === "stalled" && p.get("q") === "bump")).toBe(true);
    expect((tid("px-runs-search") as HTMLInputElement).value).toBe("bump");
    expect(tid("px-runs-f-stalled")!.getAttribute("aria-pressed")).toBe("true");
  });

  it("Runs when the server fails: a Failed card whose Retry asks again", async () => {
    let n = 0;
    stubFetch((c: Call) => {
      if (c.path === `/v1/projects/${P}/runs`) { n += 1; return n === 1 ? { status: 500, body: { error: "boom", message: "down" } } : { body: FX_RUNS }; }
      const m = c.path.match(/^\/v1\/projects\/([^/]+)\/(overview|work|knowledge|deployments|onboarding|settings|health)$/);
      if (m) return { body: ({ overview: FX_OVERVIEW, work: FX_WORK, knowledge: FX_KNOWLEDGE, deployments: FX_DEPLOYMENTS,
                               onboarding: { ...FX_ONBOARDING, state: "ready" }, settings: FX_SETTINGS, health: FX_HEALTH } as Record<string, unknown>)[m[2]] };
      return undefined;
    });
    window.history.replaceState(null, "", `/?org=org_1&project_id=${P}&area=project&tab=runs`);
    await mountAs(<ProjectPage projectId={P} actor="ceo" orgId="org_1" />, "owner");
    await settle(12);
    expect(tid("px-runs-list")).toBeNull();
    const retry = [...document.querySelectorAll("[data-testid='px-runs'] button")].find((b) => /try again|retry/i.test(b.textContent ?? ""));
    await press(retry ?? null);
    await settle(8);
    expect(n).toBeGreaterThan(1);
    expect(tid("px-runs-list")).not.toBeNull();
  });

  it("Build chip: opens this build's cockpit in a drawer on the page (drawer=cockpit:<build>)", async () => {
    engine(() => ({}));
    window.history.replaceState(null, "", `/?org=org_1&project_id=${P}&area=project`);
    await mountAs(<ProjectPage projectId={P} actor="ceo" orgId="org_1" />, "owner");
    await settle(12);
    const chip = tid("px-head-build") ?? tid("px-ov-build");
    await press(chip);
    expect(new URLSearchParams(window.location.search).get("drawer")).toMatch(/^cockpit:crun_/);
  });
});
