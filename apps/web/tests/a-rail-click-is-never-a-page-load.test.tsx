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
import React, { act, useState, type ReactNode } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

const router = vi.hoisted(() => ({
  refresh: vi.fn(), replace: vi.fn(), push: vi.fn(), query: null as string | null,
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
const who = vi.hoisted(() => ({ me: null as null | { principal_id: string }, org: null as null | { epoch: number } }));
vi.mock("../components/identity/identity-provider", () => {
  const allowed = { allowed: true, reason: "", needsStepUp: false };
  return {
    IdentityProvider: ({ children }: { children: ReactNode }) => children,
    useIdentity: () => ({ me: who.me, org: who.org, check: () => allowed }),
    useCan: () => allowed,
  };
});

import ConsoleShell, { SOFT_FALLBACK_MS, softNavigationLanded } from "../app/ConsoleShell";
import { isInConsoleLink, isSoftLoadLink } from "../app/console-href";
import { areasToRender, loadedAreasCookie, loadedAreasCookieValue } from "../lib/area-loading";

let host: HTMLDivElement;
let root: Root;
let serverDelayMs: number;
let commitNavigations: boolean;
let assigned: string[];
const fixtureStatus = { apiReachable: true, budgetState: "green", deadletters: 0, pendingDecisions: 0 };

/** The page as Next renders it: a soft navigation commits the URL and the server's areas for it. */
function ServerBoundary() {
  const [state, setState] = useState(() => ({
    loaded: [...areasToRender({ requested: "overview", cookie: "", fullDocument: true })],
    project: "p1",
  }));
  const navigate = (href: string) => {
    if (!commitNavigations) return;  // Next leaves it uncommitted
    const deliver = () => {
      window.history.pushState(null, "", href);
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
    {state.loaded.map((area) => <section key={area} data-area={area}><span>{area} of {state.project}</span></section>)}
  </ConsoleShell>;
}

const activeArea = () => host.querySelector("[data-testid='console-area']")?.getAttribute("data-active");
const loading = () => host.querySelector("[data-testid='area-loading']");
const go = (area: string) => act(async () => {
  window.dispatchEvent(new CustomEvent("boss:navigate", { detail: area }));
});

beforeEach(() => {
  who.me = null; who.org = null;
  (globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
  vi.useFakeTimers();
  router.refresh.mockReset(); router.replace.mockReset(); router.push.mockReset();
  router.query = null;
  vi.spyOn(performance, "getEntriesByType").mockImplementation(
    ((type: string) => (type === "navigation" ? [{ requestStart: 0, responseEnd: 300 }] : [])) as unknown as typeof performance.getEntriesByType);
  serverDelayMs = 300;
  commitNavigations = true;
  assigned = [];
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
  // Long past the fallback: the navigation landed, so nothing reloads the document.
  await act(async () => vi.advanceTimersByTime(SOFT_FALLBACK_MS * 2));
  expect(assigned).toEqual([]);
  expect(router.refresh).not.toHaveBeenCalled();
  // The session cookie is not grown on this path: the server renders the asked-for area alone.
  expect(loadedAreasCookieValue(document.cookie)).toBe("");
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

it("falls back to the page load only when Next never commits the navigation", async () => {
  commitNavigations = false;
  await act(async () => root.render(<ServerBoundary />));
  await go("decisions");
  expect(router.push).toHaveBeenCalledTimes(1);
  await act(async () => vi.advanceTimersByTime(SOFT_FALLBACK_MS - 100));
  expect(assigned).toEqual([]);
  await act(async () => vi.advanceTimersByTime(200));
  expect(assigned).toHaveLength(1);
  expect(assigned[0]).toContain("area=decisions");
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
  await act(async () => vi.advanceTimersByTime(SOFT_FALLBACK_MS * 2));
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
  await act(async () => vi.advanceTimersByTime(SOFT_FALLBACK_MS * 2));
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
