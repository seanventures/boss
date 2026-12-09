// @vitest-environment happy-dom
/**
 * A read is asked once per screen, and its last answer is drawn while the next one is asked
 * (console navigation perf, 2026-12-08: "the project on the side is always loading whenever I try
 * to navigate … it takes at least 5-6s to load").
 *
 * Measured on the laptop install: each page load sent GET /v1/projects/summary three or four
 * times at once (the rail, the breadcrumbs, the Command Center, the bell: one usePxRead each), and
 * the rail drew a skeleton until they landed, 1.5-2.8 s on every navigation. The summary is the
 * API's heaviest read, and four of them queued every other read behind them.
 *
 * Breaks if readers of one URL send a request each, if a reader mounting after the answer landed
 * starts from a skeleton again (the rail across a navigation), if a page load in the same tab does
 * not draw the rail's last projects before its first fetch returns, if a console change is served
 * an answer from before it, or if one person's kept answers are drawn for another.
 */
import React, { act } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { $, $$, mount, settle, unmount } from "./_helpers/live-render";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ refresh: vi.fn(), push: vi.fn(), replace: vi.fn() }),
  useSearchParams: () => new URLSearchParams(),
  usePathname: () => "/",
}));
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const cache = await import("../lib/px-cache");
const { PX_PATHS, parseSummary, usePxRead } = await import("../lib/project-experience");
const { ProjectsNav } = await import("../app/projects/nav");
const { notifyChanged } = await import("../app/changed");

const SUMMARY_URL = PX_PATHS.summary();
const card = (id: string, name: string) => ({
  id, name, stage: "working", status_label: "Idle", needs_you: 0, running: 0, archived: false,
  updated_at: "2026-12-08T10:00:00Z", created_at: "2026-12-01T10:00:00Z", journey: [],
});
const SUMMARY = { items: [card("helpdesk-laptop", "HelpDesk Laptop"), card("recipe-box", "Recipe box")], first_run: false };

let calls: string[] = [];
let release: (() => void) | null = null;
let holding = false;
/** One transport for the whole test (a new `fetch` is a new transport: nothing is reused across
 *  it, lib/px-cache.ts), whose answers can be held to see what is drawn before one lands. */
function stub(held = false) {
  calls = [];
  holding = held;
  if (!vi.isMockFunction(globalThis.fetch)) {
    vi.stubGlobal("fetch", vi.fn(async (url: string) => {
      calls.push(String(url));
      if (holding) await new Promise<void>((r) => { release = r; });
      return new Response(JSON.stringify(SUMMARY), { status: 200, headers: { "content-type": "application/json" } });
    }));
  }
}

function Reader({ id }: { id: string }) {
  const r = usePxRead(SUMMARY_URL, parseSummary, { everyMs: 60_000 });
  return <span data-testid={`reader-${id}`} data-state={r.state}>{r.data ? r.data.items.length : "-"}</span>;
}

const nav = () => (
  <ProjectsNav items={[{ id: "helpdesk-laptop", name: "HelpDesk Laptop" }]} active="project" activeProjectId="helpdesk-laptop"
               onGo={() => {}} open onToggle={() => {}} />
);

beforeEach(() => {
  cache.resetPxCache();
  window.sessionStorage.clear();
  cache.setPxCacheScope("prn_operator");
});
afterEach(() => {
  unmount();
  vi.unstubAllGlobals();
});

