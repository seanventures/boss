// @vitest-environment happy-dom
/**
 * A SOFT MOVE ALWAYS LANDS (release measurement, 2026-12-10; lib/soft-move.ts).
 *
 * 3 of 30 rail moves never landed. Next's app router turns an outside history write into a
 * RESTORE, and a restore discards the navigation in flight; the areas still on screen write the
 * URL as they read it. The shell's behaviour is walked in tests/a-rail-click-is-never-a-page-load
 * (eviction, a second press, an answer for the wrong URL, a page's write mid-move). Here:
 *
 *   * the history guard: while a move is in flight a page's write never reaches the router's
 *     patch; the router's own writes and the shell's pass; after it, everything passes;
 *   * the watchdog's rule;
 *   * the kept-areas rule's inputs stay true to page.tsx: every area whose server render reads
 *     is SERVER_FED_AREAS, and the weights cover the areas measured.
 */
import { readFileSync } from "node:fs";
import { join } from "node:path";

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { AREA_WEIGHT_KB, SERVER_FED_AREAS, keptAreas } from "../lib/area-loading";
import {
  asShell, heldWrites, resetSoftMoveForTests, setSoftMove, SOFT_MAX_REPUSH, SOFT_RELOAD_MS, SOFT_REPUSH_MS,
  softMoveStep,
} from "../lib/soft-move";

describe("the history guard", () => {
  let restores: string[];
  let original: { push: History["pushState"]; replace: History["replaceState"] };

  beforeEach(() => {
    resetSoftMoveForTests();
    restores = [];
    original = { push: window.history.pushState, replace: window.history.replaceState };
    // Next's patch (app-router.js): an outside write becomes a restore of that URL.
    const nextPatch = (inner: History["pushState"]) => function (this: History, data: unknown, u: string, url?: string | URL | null) {
      const d = data as { __NA?: boolean } | null;
      if (!d?.__NA && url) restores.push(String(url));
      return inner.call(window.history, data, u, url);
    };
    window.history.pushState = nextPatch(original.push.bind(window.history));
    window.history.replaceState = nextPatch(original.replace.bind(window.history));
    window.history.replaceState({ __NA: true }, "", "/?area=delivery_workflows");
  });
  afterEach(() => {
    setSoftMove(null);
    window.history.pushState = original.push;
    window.history.replaceState = original.replace;
  });

  it("holds a page's write back while a move is in flight, so the router never restores", () => {
    setSoftMove("/?area=overview");
    window.history.replaceState(null, "", "/?area=delivery_workflows&tab=runs");
    window.history.pushState(null, "", "/?area=delivery_workflows&wf=x");
    expect(restores).toEqual([]);
    expect(window.location.search).toBe("?area=delivery_workflows");
    expect(heldWrites()).toBe(2);
  });

  it("lets the router's own writes and the shell's through", () => {
    setSoftMove("/?area=overview");
    window.history.pushState({ __NA: true, __PRIVATE_NEXTJS_INTERNALS_TREE: [] }, "", "/?area=overview");
    expect(window.location.search).toBe("?area=overview");
    asShell(() => window.history.pushState(null, "", "/?area=overview&x=1"));
    expect(window.location.search).toBe("?area=overview&x=1");
    expect(restores).toEqual(["/?area=overview&x=1"]);
  });

  it("lets everything through once the move has landed", () => {
    setSoftMove("/?area=overview");
    setSoftMove(null);
    window.history.replaceState(null, "", "/?area=delivery_workflows&tab=runs");
    expect(window.location.search).toBe("?area=delivery_workflows&tab=runs");
    expect(restores).toEqual(["/?area=delivery_workflows&tab=runs"]);
  });

  it("stays outermost when something patches history after it", () => {
    setSoftMove("/?area=overview");
    const before = window.history.replaceState;
    window.history.replaceState = function (this: History, ...a: Parameters<History["replaceState"]>) {
      return before.apply(window.history, a);
    } as History["replaceState"];
    window.history.replaceState(null, "", "/?area=x");      // inner guard still holds it
    setSoftMove("/?area=overview");                         // and a new move wraps the new one
    window.history.replaceState(null, "", "/?area=y");
    expect(restores).toEqual([]);
  });
});

