// @vitest-environment happy-dom
/**
 * AN AREA'S READS START WITH THE PRESS, NOT AFTER THE RENDER (lib/area-warm.ts; release
 * re-measure, 2026-12-09).
 *
 * A rail move to an area not on the page was two round trips in a row: the server render
 * (~0.75 s, API idle), then the area's own reads. Now the browser learns what each area reads as
 * it opens and asks it again at the press (and on a rest on its rail item), beside the render;
 * the area's fetch, when it mounts, is answered from that request.
 *
 *   * learned per area and person, the project as a placeholder (a whole token only);
 *   * a warmed answer is used once, within WARM_TTL_MS, by a plain GET of that URL — never by a
 *     conditional (If-None-Match), the router's (RSC, prefetch), a stream or another method;
 *   * a write drops every warmed answer;
 *   * through the real fetch wrapper (lib/px-cache.ts): the mounted area's read makes no request;
 *   * the bench: the measured waterfalls of Activity, Observability, Self-fixes and Workflows
 *     replayed through the wrapper, first useful before and after.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  LEARN_WINDOW_MS, WARM_TTL_MS, dropWarm, finishLearning, learnArea, learnedReads, noteRead, noteReadTook,
  resetWarmForTests, setWarmScope, takeWarm, templateOf, urlFrom, warmArea, warmStats, worthWarming, WARM_TRIAL,
  lastVisitReads,
} from "../lib/area-warm";

let clock = 0;
beforeEach(() => { clock = 0; resetWarmForTests(() => clock); window.localStorage.clear(); });

describe("what an area reads is learned, and asked again at the press", () => {
  it("templates the project as a whole token only", () => {
    expect(templateOf("/v1/activity?project_id=helpdesk&limit=50", "helpdesk"))
      .toBe("/v1/activity?project_id={p}&limit=50");
    expect(templateOf("/v1/projects/helpdesk/runs", "helpdesk")).toBe("/v1/projects/{p}/runs");
    expect(templateOf("/v1/activity?project_id=helpdesk-laptop", "helpdesk"))
      .toBe("/v1/activity?project_id=helpdesk-laptop");
    expect(urlFrom("/v1/projects/{p}/runs", "boss-dogfood")).toBe("/v1/projects/boss-dogfood/runs");
    expect(urlFrom("/v1/projects/{p}/runs", null)).toBeNull();
  });

  it("learns the same-origin GETs in the window after a landing, per person, newest kept", () => {
    setWarmScope("prn_ann");
    learnArea("activity", "p1");
    noteRead("/api/activity/histogram?project_id=p1");
    noteRead("/api/activity/facets?project_id=p1", { headers: { Accept: "application/json" } });
    noteRead("/api/activity?project_id=p1", { method: "POST", body: "{}" });         // a write: no
    noteRead("/api/events/stream?project_id=p1");                                    // a stream: no
    noteRead("https://elsewhere.example/v1/x");                                      // another origin: no
    noteRead("/v1/runs?project_id=p1", { headers: { "If-None-Match": "\"e\"" } });    // conditional: no
    clock += LEARN_WINDOW_MS + 1;
    noteRead("/api/late?project_id=p1");                                             // after the window: no
    finishLearning();
    expect(learnedReads("activity")).toEqual([
      "/api/activity/histogram?project_id={p}", "/api/activity/facets?project_id={p}"]);
    expect(window.localStorage.getItem("boss.warm1:prn_ann")).not.toBeNull();
    // Another person signs in: nothing of it is theirs, and it leaves this browser (it holds
    // project and run ids, a search's text), the way drafts do.
    setWarmScope("prn_bob");
    expect(learnedReads("activity")).toEqual([]);
    expect(window.localStorage.getItem("boss.warm1:prn_ann")).toBeNull();
  });

  it("asks them for the project moved to; the area's own fetch takes each answer once", async () => {
    learnArea("activity", "p1");
    noteRead("/api/activity/histogram?project_id=p1");
    finishLearning();
    const fetcher = vi.fn(async (url: RequestInfo | URL) => new Response(JSON.stringify({ url: String(url) })));
    expect(warmArea("activity", "p2", fetcher)).toBe(1);
    expect(String(fetcher.mock.calls[0][0])).toBe("/api/activity/histogram?project_id=p2");
    expect(warmArea("activity", "p2", fetcher)).toBe(0);                 // already on its way
    expect(takeWarm("/api/activity/histogram?project_id=p2", { headers: { "If-None-Match": "x" } })).toBeNull();
    expect(takeWarm("/api/activity/histogram?project_id=p2", { headers: { RSC: "1" } })).toBeNull();
    const got = takeWarm("/api/activity/histogram?project_id=p2", { cache: "no-store", headers: {} });
    expect(got).not.toBeNull();
    expect(await (await got!).json()).toEqual({ url: "/api/activity/histogram?project_id=p2" });
    expect(takeWarm("/api/activity/histogram?project_id=p2")).toBeNull();  // once
  });

  it("stops warming a read the area rarely takes (1.4.1-pre: 0 of 10 taken on Workflows)", async () => {
    learnArea("activity", "p1");
    noteRead("/api/activity/histogram?project_id=p1");
    noteRead("/v1/projects/summary");                     // a shell-wide read in the window
    finishLearning();
    const asked: string[] = [];
    const fetcher = vi.fn(async (u: RequestInfo | URL) => { asked.push(String(u)); return new Response("{}"); });
    const press = async () => {
      warmArea("activity", "p1", fetcher);
      await new Promise((r) => setTimeout(r, 0));
      expect(takeWarm("/api/activity/histogram?project_id=p1")).not.toBeNull();   // the area takes this
      clock += WARM_TTL_MS + 1;                                                     // the other expires
    };
    for (let i = 0; i < WARM_TRIAL; i += 1) await press();
    // A rest on the rail item that led nowhere is no trial.
    warmArea("activity", "p1", fetcher, "dwell");
    clock += WARM_TTL_MS + 1;
    asked.length = 0;
    warmArea("activity", "p1", fetcher);
    expect(asked).toEqual(["/api/activity/histogram?project_id=p1"]);            // summary is no longer asked
    expect(worthWarming("/v1/projects/summary")).toBe(false);
    expect(worthWarming("/api/activity/histogram?project_id={p}")).toBe(true);
  });

  it("never serves an answer older than WARM_TTL_MS, or one a write has made stale", () => {
    learnArea("activity", "p1");
    noteRead("/api/a?project_id=p1");
    noteRead("/api/b?project_id=p1");
    finishLearning();
    const fetcher = vi.fn(async () => new Response("{}"));
    warmArea("activity", "p1", fetcher);
    clock += WARM_TTL_MS + 1;
    expect(takeWarm("/api/a?project_id=p1")).toBeNull();
    clock = 0;
    warmArea("activity", "p1", fetcher);
    dropWarm();
    expect(takeWarm("/api/b?project_id=p1")).toBeNull();
  });
});

describe("through the console's fetch wrapper", () => {
  afterEach(() => { vi.unstubAllGlobals(); });

  it("says how long the oldest waiting request has waited; the rail warms nothing while it is long", async () => {
    vi.resetModules();
    let answer: (r: Response) => void = () => {};
    vi.stubGlobal("fetch", vi.fn(() => new Promise<Response>((r) => { answer = r; })));
    const px = await import("../lib/px-cache");
    px.watchWrites();
    const t0 = Date.now();
    const pending = fetch("/v1/identity/me");
    expect(px.oldestInFlightMs(t0 + 1500)).toBeGreaterThanOrEqual(1400);
    answer(new Response("{}"));
    await pending;
    expect(px.oldestInFlightMs()).toBe(0);
    const { readFileSync } = await import("node:fs");
    const shell = readFileSync(`${__dirname}/../app/ConsoleShell.tsx`, "utf8");
    const gate = shell.indexOf("if (oldestInFlightMs() <= DWELL_WARM_BUSY_MS && !apiLooksSlow()) {");
    expect(gate).toBeGreaterThan(0);
    const dwell = shell.indexOf("\"dwell\")");
    expect(dwell).toBeGreaterThan(gate);
    expect(dwell - gate).toBeLessThan(200);                // the dwell warm is the gated one
    expect(shell.match(/"dwell"\)/g)).toHaveLength(1);
  });

  it("the mounted area's read makes no request: it is answered by the one the press started", async () => {
    vi.resetModules();
    const calls: string[] = [];
    vi.stubGlobal("fetch", vi.fn(async (url: RequestInfo | URL) => { calls.push(String(url)); return new Response("{\"n\":1}"); }));
    const warmMod = await import("../lib/area-warm");
    warmMod.resetWarmForTests(() => clock);
    const px = await import("../lib/px-cache");
    px.watchWrites();
    // First visit: the area opens and reads; that is learned.
    warmMod.learnArea("self_fixes", "p1");
    await fetch("/api/self-fix?view=list&project_id=p1", { cache: "no-store" });
    warmMod.finishLearning();
    expect(calls).toHaveLength(1);
    // The next press: warmed beside the render (not counted as a request someone waits on).
    warmMod.warmArea("self_fixes", "p1", globalThis.fetch);
    expect(px.requestsInFlight()).toBe(0);
    expect(calls).toHaveLength(2);
    // The area mounts and asks: no new request.
    const r = await fetch("/api/self-fix?view=list&project_id=p1", { cache: "no-store" });
    expect(await r.json()).toEqual({ n: 1 });
    expect(calls).toHaveLength(2);
    expect(warmMod.warmStats().served).toBe(1);
  });
});

describe("the bench: measured waterfalls, first useful before and after", () => {
  // From PERF-RELEASE-2 (main 2e98d08d9): the router's render, then each read's duration as the
  // area asked it after the render committed. First useful = every read landed after the commit.
  const AREAS: Record<string, { render: number; reads: number[] }> = {
    activity:           { render: 798, reads: [494, 610, 723] },
    observability:      { render: 796, reads: [44, 190, 271] },
    self_fixes:         { render: 765, reads: [279, 362] },
    delivery_workflows: { render: 813, reads: [329, 400, 450, 500, 600, 666, 2028] },
  };
  const COMMIT = 25;

  async function firstUseful(area: string, warmed: boolean): Promise<number> {
    vi.useFakeTimers();
    try {
      resetWarmForTests(() => Date.now());
      const t0 = Date.now();
      const { render, reads } = AREAS[area];
      const urls = reads.map((_, i) => `/api/${area}/r${i}?project_id=p1`);
      const delay = new Map(urls.map((u, i) => [u, reads[i]]));
      const net = (url: RequestInfo | URL) =>
        new Promise<Response>((res) => setTimeout(() => res(new Response("{}")), delay.get(String(url)) ?? 0));
      // What the area read last time is learned.
      learnArea(area, "p1");
      for (const u of urls) noteRead(u);
      finishLearning();
      urls.forEach((u, i) => noteReadTook(u, undefined, reads[i]));     // how long each took
      // The press: the router's render, and (after) the area's reads beside it.
      const rendered = new Promise((r) => setTimeout(r, render + COMMIT));
      if (warmed) warmArea(area, "p1", net);
      const done = rendered.then(() => Promise.all(urls.map((u) => takeWarm(u) ?? net(u))));
      await vi.runAllTimersAsync();
      await done;
      return Date.now() - t0;
    } finally {
      vi.useRealTimers();
    }
  }

  it("is the render or the slowest read, whichever is longer, not both in a row", async () => {
    const rows: string[] = [];
    for (const area of Object.keys(AREAS)) {
      const before = await firstUseful(area, false);
      const after = await firstUseful(area, true);
      rows.push(`${area}: ${before} -> ${after} ms`);
      const { render, reads } = AREAS[area];
      expect(before).toBe(render + COMMIT + Math.max(...reads));
      expect(after).toBe(Math.max(render + COMMIT, Math.max(...reads)));
      expect(after).toBeLessThan(before);
    }
    expect(rows).toEqual([
      "activity: 1546 -> 823 ms",
      "observability: 1092 -> 821 ms",
      "self_fixes: 1152 -> 790 ms",
      "delivery_workflows: 2866 -> 2028 ms",
    ]);
    expect(warmStats().warmed).toBeGreaterThan(0);
  });
});

describe("a warmed read never holds a connection (#511: six per host)", () => {
  /** A fake browser pool: six connections to the host; a response holds its connection until its
   *  body has been read to the end (an unread body is backpressure: the socket stays allocated). */
  function pool(size = 6) {
    let free = size;
    let lowest = size;
    const waiting: (() => void)[] = [];
    const take = () => new Promise<void>((r) => { if (free > 0) { free -= 1; lowest = Math.min(lowest, free); r(); } else waiting.push(r); });
    const give = () => { const next = waiting.shift(); if (next) { lowest = Math.min(lowest, free); next(); } else free += 1; };
    const signals: AbortSignal[] = [];
    const fetcher = vi.fn(async (_url: RequestInfo | URL, init?: RequestInit) => {
      if (init?.signal) signals.push(init.signal);
      await take();
      let done = false;
      const release = () => { if (!done) { done = true; give(); } };
      init?.signal?.addEventListener("abort", release);
      const body = new ReadableStream<Uint8Array>({
        pull(c) { c.enqueue(new TextEncoder().encode("{\"rows\":[]}")); c.close(); release(); },
        cancel() { release(); },
      });
      return new Response(body, { status: 200 });
    });
    return { fetcher, free: () => free, lowest: () => lowest, take, signals };
  }

  function learn(area: string, n: number) {
    learnArea(area, "p1");
    for (let i = 0; i < n; i += 1) noteRead(`/api/${area}/view${i}?project_id=p1`);
    finishLearning();
  }
  const settle = async () => { for (let i = 0; i < 30; i += 1) await new Promise((r) => setTimeout(r, 0)); };

  it("reads every warmed body whole as it arrives, taken or not", async () => {
    const p = pool();
    learn("activity", 3);
    warmArea("activity", "p1", p.fetcher, "dwell");
    await settle();
    expect(p.free()).toBe(6);                                   // every connection back in the pool
    const got = takeWarm("/api/activity/view0?project_id=p1");
    expect(await (await got!).json()).toEqual({ rows: [] });     // and still served whole
  });

  it("cancels what it drops: flying requests are aborted, queued ones never start", async () => {
    const p = pool();
    learn("activity", 8);
    warmArea("activity", "p1", p.fetcher, "dwell");
    expect(p.fetcher).toHaveBeenCalledTimes(3);                 // MAX_WARM_IN_FLIGHT
    dropWarm();
    expect(p.signals.every((s) => s.aborted)).toBe(true);
    await settle();
    expect(p.fetcher).toHaveBeenCalledTimes(3);                 // the queued five never asked
    expect(p.free()).toBe(6);
    expect(warmStats().pending).toBe(0);
  });

  it("a dwell over three areas never leaves fewer than two connections for the next navigation", async () => {
    const p = pool();
    await p.take();                                             // the browser's one event stream
    for (const a of ["activity", "observability", "delivery_workflows"]) learn(a, 10);
    for (const a of ["activity", "observability", "delivery_workflows"]) warmArea(a, "p1", p.fetcher, "dwell");
    expect(p.free()).toBeGreaterThanOrEqual(2);
    await settle();
    expect(p.lowest()).toBeGreaterThanOrEqual(2);
    expect(p.free()).toBe(5);                                   // all warm reads done, bodies read
  });

  it("holds at most MAX_WARM_BYTES of warmed answers; past it, nothing more is asked", async () => {
    const big = "x".repeat(900 * 1024);
    const fetcher = vi.fn(async () => new Response(big));
    learn("activity", 6);
    warmArea("activity", "p1", fetcher, "dwell");
    await settle();
    expect(warmStats().bytes).toBeLessThanOrEqual(2 * 1024 * 1024);
    expect(fetcher.mock.calls.length).toBeLessThan(6);
  });
});

