// @vitest-environment happy-dom
/**
 * A SOFT MOVE RENDERS AND READS ONLY THE AREA ASKED FOR (1.4.1-pre: 11 of 13 moves over 2 s waited
 * on the server render, which read every feed of the asked area AND of every kept server-fed area,
 * and shipped them all).
 *
 * The page as page.tsx builds it now: each area's block in a <KeptArea>; the asked area drawn in
 * full (its feeds read); a kept area a placeholder (no feed read, nothing sent) that the browser
 * fills with what it holds (app/kept-area.tsx). Here:
 *
 *   * moving between kept areas reads only the asked one's feeds, and a kept area's panels keep
 *     their state (nothing mounts again);
 *   * a kept area this document never held is not on the page: opening it asks for it in full;
 *   * a kept server-fed area revealed after KEPT_FRESH_MS is drawn again behind it;
 *   * the bench: feeds read and bytes sent per move, before (every kept area in full) and after.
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

import ConsoleShell from "../app/ConsoleShell";
import { KeptArea, KEPT_FRESH_MS, resetKeptForTests } from "../app/kept-area";
import { AREA_WEIGHT_KB, CLIENT_FED_AREAS, SERVER_FED_AREAS, areasToRender, loadedAreasCookie,
         loadedAreasCookieValue } from "../lib/area-loading";
import { resetWarmForTests } from "../lib/area-warm";
import { watchWrites } from "../lib/px-cache";

let host: HTMLDivElement;
let root: Root;
let feedsRead: string[] = [];
let mounts: string[] = [];
let mode: "kept" | "all" = "kept";
let token = 0;
/** Whose page it is (page.tsx keptScopeOf): project, person, permission epoch. */
let whoScope = "p1~prn_ann~1";
let setPageState: ((f: (s: ReturnType<typeof serverRender>) => ReturnType<typeof serverRender>) => void) | null = null;
const status = { apiReachable: true, budgetState: "green", deadletters: 0, pendingDecisions: 0 };

/** A panel with state: a counter that survives only if it is never mounted again. */
function Panel({ area }: { area: string }) {
  const [n, setN] = useState(0);
  const [drawer, setDrawer] = useState(false);
  useEffect(() => { mounts.push(area); }, [area]);
  return <>
    <button type="button" data-testid={`count-${area}`} onClick={() => setN((v) => v + 1)}>{n}</button>
    <input data-testid={`composer-${area}`} aria-label="composer" />
    <button type="button" data-testid={`drawer-${area}`} onClick={() => setDrawer(true)}>open</button>
    {drawer ? <aside data-testid={`drawer-open-${area}`}>drawer</aside> : null}
    <div data-testid={`scroll-${area}`} style={{ height: 50, overflow: "auto" }}><div style={{ height: 500 }} /></div>
  </>;
}

const AREAS = ["overview", "decisions", "activity", "setup", "knowledge"];

/** The server: page.tsx's rule for this render. */
function serverRender(requested: string, fullDocument: boolean) {
  const loaded = areasToRender({ requested, cookie: loadedAreasCookieValue(document.cookie), fullDocument });
  const full = new Set<string>(mode === "all" ? [...loaded] : [requested, ...CLIENT_FED_AREAS]);
  for (const a of loaded) if (full.has(a)) feedsRead.push(a);           // what the render reads
  token += 1;
  return { loaded: [...loaded], rendered: [...loaded].filter((a) => full.has(a)), full, token: String(token) };
}

