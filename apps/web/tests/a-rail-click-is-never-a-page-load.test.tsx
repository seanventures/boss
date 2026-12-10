// @vitest-environment happy-dom
/**
 * A rail click is never a page load (console navigation perf, 2026-12-08).
 *
 * "test randomly moving to different screen it takes at least 5-6s to load". Measured on the
 * laptop install: an area not in the document was opened with `window.location.assign`, so every
 * rail click re-evaluated ~7.7 MB of JS, rebuilt the shell and started every client read from
 * nothing — and the new document held only that area, so the next click was a page load too
 * (p50 2.4 s, p95 5.8 s settled over 30 random moves).
 *
 * Now the shell asks Next for a SOFT navigation (router.push) and the server renders the area;
 * the document, the shell and every kept read stay. A navigation Next never commits still falls
 * back to the page load, bounded, rather than a dead click.
 *
 * Breaks if a rail click, a project switch in the rail or Back to an area reloads the document,
 * if an area already on screen costs a navigation at all, or if the fallback is lost.
 */
import React, { act, useEffect, useState, type ReactNode } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { resetSoftMoveForTests } from "../lib/soft-move";

const router = vi.hoisted(() => ({
  refresh: vi.fn(), replace: vi.fn(), push: vi.fn(), prefetch: vi.fn(), query: null as string | null,
}));
vi.mock("next/navigation", () => ({
  useRouter: () => router,
  useSearchParams: () => new URLSearchParams(router.query ?? window.location.search),
}));
vi.mock("../lib/use-agent-identities", () => ({ useLoadIdentities: () => undefined }));
vi.mock("../lib/agents-live", () => ({ useAttention: () => null }));
vi.mock("../app/agent-ui", () => ({
  // The dock's conversation, as far as these tests need it: whose project and thread it is about.
  AgentChat: ({ projectId, initialTaskId }: { projectId: string; initialTaskId?: string }) => (
    <div data-testid="dock-chat" data-project={projectId} data-task={initialTaskId ?? ""}>
      <textarea aria-label="Dock draft" />
    </div>
  ),
}));
vi.mock("../app/project-strip", () => ({ ProjectStrip: () => null }));
vi.mock("../app/agents/presence-pill", () => ({ PresencePill: () => null }));
vi.mock("../app/agents/converse-host", () => ({ ConverseHost: () => null }));
vi.mock("../components/identity/consent-sheet", () => ({ ConsentHost: () => null }));
vi.mock("../components/identity/account-menu", () => ({
  AccountMenu: () => null, IdentityBanners: () => null, signOut: vi.fn(),
}));
const who = vi.hoisted(() => ({ me: null as null | { principal_id: string }, org: null as null | { epoch: number },
                                deny: [] as string[] }));
vi.mock("../components/identity/identity-provider", () => {
  const allowed = { allowed: true, reason: "", needsStepUp: false };
  return {
    IdentityProvider: ({ children }: { children: ReactNode }) => children,
    useIdentity: () => ({ me: who.me, org: who.org,
      check: (permission: string) => (who.deny.includes(permission)
        ? { allowed: false, reason: "not yours", needsStepUp: false } : allowed) }),
    useCan: () => allowed,
  };
});

import ConsoleShell, { RAIL_PREFETCH_DWELL_MS, SOFT_SLOW_MS, SOFT_STUCK_MS, softNavigationLanded } from "../app/ConsoleShell";
import { SOFT_RELOAD_MS, SOFT_REPUSH_MS } from "../lib/soft-move";
import { KEPT_ALWAYS, KEPT_HEAVY, SERVER_FED_AREAS, cookieWith, parseLoadedAreas } from "../lib/area-loading";
import { isInConsoleLink, isSoftLoadLink } from "../app/console-href";
import { readComposeIntent } from "../app/url-intent";
import { addFeaturePatch } from "../lib/compose-links";
import { heldWrites } from "../lib/soft-move";
import { resetWarmForTests, warmStats } from "../lib/area-warm";
import { resetApiSlowForTests, watchWrites } from "../lib/px-cache";
import { accessForArea } from "../lib/identity/area-access";
import { areasToRender, loadedAreasCookie, loadedAreasCookieValue } from "../lib/area-loading";

let host: HTMLDivElement;
let root: Root;
let serverDelayMs: number;
let commitNavigations: boolean;
/** The next navigation answers for the CURRENT URL instead (Next discarded it for a restore). */
let answerWrongUrlOnce: boolean;
let assigned: string[];
const fixtureStatus = { apiReachable: true, budgetState: "green", deadletters: 0, pendingDecisions: 0 };