describe("warm only what the area read on its last visit, and never while the API looks slow (#519)", () => {
  it("a read learned long ago that the area did not make on its last visit is not warmed", () => {
    learnArea("workflows", "p1");
    noteRead("/api/workflows/view?v=runs&project_id=p1");
    noteRead("/api/workflows/run-acts?project_id=p1");
    finishLearning();
    // The next visit reads only the first (the other is asked conditionally now, or not at all).
    learnArea("workflows", "p1");
    noteRead("/api/workflows/view?v=runs&project_id=p1");
    finishLearning();
    expect(learnedReads("workflows")).toHaveLength(2);
    expect(lastVisitReads("workflows")).toEqual(["/api/workflows/view?v=runs&project_id={p}"]);
    const asked: string[] = [];
    warmArea("workflows", "p1", vi.fn(async (u: RequestInfo | URL) => { asked.push(String(u)); return new Response("{}"); }));
    expect(asked).toEqual(["/api/workflows/view?v=runs&project_id=p1"]);
  });

  it("a read taken warmed counts as read on that visit, so the next press warms it again", async () => {
    learnArea("govern", "p1");
    noteRead("/api/budget?project_id=p1");
    finishLearning();
    const fetcher = vi.fn(async () => new Response("{}"));
    warmArea("govern", "p1", fetcher);
    learnArea("govern", "p1");                                     // the next visit lands
    await new Promise((r) => setTimeout(r, 0));
    expect(takeWarm("/api/budget?project_id=p1")).not.toBeNull();  // and takes it
    expect(lastVisitReads("govern")).toEqual(["/api/budget?project_id={p}"]);
  });

  it("the API looks slow after a request took over API_SLOW_MS, or while one waits over a second", async () => {
    vi.resetModules();
    let answer: (r: Response) => void = () => {};
    vi.stubGlobal("fetch", vi.fn(() => new Promise<Response>((r) => { answer = r; })));
    const px = await import("../lib/px-cache");
    px.watchWrites();
    expect(px.apiLooksSlow()).toBe(false);
    const t0 = Date.now();
    const p = fetch("/v1/identity/me");
    expect(px.apiLooksSlow(t0 + 1_500)).toBe(true);              // waiting over a second
    answer(new Response("{}"));
    await p;
    expect(px.apiLooksSlow()).toBe(false);
    vi.unstubAllGlobals();
    const shell = (await import("node:fs")).readFileSync(`${__dirname}/../app/ConsoleShell.tsx`, "utf8");
    expect(shell).toContain("if (targetArea && !apiLooksSlow()) warmArea(");
    expect(shell).toContain("oldestInFlightMs() <= DWELL_WARM_BUSY_MS && !apiLooksSlow()");
  });
});