function Page() {
  const [state, setState] = useState(() => serverRender("overview", true));
  setPageState = setState;
  const navigate = (href: string) => {
    window.setTimeout(() => {
      window.history.pushState({ __NA: true }, "", href);
      router.query = window.location.search;
      setState(serverRender(new URLSearchParams(window.location.search).get("area") ?? "overview", false));
    }, 300);
  };
  router.push.mockImplementation(navigate);
  router.replace.mockImplementation(navigate);
  router.refresh.mockImplementation(() => navigate(`${window.location.pathname}${window.location.search}`));
  return <ConsoleShell initialArea="overview" loadedAreas={state.loaded} renderToken={state.token} keptScope={whoScope} renderedAreas={mode === "all" ? undefined : state.rendered}
    scope={{ project: "p1", projectId: "p1", actor: "fixture" }} status={status}>
    {AREAS.map((area, i) => (
      <KeptArea key={area} area={area} part={i} scope={whoScope}
                kept={state.loaded.includes(area) && !state.full.has(area)}>
        {state.loaded.includes(area) && state.full.has(area)
          ? <section data-area={area} data-rendered={state.token}><Panel area={area} /></section> : null}
      </KeptArea>
    ))}
  </ConsoleShell>;
}

const go = (area: string) => act(async () => { window.dispatchEvent(new CustomEvent("boss:navigate", { detail: area })); });
const counter = (area: string) => host.querySelector<HTMLButtonElement>(`[data-testid='count-${area}']`);

beforeEach(() => {
  resetSoftMoveForTests(); resetWarmForTests(); resetKeptForTests();
  (globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
  // performance too: a held block's age is read off the monotonic clock (app/kept-area.tsx).
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "setInterval", "clearInterval", "Date", "performance"] });
  vi.stubGlobal("fetch", vi.fn(async () => new Response("{}")));
  watchWrites();
  router.refresh.mockReset(); router.replace.mockReset(); router.push.mockReset(); router.prefetch.mockReset();
  router.query = null;
  vi.spyOn(performance, "getEntriesByType").mockImplementation(
    ((type: string) => (type === "navigation" ? [{ requestStart: 0, responseEnd: 300 }] : [])) as unknown as typeof performance.getEntriesByType);
  feedsRead = []; mounts = []; mode = "kept"; whoScope = "p1~prn_ann~1";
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
  vi.clearAllTimers(); vi.useRealTimers(); vi.restoreAllMocks(); vi.unstubAllGlobals();
});

async function walk(moves: string[]) {
  for (const a of moves) {
    await go(a);
    await act(async () => vi.advanceTimersByTime(400));
  }
}

it("a move reads only the asked area's feeds; kept areas keep their panels' state", async () => {
  await act(async () => root.render(<Page />));
  await walk(["decisions", "activity"]);
  // A count on Decisions' panel, then away and back: it is kept, never mounted again.
  await act(async () => { counter("decisions")!.click(); counter("decisions")!.click(); });
  feedsRead = []; mounts = [];
  await walk(["setup", "decisions", "activity"]);
  expect(feedsRead.filter((a) => a !== "knowledge")).toEqual(["setup"]);   // only the new area's
  expect(counter("decisions")!.textContent).toBe("2");
  expect(mounts.filter((a) => a !== "knowledge")).toEqual(["setup"]);
  expect(router.push).toHaveBeenCalledTimes(3);                            // decisions, activity, setup
});

it("a kept area this document does not hold is not on the page: opening it asks for it in full", async () => {
  document.cookie = loadedAreasCookie("overview,decisions");                // kept by an earlier document
  await act(async () => root.render(<Page />));
  await walk(["activity"]);                                                // a soft render: decisions kept, not held
  expect(host.querySelector("[data-area='decisions']")).toBeNull();
  router.push.mockClear(); feedsRead = [];
  await walk(["decisions"]);
  expect(router.push).toHaveBeenCalledTimes(1);                            // asked, not revealed empty
  expect(feedsRead.filter((a) => a !== "knowledge")).toEqual(["decisions"]);
  expect(host.querySelector("[data-area='decisions']")).not.toBeNull();
});