describe("the watchdog's rule (#519 measured: both page loads at 20 s, no re-push, mid-stall)", () => {
  const base = { wrongRenders: 0, answering: false, elapsedMs: 0, repushes: 0, reloaded: false, typed: false };
  it("never re-pushes or loads the page while the server is answering, however long it takes", () => {
    for (const elapsedMs of [SOFT_REPUSH_MS, SOFT_RELOAD_MS, 5 * SOFT_RELOAD_MS]) {
      expect(softMoveStep({ ...base, answering: true, elapsedMs })).toBe("wait");
      expect(softMoveStep({ ...base, answering: true, elapsedMs, wrongRenders: 2, repushes: 1 })).toBe("wait");
    }
  });
  it("re-pushes a dropped move (an answer for another URL, or nothing out after SOFT_REPUSH_MS), bounded", () => {
    expect(softMoveStep({ ...base, wrongRenders: 1 })).toBe("repush");
    expect(softMoveStep({ ...base, elapsedMs: SOFT_REPUSH_MS - 1 })).toBe("wait");
    expect(softMoveStep({ ...base, elapsedMs: SOFT_REPUSH_MS })).toBe("repush");
    expect(softMoveStep({ ...base, wrongRenders: 1, repushes: SOFT_MAX_REPUSH })).toBe("wait");
  });
  it("loads the page only after a re-push and SOFT_RELOAD_MS with nothing on its way; once; never with a draft", () => {
    expect(SOFT_RELOAD_MS).toBeGreaterThanOrEqual(45_000);
    expect(softMoveStep({ ...base, elapsedMs: SOFT_RELOAD_MS })).toBe("repush");        // never without a re-push first
    expect(softMoveStep({ ...base, elapsedMs: SOFT_RELOAD_MS - 1, repushes: 1 })).toBe("wait");
    expect(softMoveStep({ ...base, elapsedMs: SOFT_RELOAD_MS, repushes: 1 })).toBe("reload");
    expect(softMoveStep({ ...base, elapsedMs: SOFT_RELOAD_MS, repushes: 1, reloaded: true })).toBe("wait");
    expect(softMoveStep({ ...base, elapsedMs: SOFT_RELOAD_MS, repushes: 1, typed: true })).toBe("wait");
  });
});

describe("the kept-areas rule stays true to the page", () => {
  const page = readFileSync(join(__dirname, "../app/page.tsx"), "utf8");
  // What the server render reads: everything before the areas' JSX (inside the streamed
  // `Areas`, page.tsx returns its JSX after the feed wave; the shell's JSX comes last).
  const beforeRender = page.slice(0, page.indexOf("  return (\n      <>\n      <AreaFrame>"));

  it("names every area whose server render reads as server-fed, and no other", () => {
    const reading = new Set<string>();
    for (const m of beforeRender.matchAll(/\b(?:shows|needs)\(([^)]*)\)/g)) {
      for (const a of m[1].matchAll(/"([a-z_]+)"/g)) reading.add(a[1]);
    }
    expect([...reading].sort()).toEqual([...SERVER_FED_AREAS].sort());
  });

  it("weighs every heavy area measured, and keeps the asked area besides", () => {
    for (const a of ["decisions", "overview", "org", "ops", "workforce", "meetings", "code_tasks"]) {
      expect(AREA_WEIGHT_KB[a]).toBeGreaterThan(80);
    }
    expect(keptAreas(["decisions", "overview"], "overview")).toEqual(["decisions"]);
  });
});

describe("what the shell relies on in Next is still there", () => {
  // A Next upgrade that renames these would silently turn every move into a 20 s page load (the
  // guard would hold the router's own commits, or never see a restore): it fails here instead.
  const next = (rel: string) => readFileSync(join(__dirname, "../node_modules/next/dist/client/components", rel), "utf8");

  it("marks the router's own history entries with __NA and its tree", () => {
    const router = next("app-router.js");
    expect(router).toContain("__NA: true");
    expect(router).toContain("__PRIVATE_NEXTJS_INTERNALS_TREE");
    // An outside write is synced into the router (the restore that discards a pending move).
    expect(router).toMatch(/window\.history\.replaceState = function replaceState/);
    expect(router).toContain("if (data?.__NA || data?._N)");
  });

  it("discards a pending navigation on a restore, and marks prefetches with its header", () => {
    expect(next("app-router-instance.js")).toContain("actionQueue.pending.discarded = true");
    expect(next("app-router-headers.js")).toContain("NEXT_ROUTER_PREFETCH_HEADER = 'next-router-prefetch'");
  });
});

describe("the starved-pool count", () => {
  it("never counts a prefetch as a request someone waits on", async () => {
    let answer: (r: Response) => void = () => {};
    vi.stubGlobal("fetch", vi.fn(() => new Promise<Response>((r) => { answer = r; })));
    const px = await import("../lib/px-cache");
    px.watchWrites();
    const pre = fetch("/?area=decisions", { headers: { [px.PREFETCH_HEADER]: "1", RSC: "1" } });
    expect(px.requestsInFlight()).toBe(0);
    answer(new Response(""));
    await pre;
    const real = fetch("/?area=decisions", { headers: { RSC: "1" } });
    expect(px.requestsInFlight()).toBe(1);
    answer(new Response(""));
    await real;
    expect(px.requestsInFlight()).toBe(0);
    vi.unstubAllGlobals();
  });
});