describe("one request per URL", () => {
  it("four readers of the summary mounting together send ONE request", async () => {
    stub();
    await mount(<>{["rail", "crumbs", "cc", "bell"].map((id) => <Reader key={id} id={id} />)}</>);
    expect(calls.filter((u) => u === SUMMARY_URL)).toHaveLength(1);
    expect($$("[data-state=ready]")).toHaveLength(4);
    expect(cache.pxRequestsSent()).toBe(1);
  });

  it("joins a request already in flight instead of sending another", async () => {
    stub(true);
    const a = cache.pxGet(SUMMARY_URL);
    const b = cache.pxGet(SUMMARY_URL);
    expect(calls).toHaveLength(1);
    release?.();
    const [ra, rb] = await Promise.all([a, b]);
    expect(ra.ok && rb.ok).toBe(true);
    expect(rb.body).toEqual(SUMMARY);
  });

  it("a console change is never answered from before it", async () => {
    stub();
    await mount(<Reader id="rail" />);
    expect(calls).toHaveLength(1);
    await act(async () => { notifyChanged("test"); });
    await settle();
    expect(calls).toHaveLength(2);
    // A change while a request is in flight: the change's ask is its own request.
    stub(true);
    const before = cache.pxGet(SUMMARY_URL);
    const after = cache.pxGet(SUMMARY_URL, { fresh: true });
    expect(calls).toHaveLength(2);
    expect(before).not.toBe(after);
    release?.(); await settle(); release?.(); await settle();
  });
});

describe("the rail across a navigation", () => {
  it("draws its projects at once when it remounts, and refreshes them in the background", async () => {
    stub();
    await mount(nav());
    expect(calls.filter((u) => u === SUMMARY_URL)).toHaveLength(1);
    expect($("[data-testid=nav-project-recipe-box]")).not.toBeNull();
    unmount();

    // The next screen: the rail mounts again while its refresh is still in flight. No skeleton,
    // the projects on its very first paint; one request, in the background.
    stub(true);
    await mount(nav());
    expect($("[data-testid=nav-projects-loading]")).toBeNull();
    expect($("[data-testid=nav-project-recipe-box]")).not.toBeNull();
    expect(calls.filter((u) => u === SUMMARY_URL)).toHaveLength(1);
    release?.();
    await settle();
  });

  it("a page load in the same tab draws the last projects before its first fetch returns", async () => {
    stub();
    await mount(nav());
    unmount();
    // A document load: memory is gone, this tab's storage is not.
    const kept = { ...window.sessionStorage };
    cache.resetPxCache();
    for (const [k, v] of Object.entries(kept)) window.sessionStorage.setItem(k, String(v));
    cache.setPxCacheScope("prn_operator");

    stub(true);  // the first fetch hangs: whatever is drawn came from the kept answer
    await mount(nav());
    expect($("[data-testid=nav-projects-loading]")).toBeNull();
    expect($("[data-testid=nav-project-recipe-box]")).not.toBeNull();
    // and it still asks, in the background, for the current answer
    expect(calls.filter((u) => u === SUMMARY_URL)).toHaveLength(1);
    release?.();
    await settle();
  });

  it("never draws one person's kept answers for another", async () => {
    stub();
    await mount(nav());
    unmount();
    cache.resetPxCache();
    cache.setPxCacheScope("prn_someone_else");
    expect(cache.cachedPx(SUMMARY_URL)).toBeNull();
    cache.resetPxCache();
    expect(cache.cachedPx(SUMMARY_URL)).toBeNull();  // signed out: nothing kept is read
  });

  it("an answer kept longer than the limit is not drawn after a page load", async () => {
    stub();
    await cache.pxGet(SUMMARY_URL);
    const later = Date.now() + cache.KEEP_MAX_AGE_MS + 1;
    const kept = { ...window.sessionStorage };
    cache.resetPxCache();
    for (const [k, v] of Object.entries(kept)) window.sessionStorage.setItem(k, String(v));
    cache.setPxCacheScope("prn_operator");
    expect(cache.cachedPx(SUMMARY_URL, later)).toBeNull();
  });
});

// ── review of #505: a change ends every kept answer; sign-out leaves nothing at rest ─────────

/** A transport whose answers are released one by one, in any order, each with its own body. */
function heldTransport() {
  const pending: { url: string; release: (body: unknown) => void }[] = [];
  vi.stubGlobal("fetch", vi.fn((url: string) => new Promise<Response>((resolve) => {
    pending.push({ url: String(url), release: (body) => resolve(new Response(JSON.stringify(body), {
      status: 200, headers: { "content-type": "application/json" } })) });
  })));
  return pending;
}
const keptKeys = () => Object.keys(window.sessionStorage).filter((k) => k.startsWith("boss.px1:"));

