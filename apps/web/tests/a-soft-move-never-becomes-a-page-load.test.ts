// @vitest-environment happy-dom
/**
 * A SOFT MOVE NEVER BECOMES A PAGE LOAD outside the 20 s watchdog (1.4.1-pre: moves #6 and #25
 * loaded the page mid-move).
 *
 *   * Next loads the page when its RSC request fails or is not a clean flight answer; the
 *     console asks a transient failure once more (lib/rsc-guard.ts), through its one fetch
 *     wrapper, and records any answer that would still load the page (`window.__bossHardNav`);
 *   * the shell's own hard navigations are a closed list: the watchdog's one page load, the
 *     Identity route, Search's Add (a route page) and the org picker. A new one fails here.
 */
import { readFileSync } from "node:fs";
import { join } from "node:path";

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { fetchRsc, RSC_NO_RETRY_AFTER_MS, RSC_RETRY_MS, takeNavFailure, wouldLoadPage } from "../lib/rsc-guard";

const flight = (status = 200) => new Response("0:{}", { status, headers: { "content-type": "text/x-component" } });
const RSC_INIT = { headers: { rsc: "1" } } as RequestInit;

describe("the router's request for a page", () => {
  beforeEach(() => { vi.useFakeTimers(); window.sessionStorage.clear(); });
  afterEach(() => { vi.useRealTimers(); });

  it("is asked once more over a dropped connection or a 502/503/504, and the move lands", async () => {
    for (const first of [() => Promise.reject(new TypeError("Failed to fetch")), () => Promise.resolve(flight(503))]) {
      const send = vi.fn().mockImplementationOnce(first).mockImplementationOnce(async () => flight());
      const p = fetchRsc(send, "/?area=knowledge&_rsc=x", RSC_INIT);
      await vi.advanceTimersByTimeAsync(RSC_RETRY_MS);
      const r = await p;
      expect(send).toHaveBeenCalledTimes(2);
      expect(wouldLoadPage(r)).toBe(false);
      expect(takeNavFailure()).toBeNull();                 // nothing that loads the page
    }
  });

  it("never retries an aborted request or an answer (4xx); records what would load the page", async () => {
    const abort = new AbortController();
    abort.abort();
    const err = Object.assign(new Error("aborted"), { name: "AbortError" });
    const send = vi.fn(async () => { throw err; });
    await expect(fetchRsc(send, "/?area=x&_rsc=1", { ...RSC_INIT, signal: abort.signal })).rejects.toBe(err);
    expect(send).toHaveBeenCalledTimes(1);

    const notFound = vi.fn(async () => new Response("<html>", { status: 404, headers: { "content-type": "text/html" } }));
    const r = await fetchRsc(notFound, "/?area=project&project_id=p1&_rsc=1", RSC_INIT);
    expect(notFound).toHaveBeenCalledTimes(1);
    expect(r.status).toBe(404);
    expect(takeNavFailure()).toMatchObject({ path: "/?area=project&project_id=p1", status: 404,
                                             contentType: "text/html", retried: false });
  });

  it("passes anything but a GET on as it is (a server action is never asked twice)", async () => {
    const send = vi.fn(async () => new Response("", { status: 503 }));
    const r = await fetchRsc(send, "/?area=x", { method: "POST", headers: { rsc: "1", "next-action": "a" } });
    expect(r.status).toBe(503);
    expect(send).toHaveBeenCalledTimes(1);
  });

  it("never asks again after a slow failure: retries do not stack behind a stall", async () => {
    const send = vi.fn(async () => { await new Promise((r) => setTimeout(r, RSC_NO_RETRY_AFTER_MS + 500)); return flight(504); });
    const p = fetchRsc(send, "/?area=observability&_rsc=s", RSC_INIT);
    await vi.advanceTimersByTimeAsync(RSC_NO_RETRY_AFTER_MS + 500 + RSC_RETRY_MS + 10);
    expect((await p).status).toBe(504);
    expect(send).toHaveBeenCalledTimes(1);
    expect(takeNavFailure()).toMatchObject({ status: 504, retried: false });
  });

  it("records a failure that stays after the retry, for the page that loads next", async () => {
    const send = vi.fn(async () => flight(502));
    const p = fetchRsc(send, "/?area=knowledge&_rsc=z", RSC_INIT);
    await vi.advanceTimersByTimeAsync(RSC_RETRY_MS);
    expect((await p).status).toBe(502);
    expect(takeNavFailure()).toMatchObject({ path: "/?area=knowledge", status: 502, retried: true });
    expect(takeNavFailure()).toBeNull();                    // read once
  });
});

describe("through the console's fetch wrapper", () => {
  afterEach(() => { vi.unstubAllGlobals(); });

  it("the router's request is retried; a prefetch and an ordinary read are not", async () => {
    vi.resetModules();
    const calls: string[] = [];
    let fail = true;
    vi.stubGlobal("fetch", vi.fn(async (u: RequestInfo | URL) => {
      calls.push(String(u));
      if (fail) { fail = false; return new Response("", { status: 503 }); }
      return flight();
    }));
    const px = await import("../lib/px-cache");
    px.watchWrites();
    const r = await fetch("/?area=knowledge&_rsc=a", { headers: { rsc: "1" } });
    expect(r.ok).toBe(true);
    expect(calls).toHaveLength(2);
    fail = true;
    const pre = await fetch("/?area=knowledge&_rsc=b", { headers: { rsc: "1", "next-router-prefetch": "1" } });
    expect(pre.status).toBe(503);                          // Next handles its own prefetch
    fail = true;
    const read = await fetch("/v1/x");
    expect(read.status).toBe(503);
    expect(calls).toHaveLength(4);
  });
});

describe("the shell's own page loads are a closed list", () => {
  it("names each one; a new one fails here", () => {
    const shell = readFileSync(join(__dirname, "../app/ConsoleShell.tsx"), "utf8")
      .replace(/\/\*[\s\S]*?\*\//g, "").replace(/(^|[^:])\/\/.*$/gm, "$1");
    const sites = [...shell.matchAll(/window\.location\.(assign|replace|reload)\(([^)]*)\)|window\.location\.href\s*=\s*([^;]+);/g)]
      .map((m) => m[0]);
    expect(sites).toEqual([
      'window.location.href = "/?pick=1";',                  // no organization: the picker
      "window.location.assign(asked.href)",                   // the watchdog's one page load (20 s)
      "window.location.assign(`/${addHref(kind)",             // Search's Add MCP/skill from a route page
      "window.location.assign(ROUTE_AREAS[active]!)",         // the Identity route
      "window.location.assign(softPending)",                  // the person's own "Open it as a new page"
      "window.location.reload()",                             // the person's own "Reload the page"
    ]);
    // The watchdog is the only one a soft move can reach by itself, and it waits SOFT_RELOAD_MS.
    const watchdog = shell.slice(shell.indexOf("const checkSoftMove"), shell.indexOf("const checkSoftMove") + 1400);
    expect(watchdog).toContain("window.location.assign(asked.href)");
    expect(watchdog).toContain('step === "reload"');
  });
});