/** What each mounted area reads on mount (a stand-in for its panels' first reads). */
let reads: string[] = [];
function AreaReads({ area, project }: { area: string; project: string }) {
  useEffect(() => { reads.push(`${area}@${project}`); }, [area, project]);
  return null;
}

/** The Workflows area's one-shot reader, as delivery-workflows-ui runs it on mount: the real
 *  helpers (readComposeIntent, addFeaturePatch), the same two writes. */
function ComposeReader() {
  useEffect(() => {
    const intent = readComposeIntent(window.location.search);
    if (!intent.open) return;
    const next = new URLSearchParams(intent.nextSearch);
    next.delete("wfr");
    window.history.replaceState(null, "", `${window.location.pathname}${next.toString() ? `?${next}` : ""}`);
    if (intent.mode === "add") {
      const url = new URL(window.location.href);
      for (const [k, v] of Object.entries(addFeaturePatch({ projectId: "p1", app: intent.app }))) {
        if (v === null) url.searchParams.delete(k); else url.searchParams.set(k, v);
      }
      window.history.replaceState(null, "", `${url.pathname}${url.search}`);
      window.dispatchEvent(new PopStateEvent("popstate"));
    }
  }, []);
  return null;
}
/** Activity's first read, made as it mounts (its histogram). */
let activityGot: string[] = [];
function ActivityRead({ project }: { project: string }) {
  useEffect(() => {
    void fetch(`/api/activity/histogram?project_id=${project}`, { cache: "no-store" })
      .then((r) => r.text()).then((t) => { activityGot.push(t); });
  }, [project]);
  return null;
}
/** An area that writes its own param onto the URL as it mounts (a tab synced, a filter). */
function MountWrite({ param }: { param: string }) {
  useEffect(() => {
    window.history.replaceState(null, "", `${window.location.pathname}${window.location.search}&${param}`);
  }, [param]);
  return null;
}

/** The page as Next renders it: a soft navigation commits the URL and the server's areas for it. */
function ServerBoundary() {
  const [state, setState] = useState(() => ({
    loaded: [...areasToRender({ requested: "overview", cookie: "", fullDocument: true })],
    project: "p1",
  }));
  const navigate = (href: string) => {
    if (!commitNavigations) return;  // Next leaves it uncommitted
    if (answerWrongUrlOnce) {
      answerWrongUrlOnce = false;
      // The move was discarded: what arrives is a render of the URL the router is still on.
      window.setTimeout(() => {
        const sp = new URLSearchParams(window.location.search);
        setState({
          loaded: [...areasToRender({ requested: sp.get("area") ?? "overview",
                                      cookie: loadedAreasCookieValue(document.cookie), fullDocument: false })],
          project: sp.get("project_id") ?? "p1",
        });
      }, serverDelayMs);
      return;
    }
    const deliver = () => {
      // Next commits a navigation with its own history state (the router's markers).
      window.history.pushState({ __NA: true }, "", href);
      router.query = window.location.search;
      const sp = new URLSearchParams(window.location.search);
      setState({
        loaded: [...areasToRender({
          requested: sp.get("area") ?? "overview",
          cookie: loadedAreasCookieValue(document.cookie), fullDocument: false,
        })],
        project: sp.get("project_id") ?? "p1",
      });
    };
    if (serverDelayMs) window.setTimeout(deliver, serverDelayMs); else deliver();
  };
  router.push.mockImplementation(navigate);
  router.replace.mockImplementation(navigate);
  return <ConsoleShell initialArea="overview" loadedAreas={state.loaded}
    scope={{ project: state.project, projectId: state.project, actor: "fixture" }}
    status={fixtureStatus}>
    {state.loaded.map((area) => <section key={area} data-area={area}><AreaReads area={area} project={state.project} />
      {area === "delivery_workflows" ? <ComposeReader /> : null}
      {area === "activity" ? <ActivityRead project={state.project} /> : null}
      {area === "decisions" ? <MountWrite param="state=pending" /> : null}
      <span>{area} of {state.project}</span></section>)}
  </ConsoleShell>;
}

const activeArea = () => host.querySelector("[data-testid='console-area']")?.getAttribute("data-active");
const loading = () => host.querySelector("[data-testid='area-loading']");
const go = (area: string) => act(async () => {
  window.dispatchEvent(new CustomEvent("boss:navigate", { detail: area }));
});