it("a kept server-fed area revealed after KEPT_FRESH_MS is drawn again, behind what is shown", async () => {
  await act(async () => root.render(<Page />));
  await walk(["decisions", "activity"]);
  await act(async () => vi.advanceTimersByTime(KEPT_FRESH_MS + 1));
  router.refresh.mockClear(); feedsRead = [];
  await go("decisions");                                                    // a reveal: shown at once
  expect(host.querySelector("[data-area='decisions']")).not.toBeNull();
  expect(router.refresh).toHaveBeenCalledTimes(1);                          // and drawn again behind it
  await act(async () => vi.advanceTimersByTime(400));
  expect(feedsRead.filter((a) => a !== "knowledge")).toContain("decisions");
  // A light kept area is never drawn again for freshness: its panels read for themselves.
  await act(async () => vi.advanceTimersByTime(KEPT_FRESH_MS + 1));
  router.refresh.mockClear();
  await go("activity");
  expect(router.refresh).not.toHaveBeenCalled();
});

it("the bench: what a move costs the server, before (every kept area in full) and after", async () => {
  const route = ["decisions", "overview", "activity", "decisions", "setup", "overview", "activity", "decisions"];
  const cost = async (m: "kept" | "all") => {
    mode = m;
    document.cookie = loadedAreasCookie("");
    await act(async () => root.render(<Page key={m} />));
    feedsRead = [];
    await walk(route);
    const reads = feedsRead.filter((a) => a !== "knowledge");
    return { reads: reads.length, kb: reads.reduce((n, a) => n + (AREA_WEIGHT_KB[a] ?? 0), 0),
             heavy: reads.filter((a) => SERVER_FED_AREAS.includes(a)).length };
  };
  const before = await cost("all");
  await act(async () => root.unmount());
  root = createRoot(host);
  resetKeptForTests();
  const after = await cost("kept");
  // Before: every soft render re-read and re-sent every kept area. After: the asked area only,
  // and only when it is not already on the page.
  expect(after.reads).toBeLessThan(before.reads);
  expect(after.kb).toBeLessThan(before.kb / 2);
  expect({ before, after }).toEqual({
    before: { reads: before.reads, kb: before.kb, heavy: before.heavy },
    after: { reads: 4, kb: 767, heavy: 2 },
  });
});

// ── WHAT IS HELD IS ONLY EVER SHOWN TO WHOM IT WAS DRAWN FOR, AS IT WAS (#519 review) ──────────

async function keptDecisions() {
  await act(async () => root.render(<Page />));
  await walk(["decisions", "activity"]);
  expect(host.querySelector("[data-area='decisions']")).not.toBeNull();     // kept and held
  router.push.mockClear(); feedsRead = [];
}

it.each([
  ["a role change (the org permission epoch)", "p1~prn_ann~2"],
  ["another person in the same document", "p1~prn_bob~1"],
])("after %s, a kept area is never the old block: its next reveal is a full render", async (_what, next) => {
  await keptDecisions();
  // The identity refresh re-renders the page for the new scope (the asked area only).
  whoScope = next;
  await act(async () => { setPageState!((st) => ({ ...st, token: `${st.token}x` })); });
  expect(host.querySelector("[data-area='decisions']")).toBeNull();          // nothing of A's / the old role's
  await walk(["decisions"]);
  expect(router.push).toHaveBeenCalledTimes(1);
  expect(feedsRead.filter((a) => a !== "knowledge")).toEqual(["decisions"]);
  expect(host.querySelector("[data-area='decisions']")).not.toBeNull();
});

it("a sign-out or a change of person drops everything held", async () => {
  await keptDecisions();
  const px = await import("../lib/px-cache");
  await act(async () => { px.dropPxKept(); });
  expect(host.querySelector("[data-area='decisions']")).toBeNull();
});