describe("a change ends every kept answer", () => {
  it("an older answer landing after a newer one never replaces it", async () => {
    const pending = heldTransport();
    const older = cache.pxGet(SUMMARY_URL);
    const newer = cache.pxGet(SUMMARY_URL, { fresh: true });
    pending[1].release({ items: [], first_run: false, v: "newer" });
    await newer;
    pending[0].release({ items: [], first_run: false, v: "older" });
    await older;
    expect((cache.cachedPx(SUMMARY_URL)?.body as { v: string }).v).toBe("newer");
  });

  it("a poll in flight when Approve is pressed is never kept, even if it lands last", async () => {
    const pending = heldTransport();
    const poll = cache.pxGet(SUMMARY_URL);                       // the 30 s poll, in flight
    await act(async () => { notifyChanged("approve"); });        // Approve succeeded
    const after = cache.pxGet(SUMMARY_URL, { fresh: true });     // the readers re-ask
    pending[1].release({ items: [], first_run: false, v: "after approve" });
    await after;
    pending[0].release({ items: [], first_run: false, v: "before approve" });
    await poll;
    expect((cache.cachedPx(SUMMARY_URL)?.body as { v: string }).v).toBe("after approve");
    // and a page load in this tab seeds the post-change answer, never the old one
    const kept = keptKeys().map((k) => JSON.parse(window.sessionStorage.getItem(k)!).body.v);
    expect(kept).toEqual(["after approve"]);
  });

  it("after a change, no URL seeds an answer from before it, in memory or in this tab's storage", async () => {
    stub();
    const RUNS = PX_PATHS.runs("helpdesk", { limit: 20 });
    await cache.pxGet(SUMMARY_URL);
    await cache.pxGet(RUNS);
    expect(keptKeys()).toHaveLength(2);
    await act(async () => { notifyChanged("start"); });
    expect(cache.cachedPx(SUMMARY_URL)).toBeNull();
    expect(cache.cachedPx(RUNS)).toBeNull();
    expect(keptKeys()).toEqual([]);
  });

  it("Start on Work, then Runs: the old list is never drawn as ready", async () => {
    const RUNS = PX_PATHS.runs("helpdesk", { limit: 20 });
    function Runs() {
      const r = usePxRead(RUNS, (raw) => raw as { v: string }, { everyMs: 60_000 });
      return <span data-testid="runs" data-state={r.state}>{r.data ? r.data.v : "-"}</span>;
    }
    const pending = heldTransport();
    await mount(<Runs />);
    pending[0].release({ v: "two runs" });
    await settle();
    expect($("[data-testid=runs]")?.dataset.state).toBe("ready");
    unmount();
    await act(async () => { notifyChanged("start"); });          // Start on Work
    await mount(<Runs />);                                        // Runs opened
    expect($("[data-testid=runs]")?.dataset.state).toBe("loading");
    expect($("[data-testid=runs]")?.textContent).toBe("-");
    pending[1].release({ v: "three runs" });
    await settle();
    expect($("[data-testid=runs]")?.textContent).toBe("three runs");
  });
});

describe("sign-out leaves nothing at rest", () => {
  it("signing out, or someone else signing in, empties this tab's kept reads", async () => {
    stub();
    await cache.pxGet(SUMMARY_URL);
    expect(keptKeys()).toHaveLength(1);
    cache.setPxCacheScope(null);
    expect(keptKeys()).toEqual([]);

    cache.setPxCacheScope("prn_operator");
    await cache.pxGet(SUMMARY_URL);
    cache.setPxCacheScope("prn_someone_else");
    expect(keptKeys()).toEqual([]);
  });

  it("Sign out drops them before it leaves", async () => {
    stub();
    await cache.pxGet(SUMMARY_URL);
    expect(keptKeys()).toHaveLength(1);
    const { signOut } = await import("../components/identity/account-menu");
    const assign = vi.spyOn(window.location, "assign").mockImplementation(() => {});
    vi.stubGlobal("fetch", vi.fn(async () => new Response("{}", { status: 200 })));
    await signOut();
    expect(keptKeys()).toEqual([]);
    expect(assign).toHaveBeenCalled();
  });
});