beforeEach(() => {
  resetSoftMoveForTests();
  resetWarmForTests();
  activityGot = [];
  // No test here reaches a network: every read (and every warmed one) answers locally.
  vi.stubGlobal("fetch", vi.fn(async () => new Response("{}", { status: 200 })));
  watchWrites();
  resetApiSlowForTests();
  who.me = null; who.org = null; who.deny = [];
  (globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
  vi.useFakeTimers();
  router.refresh.mockReset(); router.replace.mockReset(); router.push.mockReset(); router.prefetch.mockReset();
  router.query = null;
  vi.spyOn(performance, "getEntriesByType").mockImplementation(
    ((type: string) => (type === "navigation" ? [{ requestStart: 0, responseEnd: 300 }] : [])) as unknown as typeof performance.getEntriesByType);
  serverDelayMs = 300;
  commitNavigations = true;
  answerWrongUrlOnce = false;
  assigned = [];
  reads = [];
  vi.spyOn(window.location, "assign").mockImplementation((u: string | URL) => { assigned.push(String(u)); });
  vi.spyOn(window.location, "replace").mockImplementation((u: string | URL) => { assigned.push(String(u)); });
  window.localStorage.clear();
  window.history.replaceState(null, "", "/?org=o1&project_id=p1&area=overview");
  document.cookie = loadedAreasCookie("");
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
  vi.clearAllTimers();
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it("opens an area not on the page with a soft navigation, never a document load", async () => {
  await act(async () => root.render(<ServerBoundary />));
  await go("decisions");
  expect(activeArea()).toBe("decisions");
  expect(loading()).not.toBeNull();                       // the press is acknowledged at once
  expect(router.push).toHaveBeenCalledTimes(1);
  const href = String(router.push.mock.calls[0][0]);
  expect(href).toContain("area=decisions");
  expect(href).toContain("org=o1");                       // keeps who you are
  await act(async () => vi.advanceTimersByTime(serverDelayMs));
  expect(loading()).toBeNull();
  expect(host.querySelector("[data-area='decisions']")).not.toBeNull();
  expect(window.location.search).toContain("area=decisions");
  // The navigation landed: nothing reloads the document, and no refresh is asked for it.
  await act(async () => vi.advanceTimersByTime(16_000));
  expect(assigned).toEqual([]);
  expect(router.refresh).not.toHaveBeenCalled();
  await act(async () => vi.advanceTimersByTime(SOFT_STUCK_MS * 2));
  expect(assigned).toEqual([]);
  // The areas on screen are kept (lib/area-loading.ts keptAreas): the one the document opened on
  // and the one that landed, so going back to either is a reveal.
  expect(parseLoadedAreas(loadedAreasCookieValue(document.cookie))).toEqual(["overview", "decisions"]);
});

it("asks once per area while the navigation is on its way", async () => {
  serverDelayMs = 2_000;
  await act(async () => root.render(<ServerBoundary />));
  await go("decisions");
  await act(async () => vi.advanceTimersByTime(1_500));   // the shell's retries tick meanwhile
  expect(router.push).toHaveBeenCalledTimes(1);
  await act(async () => vi.advanceTimersByTime(600));
  expect(loading()).toBeNull();
  expect(router.push).toHaveBeenCalledTimes(1);
  expect(assigned).toEqual([]);
});

it("an area already on the page is a reveal: no navigation, no server", async () => {
  await act(async () => root.render(<ServerBoundary />));
  await go("knowledge");                                  // client-fed: in every render
  expect(activeArea()).toBe("knowledge");
  expect(router.push).not.toHaveBeenCalled();
  expect(router.replace).not.toHaveBeenCalled();
  expect(assigned).toEqual([]);
});

it("a move Next never commits says it is slow, then loads the asked URL as a page, once", async () => {
  // The operator, after 3 of 30 moves never landed (release measurement, 2026-12-10): one page
  // load is better than a stuck screen.
  commitNavigations = false;
  await act(async () => root.render(<ServerBoundary />));
  await go("decisions");
  expect(router.push).toHaveBeenCalledTimes(1);
  const href = String(router.push.mock.calls[0][0]);
  await act(async () => vi.advanceTimersByTime(SOFT_SLOW_MS + 100));
  expect(host.querySelector("[data-testid='area-loading-slow']")).not.toBeNull();
  expect(assigned).toEqual([]);
  await act(async () => vi.advanceTimersByTime(SOFT_RELOAD_MS - SOFT_SLOW_MS));
  expect(assigned).toEqual([href]);                               // the asked-for URL, once
  await act(async () => vi.advanceTimersByTime(5 * 60_000));
  expect(assigned).toEqual([href]);
});

it("with a draft on screen a stuck move is never loaded as a page: Try again asks once more", async () => {
  commitNavigations = false;
  await act(async () => root.render(<ServerBoundary />));
  await go("decisions");
  const box = document.createElement("textarea");
  host.querySelector("main.bx-content")?.append(box);
  await act(async () => { box.value = "x"; box.dispatchEvent(new Event("input", { bubbles: true })); });
  await act(async () => vi.advanceTimersByTime(SOFT_STUCK_MS + 1_000));
  expect(host.querySelector("[data-testid='area-loading-stuck']")).not.toBeNull();
  expect(assigned).toEqual([]);
  commitNavigations = true;
  await act(async () => { host.querySelector<HTMLElement>("[data-testid='area-loading-retry']")!.click(); });
  expect(String(router.push.mock.calls.at(-1)![0])).toContain("area=decisions");
  await act(async () => vi.advanceTimersByTime(serverDelayMs));
  expect(loading()).toBeNull();
  expect(host.querySelector("[data-area='decisions']")).not.toBeNull();
  expect(assigned).toEqual([]);
});

it.each([
  // The re-walk's three: a commit opened from another area, the Code tab from a project switch,
  // Blame reached on a busy host — router moves that took longer than the old 8 s fallback.
  ["a commit, opened from Approvals", "/?project_id=p1&area=project&tab=repo&rv=compare&sha=b1b5cc8", 10_000],
  ["the Code tab, in another project", "/?project_id=p2&area=project&tab=repo&rv=code", 15_000],
  // (A move still not landed at SOFT_RELOAD_MS is loaded as a page: the test above.)
  ["Blame, in another project", "/?project_id=p2&area=project&tab=repo&rv=blame&path=web%2Fpackage.json", SOFT_RELOAD_MS - 1_000],
])("a slow move (%s) keeps going under the loading bar and lands; nothing reloads", async (_what, href, ms) => {
  await act(async () => root.render(<ServerBoundary />));
  await go("decisions");
  await act(async () => vi.advanceTimersByTime(serverDelayMs));
  serverDelayMs = ms;
  const link = document.createElement("a");
  link.setAttribute("href", href);
  link.setAttribute("data-console-load", "");
  host.append(link);
  await act(async () => { link.click(); });
  await act(async () => vi.advanceTimersByTime(ms - 100));
  expect(assigned).toEqual([]);
  expect(loading()).not.toBeNull();                               // progress while it works
  await act(async () => vi.advanceTimersByTime(200));
  expect(loading()).toBeNull();
  expect(window.location.search).toContain(href.split("?")[1].split("&").pop()!);
  await act(async () => vi.advanceTimersByTime(SOFT_STUCK_MS * 2));
  expect(assigned).toEqual([]);
});

it("a project switch renders and reads only the visible area, however many the session kept", async () => {
  document.cookie = loadedAreasCookie("decisions,activity,setup");
  await act(async () => root.render(<ServerBoundary />));
  await go("decisions");                                          // the kept areas mount beside it
  await act(async () => vi.advanceTimersByTime(serverDelayMs));
  expect(reads.filter((r) => r !== "knowledge@p1")).toEqual(
    expect.arrayContaining(["decisions@p1", "activity@p1", "setup@p1"]));
  reads = [];
  const link = document.createElement("a");
  link.setAttribute("href", "/?project_id=p2&area=project");
  link.setAttribute("data-console-load", "");
  host.append(link);
  await act(async () => { link.click(); });
  await act(async () => vi.advanceTimersByTime(serverDelayMs));
  // The visible area only (the client-fed Knowledge Graph reads nothing until it is opened).
  expect(reads.filter((r) => !r.startsWith("knowledge@"))).toEqual(["project@p2"]);
  // Nothing of the old project's kept areas: only the area that landed is kept now.
  expect(loadedAreasCookieValue(document.cookie)).toBe("project");
});

it("the session keeps areas by what they cost, and the server renders exactly those", () => {
  let cookie = "";
  for (const a of ["overview", "decisions", "activity", "setup", "skills", "budget", "infra", "observability",
                   "org", "workforce"]) {
    cookie = cookieWith(cookie, a);
    const kept = parseLoadedAreas(cookie);
    // At most two areas that read on the server beyond the newest two; light ones freely.
    expect(kept.filter((k) => SERVER_FED_AREAS.includes(k)).length).toBeLessThanOrEqual(KEPT_ALWAYS + KEPT_HEAVY);
    // What the client wrote is what the server renders (besides the asked-for area).
    expect([...areasToRender({ requested: "projects", cookie, fullDocument: false })])
      .toEqual(["projects", ...kept, "knowledge"]);
  }
  expect(parseLoadedAreas(cookie)).toEqual(
    ["activity", "setup", "budget", "infra", "observability", "org", "workforce"]);
});

it("switching project in the rail is a soft navigation, and no area keeps the old project", async () => {
  await act(async () => root.render(<ServerBoundary />));
  const link = document.createElement("a");
  link.setAttribute("href", "/?project_id=p2&area=project");
  link.setAttribute("data-console-load", "");
  host.append(link);
  await act(async () => { link.click(); });
  expect(router.push).toHaveBeenCalledTimes(1);
  const href = String(router.push.mock.calls[0][0]);
  expect(href).toContain("project_id=p2");
  expect(href).toContain("org=o1");
  expect(loading()).not.toBeNull();
  await act(async () => vi.advanceTimersByTime(serverDelayMs));
  expect(loading()).toBeNull();
  expect(host.querySelector("[data-area='project']")?.textContent).toBe("project of p2");
  await act(async () => vi.advanceTimersByTime(SOFT_STUCK_MS * 2));
  expect(assigned).toEqual([]);
});

it("which links go soft, and when a navigation has landed", () => {
  const opts = { pathname: "/", currentPathname: "/", knownAreas: ["project", "overview"],
                 currentSearch: "?project_id=p1&area=overview" };
  // another project: not a reveal, but a soft load
  expect(isInConsoleLink("/?project_id=p2&area=project", opts)).toBe(false);
  expect(isSoftLoadLink("/?project_id=p2&area=project", opts)).toBe(true);
  // never a new tab, another route, an unknown area or an absolute URL
  expect(isSoftLoadLink("/?project_id=p2&area=project", { ...opts, target: "_blank" })).toBe(false);
  expect(isSoftLoadLink("/?area=project", { ...opts, pathname: "/identity" })).toBe(false);
  expect(isSoftLoadLink("/?area=nowhere", opts)).toBe(false);
  expect(isSoftLoadLink("https://github.com/acme/x/pull/1", opts)).toBe(false);
  expect(softNavigationLanded("/?org=o&area=decisions", "/", "area=decisions&org=o")).toBe(true);
  expect(softNavigationLanded("/?project_id=p2&area=project", "/", "project_id=p1&area=project")).toBe(false);
});

it("a soft move that landed is never reloaded when the area then writes its own params", async () => {
  await act(async () => root.render(<ServerBoundary />));
  await go("decisions");
  await act(async () => vi.advanceTimersByTime(serverDelayMs));
  expect(loading()).toBeNull();
  // The area, on mount, writes its own state into the URL (a tab, an open run, a filter).
  await act(async () => {
    window.history.replaceState(null, "", `${window.location.pathname}${window.location.search}&tab=pending&run=wfr_9`);
  });
  await act(async () => vi.advanceTimersByTime(SOFT_STUCK_MS * 2));
  expect(assigned).toEqual([]);
  expect(window.location.search).toContain("run=wfr_9");
});

it("a project switch closes the dock: nothing of A's conversation is on screen or sent for B", async () => {
  window.history.replaceState(null, "", "/?org=o1&project_id=p1&area=overview&agent=wfr_a1");
  await act(async () => root.render(<ServerBoundary />));
  const chat = () => host.querySelector<HTMLElement>("[data-testid='dock-chat']");
  expect(chat()?.dataset.project).toBe("p1");
  expect(chat()?.dataset.task).toBe("wfr_a1");
  const link = document.createElement("a");
  // A link that keeps the rest of the query (consoleHref does), the dock's run among it.
  link.setAttribute("href", "/?project_id=p2&area=project&agent=wfr_a1");
  link.setAttribute("data-console-load", "");
  host.append(link);
  await act(async () => { link.click(); });
  await act(async () => vi.advanceTimersByTime(serverDelayMs));
  expect(host.querySelector("[data-area='project']")?.textContent).toBe("project of p2");
  // Closed, not carried: no conversation about A's run is left to send with B's id.
  expect(chat()).toBeNull();
  expect(new URLSearchParams(window.location.search).get("agent")).toBeNull();
});

it("a draft typed in the dock is never carried into another project by a soft switch", async () => {
  window.history.replaceState(null, "", "/?org=o1&project_id=p1&area=overview&agent=wfr_a1");
  await act(async () => root.render(<ServerBoundary />));
  const draft = host.querySelector<HTMLTextAreaElement>("[aria-label='Dock draft']")!;
  await act(async () => {
    draft.value = "Half a question about A";
    draft.dispatchEvent(new Event("input", { bubbles: true }));
  });
  const link = document.createElement("a");
  link.setAttribute("href", "/?project_id=p2&area=project");
  link.setAttribute("data-console-load", "");
  host.append(link);
  let leftToBrowser = false;
  const after = (e: Event) => { leftToBrowser = !e.defaultPrevented; e.preventDefault(); };
  document.addEventListener("click", after);
  await act(async () => { link.click(); });
  document.removeEventListener("click", after);
  // Left to the browser, as before soft loads: never a soft switch that keeps A's thread open.
  expect(leftToBrowser).toBe(true);
  expect(router.push).not.toHaveBeenCalled();
  expect(host.querySelector<HTMLElement>("[data-testid='dock-chat']")?.dataset.project).toBe("p1");
});

it("a new role in the same document re-renders from the server, so no cached area keeps the old gating", async () => {
  who.me = { principal_id: "prn_a", display_name: "Ann Operator", avatar_seed: "a", email: "ann@example.test" } as never; who.org = { epoch: 3 };
  await act(async () => root.render(<ServerBoundary />));
  expect(router.refresh).not.toHaveBeenCalled();
  who.org = { epoch: 4 };                                   // a role taken away (the epoch moves)
  await act(async () => root.render(<ServerBoundary />));
  expect(router.refresh).toHaveBeenCalledTimes(1);
});

it("a reveal supersedes a slow move: the loading bar and its buttons never point at the area left behind", async () => {
  commitNavigations = false;
  await act(async () => root.render(<ServerBoundary />));
  await go("decisions");                                          // never commits
  expect(loading()).not.toBeNull();
  await go("knowledge");                                          // in the document: a reveal
  expect(activeArea()).toBe("knowledge");
  expect(loading()).toBeNull();
  await act(async () => vi.advanceTimersByTime(SOFT_STUCK_MS + 1000));
  expect(host.querySelector("[data-testid='area-loading-stuck']")).toBeNull();
  expect(assigned).toEqual([]);
});

// ── A SOFT MOVE ALWAYS LANDS (release measurement, 2026-12-10: 3 of 30 moves never did) ─────

it("an area the kept-areas rule let go is opened with a navigation, and lands", async () => {
  document.cookie = loadedAreasCookie("decisions,org,workforce,ops");
  await act(async () => root.render(<ServerBoundary />));
  await go("activity");
  await act(async () => vi.advanceTimersByTime(serverDelayMs));
  // decisions was let go (two heavy areas besides the newest two, within the budget).
  expect(host.querySelector("[data-area='decisions']")).toBeNull();
  router.push.mockClear();
  await go("decisions");
  expect(router.push).toHaveBeenCalledTimes(1);                  // asked, never taken as a reveal
  expect(String(router.push.mock.calls[0][0])).toContain("area=decisions");
  await act(async () => vi.advanceTimersByTime(serverDelayMs));
  expect(loading()).toBeNull();
  expect(activeArea()).toBe("decisions");
  expect(host.querySelector("[data-area='decisions']")).not.toBeNull();
  expect(window.location.search).toContain("area=decisions");
  expect(assigned).toEqual([]);
});

it("pressing the area again while its move is stuck pushes the ASKED URL again, and lands", async () => {
  commitNavigations = false;                                    // Next drops the first one
  await act(async () => root.render(<ServerBoundary />));
  await go("decisions");
  await act(async () => vi.advanceTimersByTime(3_000));
  commitNavigations = true;
  await go("decisions");
  expect(router.push).toHaveBeenCalledTimes(2);
  expect(router.push.mock.calls.map((c) => String(c[0])).every((h) => h.includes("area=decisions"))).toBe(true);
  expect(router.refresh).not.toHaveBeenCalled();                // never a re-read of the current URL
  await act(async () => vi.advanceTimersByTime(serverDelayMs));
  expect(loading()).toBeNull();
  expect(window.location.search).toContain("area=decisions");
  expect(assigned).toEqual([]);
});

it("an answer for the wrong URL is noticed and the asked URL is pushed again, and lands", async () => {
  answerWrongUrlOnce = true;
  await act(async () => root.render(<ServerBoundary />));
  await go("decisions");
  expect(router.push).toHaveBeenCalledTimes(1);
  await act(async () => vi.advanceTimersByTime(serverDelayMs));   // the overview's render arrives
  expect(router.push).toHaveBeenCalledTimes(2);                    // seen at once, asked again
  expect(String(router.push.mock.calls[1][0])).toBe(String(router.push.mock.calls[0][0]));
  await act(async () => vi.advanceTimersByTime(serverDelayMs));
  expect(loading()).toBeNull();
  expect(activeArea()).toBe("decisions");
  expect(window.location.search).toContain("area=decisions");
  expect(assigned).toEqual([]);
});

it("a page writing the URL while a move is in flight does not throw the move away", async () => {
  serverDelayMs = 2_000;
  await act(async () => root.render(<ServerBoundary />));
  await go("decisions");
  // The area being left syncs its tab to the URL (delivery-workflows-ui does, on popstate).
  await act(async () => {
    window.history.replaceState(null, "", `${window.location.pathname}${window.location.search}&tab=runs`);
  });
  expect(window.location.search).not.toContain("tab=runs");       // held back: it would discard the move
  await act(async () => vi.advanceTimersByTime(serverDelayMs));
  expect(loading()).toBeNull();
  expect(window.location.search).toContain("area=decisions");
  // Once landed, pages write the URL as before.
  await act(async () => {
    window.history.replaceState(null, "", `${window.location.pathname}${window.location.search}&state=pending`);
  });
  expect(window.location.search).toContain("state=pending");
});

it("a rail item pointed at for a moment, or focused, is prefetched; a sweep or a kept area is not", async () => {
  await act(async () => root.render(<ServerBoundary />));
  const item = (id: string) => host.querySelector<HTMLElement>(`nav [data-area-nav='${id}']`)!;
  const over = (el: HTMLElement) => el.dispatchEvent(new PointerEvent("pointerover", { bubbles: true }));
  const out = (el: HTMLElement) => el.dispatchEvent(new PointerEvent("pointerout", { bubbles: true, relatedTarget: host }));
  expect(item("decisions")).not.toBeNull();
  // A sweep across the rail asks for nothing.
  await act(async () => { over(item("decisions")); });
  await act(async () => vi.advanceTimersByTime(RAIL_PREFETCH_DWELL_MS / 2));
  await act(async () => { out(item("decisions")); });
  await act(async () => vi.advanceTimersByTime(RAIL_PREFETCH_DWELL_MS * 2));
  expect(router.prefetch).not.toHaveBeenCalled();
  // Resting on it fetches its page ahead of the press, once.
  await act(async () => { over(item("decisions")); });
  await act(async () => vi.advanceTimersByTime(RAIL_PREFETCH_DWELL_MS + 10));
  expect(router.prefetch).toHaveBeenCalledTimes(1);
  expect(String(router.prefetch.mock.calls[0][0])).toContain("area=decisions");
  expect(router.prefetch.mock.calls[0][1]).toEqual({ kind: "full" });
  await act(async () => { out(item("decisions")); over(item("decisions")); });
  await act(async () => vi.advanceTimersByTime(RAIL_PREFETCH_DWELL_MS + 10));
  expect(router.prefetch).toHaveBeenCalledTimes(1);
  // Keyboard focus asks at once; an area already on the page is a reveal and asks nothing.
  await act(async () => { item("activity").focus(); });
  expect(router.prefetch).toHaveBeenCalledTimes(2);
  await act(async () => { item("knowledge")?.focus(); });
  expect(router.prefetch).toHaveBeenCalledTimes(2);
  // The press after a prefetch is the same soft navigation (Next answers it from its cache).
  await go("decisions");
  expect(String(router.push.mock.calls[0][0])).toBe(String(router.prefetch.mock.calls[0][0]));
});

it("the arriving area's own URL writes, made as it mounts in the landing commit, are applied", async () => {
  await act(async () => root.render(<ServerBoundary />));
  await go("decisions");
  await act(async () => vi.advanceTimersByTime(serverDelayMs));
  expect(loading()).toBeNull();
  const q = new URLSearchParams(window.location.search);
  expect(q.get("area")).toBe("decisions");
  expect(q.get("state")).toBe("pending");                       // its mount write went through
  expect(heldWrites()).toBe(0);
});

it("a soft arrival with compose=add switches to Project › New work and consumes compose", async () => {
  await act(async () => root.render(<ServerBoundary />));
  const link = document.createElement("a");
  link.setAttribute("href", "/?project_id=p1&area=delivery_workflows&compose=add&app=web");
  link.setAttribute("data-console-load", "");
  host.append(link);
  await act(async () => { link.click(); });
  await act(async () => vi.advanceTimersByTime(serverDelayMs));
  await act(async () => vi.advanceTimersByTime(serverDelayMs));
  const q = new URLSearchParams(window.location.search);
  expect(q.get("area")).toBe("project");
  expect(q.get("tab")).toBe("work");
  expect(q.get("compose")).toBe("1");                           // New work's own, not the command
  expect(q.get("app")).toBe("web");
  expect(heldWrites()).toBe(0);
  // A later popstate (every reveal dispatches one) cannot re-open the composer.
  expect(readComposeIntent(window.location.search).open).toBe(false);
});

it("never prefetches an area this person cannot open", async () => {
  const access = accessForArea("decisions");
  expect("permission" in access).toBe(true);
  who.deny = ["permission" in access ? access.permission : ""];
  await act(async () => root.render(<ServerBoundary />));
  const nav = host.querySelector("nav")!;
  const item = document.createElement("button");
  item.setAttribute("data-area-nav", "decisions");
  nav.append(item);
  await act(async () => { item.focus(); });
  expect(router.prefetch).not.toHaveBeenCalled();
  item.setAttribute("data-area-nav", "activity");
  await act(async () => { item.blur(); item.focus(); });
  expect(router.prefetch).toHaveBeenCalledTimes(1);
});

it("an area's reads start with the press: the area, mounting, gets them without asking again", async () => {
  const sent: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (url: RequestInfo | URL) => {
    sent.push(String(url));
    return new Response(`histogram of ${new URL(String(url), "http://x").searchParams.get("project_id")}`);
  }));
  watchWrites();
  try {
    await act(async () => root.render(<ServerBoundary />));
    await go("activity");                                         // first visit: its read is learned
    await act(async () => vi.advanceTimersByTime(serverDelayMs));
    const histograms = () => sent.filter((u) => u.startsWith("/api/activity/histogram"));
    expect(histograms()).toEqual(["/api/activity/histogram?project_id=p1"]);
    // Another project's Activity: its read is asked AT THE PRESS, before the render arrives.
    const link = document.createElement("a");
    link.setAttribute("href", "/?project_id=p2&area=activity");
    link.setAttribute("data-console-load", "");
    host.append(link);
    await act(async () => { link.click(); });
    expect(histograms()).toEqual(["/api/activity/histogram?project_id=p1", "/api/activity/histogram?project_id=p2"]);
    await act(async () => vi.advanceTimersByTime(serverDelayMs));
    await act(async () => { await Promise.resolve(); });
    // The area mounted and read: answered by the press's request, none sent again.
    expect(histograms().filter((u) => u.endsWith("p2"))).toHaveLength(1);
    expect(activityGot).toContain("histogram of p2");
    expect(warmStats().served).toBeGreaterThanOrEqual(1);
  } finally {
    vi.unstubAllGlobals();
  }
});

it("each move's timeline is kept for the measurement harness: pressed, answered, landed", async () => {
  (window as unknown as { __bossMoves?: unknown[] }).__bossMoves = [];
  serverDelayMs = 700;
  await act(async () => root.render(<ServerBoundary />));
  await go("decisions");
  await act(async () => vi.advanceTimersByTime(serverDelayMs));
  const moves = (window as unknown as { __bossMoves: { href: string; answered: number | null; landed: number }[] }).__bossMoves;
  expect(moves).toHaveLength(1);
  expect(moves[0].href).toContain("area=decisions");
  expect(moves[0].answered).toBe(700);
  expect(moves[0].landed).toBe(700);
});

it("while the server is answering (a stall), a move is never re-pushed or loaded as a page: it says so", async () => {
  // #519 measured: both page loads fired at 20 s mid-stall, the new page waiting on the same API.
  commitNavigations = false;
  let release: (r: Response) => void = () => {};
  vi.stubGlobal("fetch", vi.fn((u: RequestInfo | URL, init?: RequestInit) => {
    const h = new Headers(init?.headers);
    if (h.get("rsc")) return new Promise<Response>((r) => { release = r; });   // the stalled answer
    return Promise.resolve(new Response("{}"));
  }));
  watchWrites();
  await act(async () => root.render(<ServerBoundary />));
  // (After the render: the page double sets its own push on every render.)
  router.push.mockImplementation((href: string) => { void fetch(`${href}&_rsc=1`, { headers: { rsc: "1" } }); });
  await go("decisions");
  await act(async () => vi.advanceTimersByTime(SOFT_SLOW_MS + 100));
  expect(host.querySelector("[data-testid='area-loading-slow']")).not.toBeNull();   // "Still working…", Try again
  await act(async () => vi.advanceTimersByTime(3 * SOFT_RELOAD_MS));
  expect(router.push).toHaveBeenCalledTimes(1);                                    // never re-pushed
  expect(assigned).toEqual([]);                                                    // never a page load
  release(new Response("", { status: 200 }));
});

it("a move whose request is gone is re-pushed first, and loaded as a page only after that fails too", async () => {
  commitNavigations = false;                                                       // nothing ever answers
  await act(async () => root.render(<ServerBoundary />));
  await go("decisions");
  const href = String(router.push.mock.calls[0][0]);
  await act(async () => vi.advanceTimersByTime(SOFT_REPUSH_MS + 100));
  expect(router.push).toHaveBeenCalledTimes(2);                                    // re-pushed
  expect(String(router.push.mock.calls[1][0])).toBe(href);
  expect(assigned).toEqual([]);
  await act(async () => vi.advanceTimersByTime(SOFT_RELOAD_MS));
  expect(assigned).toEqual([href]);                                                // then, once
});