it("after a write, a kept server-fed area is never shown as it was before it: a full render, with its loading state", async () => {
  await keptDecisions();
  const { notifyChanged } = await import("../app/changed");
  // Approved from the dock: something changed.
  await act(async () => { notifyChanged("dock", {}); });
  expect(host.querySelector("[data-area='decisions']")).toBeNull();          // the pre-write block is gone
  await go("decisions");
  expect(host.querySelector("[data-testid='area-loading']")).not.toBeNull(); // the area's loading state
  expect(router.push).toHaveBeenCalledTimes(1);
  await act(async () => vi.advanceTimersByTime(400));
  // The change's own refresh redraws the area on screen (activity); the move draws decisions.
  expect(feedsRead.filter((a) => a !== "knowledge" && a !== "activity")).toEqual(["decisions"]);
  expect(host.querySelector("[data-area='decisions']")).not.toBeNull();
  // A light kept area (it reads for itself) is kept through a change.
  expect(host.querySelector("[data-area='activity']")).not.toBeNull();
});

it.each([
  ["Decisions, approving in place", "decisions"],
  ["the Command Center's stand-in (Overview), a dock write", "overview"],
])("a write while %s is on screen, revealed from the kept set, keeps what was typed, the drawer and the scroll", async (_what, area) => {
  await act(async () => root.render(<Page />));
  await walk([area === "overview" ? "decisions" : area, "activity"]);        // drawn once, then left
  router.push.mockClear();
  await walk([area]);
  expect(router.push).not.toHaveBeenCalled();                            // a reveal from the kept set
  const section = host.querySelector<HTMLElement>(`[data-area='${area}']`)!;
  expect(section).not.toBeNull();
  const before = section.getAttribute("data-rendered");
  const composer = host.querySelector<HTMLInputElement>(`[data-testid='composer-${area}']`)!;
  composer.value = "half a thought";
  await act(async () => { host.querySelector<HTMLElement>(`[data-testid='drawer-${area}']`)!.click(); });
  const scroller = host.querySelector<HTMLElement>(`[data-testid='scroll-${area}']`)!;
  scroller.scrollTop = 120;
  mounts = []; feedsRead = [];
  const { notifyChanged } = await import("../app/changed");
  await act(async () => { notifyChanged("dock", {}); });                 // approved / a dock write
  // Never blanked, never "Loading": the same block, still mounted.
  expect(host.querySelector(`[data-area='${area}']`)).toBe(section);
  expect(host.querySelector("[data-testid='area-loading']")).toBeNull();
  await act(async () => vi.advanceTimersByTime(400));                    // the change's refresh lands
  // Fresh from the server, in place: same nodes, nothing mounted again, nothing typed lost.
  expect(host.querySelector(`[data-area='${area}']`)).toBe(section);
  expect(section.getAttribute("data-rendered")).not.toBe(before);
  expect(feedsRead).toContain(area);
  expect(mounts.filter((a) => a !== "knowledge")).toEqual([]);
  expect(host.querySelector<HTMLInputElement>(`[data-testid='composer-${area}']`)).toBe(composer);
  expect(composer.value).toBe("half a thought");
  expect(host.querySelector(`[data-testid='drawer-open-${area}']`)).not.toBeNull();
  expect(host.querySelector<HTMLElement>(`[data-testid='scroll-${area}']`)!.scrollTop).toBe(120);
});

it("a block left before the change's refresh replaced it is dropped like any hidden one", async () => {
  await act(async () => root.render(<Page />));
  await walk(["decisions", "activity"]);
  await walk(["decisions"]);                                              // revealed from the kept set
  router.refresh.mockImplementation(() => {});                            // the refresh never lands
  const { notifyChanged } = await import("../app/changed");
  await act(async () => { notifyChanged("dock", {}); });
  expect(host.querySelector("[data-area='decisions']")).not.toBeNull();   // kept on screen
  await walk(["activity"]);                                               // left, still stale
  expect(host.querySelector("[data-area='decisions']")).toBeNull();
  router.push.mockClear();
  await go("decisions");
  expect(router.push).toHaveBeenCalledTimes(1);                           // a full render, not the stale block
});
