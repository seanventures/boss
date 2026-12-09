// @vitest-environment happy-dom
/**
 * EVERY WRITE ENDS THE KEPT ANSWERS, AND NO WRITER HAS TO REMEMBER IT (review of #505).
 *
 * lib/px-cache.ts keeps each read's last answer and draws it first (after a page load, from this
 * tab's storage). An answer read before a write must never be drawn as current after it: Start
 * now, then Runs, must not show the list without the new run as "ready". Asking each writer to
 * announce `boss:changed` left ~180 that never did (Start now, onboarding, answer cards, server
 * actions), so the console's fetch is watched instead: any successful same-origin request that is
 * not a read ends every kept answer.
 *
 * Breaks if the real Start now press leaves a pre-Start Runs answer to seed from, if a failed or
 * cross-origin request or a read ends them, if a replaced fetch is not watched, or if client code
 * writes through a transport that bypasses the watched fetch (XHR, a beacon, a fetch captured
 * before px-cache wrapped it).
 */
import React, { act } from "react";
import { readdirSync, readFileSync, statSync } from "node:fs";
import { join } from "node:path";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ refresh: vi.fn(), push: vi.fn(), replace: vi.fn() }),
  useSearchParams: () => new URLSearchParams(window.location.search),
  usePathname: () => "/",
}));
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

import {
  FX_DEPLOYMENTS, FX_HEALTH, FX_KNOWLEDGE, FX_ONBOARDING, FX_OVERVIEW as FX_OVERVIEW_V2, FX_RUNS,
  FX_SETTINGS, FX_SUMMARY, FX_WORK,
} from "../lib/project-experience-fixtures";
import { ProjectPage } from "../app/projects/project-page";
import { PX_PATHS } from "../lib/project-experience";
import * as cache from "../lib/px-cache";
import { codeOnly } from "./_helpers/source";
import { mountAs, stubFetch, tid, unmount, type Call } from "./_helpers/multirepo-fixtures";

const FX_OVERVIEW = FX_OVERVIEW_V2;  // the page with its Runs tab (BOSSAPP-1575)
const P = "helpdesk-ai-demo";
const settle = async (n = 8) => { for (let i = 0; i < n; i++) await act(async () => { await new Promise((r) => setTimeout(r, 0)); }); };
const press = async (el: Element | null) => { if (!el) throw new Error("nothing to press"); await act(async () => { (el as HTMLElement).click(); }); await settle(); };
const keptKeys = () => Object.keys(window.sessionStorage).filter((k) => k.startsWith("boss.px1:"));

function engine(): Call[] {
  return stubFetch((c) => {
    if (c.method !== "GET") return { body: { ok: true, run_id: "wfr_new" } };
    if (c.path === "/v1/projects/summary") return { body: FX_SUMMARY };
    if (c.path === `/v1/projects/${P}/runs`) return { body: FX_RUNS };
    const m = c.path.match(/^\/v1\/projects\/([^/]+)\/(overview|work|knowledge|deployments|onboarding|settings|health)$/);
    if (m) {
      return { body: ({ overview: FX_OVERVIEW, work: FX_WORK, knowledge: FX_KNOWLEDGE, deployments: FX_DEPLOYMENTS,
                        onboarding: { ...FX_ONBOARDING, state: "ready" }, settings: FX_SETTINGS, health: FX_HEALTH } as Record<string, unknown>)[m[2]] };
    }
    return undefined;
  });
}

beforeEach(() => {
  cache.resetPxCache();
  window.sessionStorage.clear();
});
afterEach(() => {
  unmount();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("the real Start now press", () => {
  it("leaves no pre-Start answer to seed from: Runs asks again, never draws the old list as ready", async () => {
    const calls = engine();
    window.history.replaceState(null, "", `/?org=org_1&project_id=${P}&area=project&tab=work`);
    await mountAs(<ProjectPage projectId={P} actor="ceo" orgId="org_1" />, "owner");
    await settle();
    // What a Runs visit would seed from, read and kept before Start (the tab's own read).
    const runsUrl = PX_PATHS.runs(P, { limit: 20 });
    await cache.pxGet(runsUrl);
    expect(cache.cachedPx(runsUrl)).not.toBeNull();
    expect(keptKeys().length).toBeGreaterThan(0);

    await press(tid("px-work-f-planned"));
    await press(tid("px-work-start-wi_email"));                 // the real control, its real write
    const start = calls.find((c) => c.method === "POST");
    expect(start, "Start now sent its write").toBeTruthy();

    // No URL seeds an answer from before Start, in memory or in this tab's storage.
    expect(cache.cachedPx(runsUrl)).toBeNull();
    expect(cache.cachedPx(PX_PATHS.summary())).toBeNull();
    expect(keptKeys().filter((k) => k.includes("/runs"))).toEqual([]);
    // And opening Runs asks the engine again.
    const before = calls.filter((c) => c.method === "GET" && c.path === `/v1/projects/${P}/runs`).length;
    await press(tid("px-tab-runs"));
    expect(calls.filter((c) => c.method === "GET" && c.path === `/v1/projects/${P}/runs`).length).toBeGreaterThan(before);
  });
});

describe("which answered requests end the kept answers", () => {
  const ok = { ok: true }, failed = { ok: false };
  it("a same-origin write that succeeded: a /v1 or /api write, a server action", () => {
    expect(cache.endsKeptAnswers("/v1/projects/p/work", { method: "POST" }, ok)).toBe(true);
    expect(cache.endsKeptAnswers("/api/delivery-workflows", { method: "DELETE" }, ok)).toBe(true);
    expect(cache.endsKeptAnswers("", { method: "POST", headers: { "Next-Action": "a1" } }, ok)).toBe(true);
    expect(cache.endsKeptAnswers(new Request(`${window.location.origin}/v1/x`, { method: "PATCH" }), undefined, ok)).toBe(true);
  });
  it("never a read, a refusal, or another origin", () => {
    expect(cache.endsKeptAnswers("/v1/projects/summary", undefined, ok)).toBe(false);
    expect(cache.endsKeptAnswers("/v1/projects/summary", { method: "HEAD" }, ok)).toBe(false);
    expect(cache.endsKeptAnswers("/v1/projects/p/work", { method: "POST" }, failed)).toBe(false);
    expect(cache.endsKeptAnswers("https://github.com/acme/x", { method: "POST" }, ok)).toBe(false);
  });
});

describe("the watched fetch", () => {
  it("a fetch replaced later is watched too, and its write ends the kept answers", async () => {
    cache.setPxCacheScope("prn_operator");
    stubFetch((c) => (c.method === "GET" ? { body: { v: 1 } } : c.path.endsWith("/refused") ? { status: 403, body: {} } : { body: {} }));
    await cache.pxGet("/v1/projects/summary");                  // the replaced fetch is wrapped here
    expect(keptKeys()).toHaveLength(1);
    await fetch("/v1/refused", { method: "POST" });             // a refusal changes nothing
    expect(keptKeys()).toHaveLength(1);
    await fetch("/v1/anything", { method: "POST" });            // any write that succeeded
    expect(keptKeys()).toEqual([]);
    expect(cache.cachedPx("/v1/projects/summary")).toBeNull();
  });

  it("the identity read gate wrapping it later is the same transport: kept reads stay", async () => {
    cache.setPxCacheScope("prn_operator");
    stubFetch(() => ({ body: { v: 1 } }));
    await cache.pxGet("/v1/projects/summary");
    expect(keptKeys()).toHaveLength(1);
    const { installReadGate } = await import("../lib/identity/read-gates");
    delete (window as { __bossReadGate?: true }).__bossReadGate;
    installReadGate();
    expect(cache.cachedPx("/v1/projects/summary")).not.toBeNull();
    await cache.pxGet("/v1/projects/summary");
    expect(keptKeys()).toHaveLength(1);
    // and a write through the gate is still watched
    await fetch("/v1/anything", { method: "POST" });
    expect(keptKeys()).toEqual([]);
  });

  it("a change shares ONE fresh request among the readers that re-ask, never a pre-change one", async () => {
    let n = 0;
    vi.stubGlobal("fetch", vi.fn(async () => { n += 1; return new Response("{}", { status: 200 }); }));
    const old = cache.pxGet("/v1/projects/summary");
    cache.pxChanged();
    const a = cache.pxGet("/v1/projects/summary", { fresh: true });
    const b = cache.pxGet("/v1/projects/summary", { fresh: true });
    const c = cache.pxGet("/v1/projects/summary");
    expect(a).toBe(b);
    expect(c).toBe(a);
    expect(a).not.toBe(old);
    expect(n).toBe(2);
    await Promise.all([old, a]);
  });

  it("someone signing in never keeps another person's reads in this tab", () => {
    window.sessionStorage.setItem("boss.px1:prn_other:/v1/projects/summary", JSON.stringify({ body: {}, at: Date.now() }));
    window.sessionStorage.setItem("boss.px1:prn_me:/v1/projects/summary", JSON.stringify({ body: {}, at: Date.now() }));
    cache.setPxCacheScope("prn_me");
    expect(keptKeys()).toEqual(["boss.px1:prn_me:/v1/projects/summary"]);
  });
});

// ── the class stays closed ────────────────────────────────────────────────────────────────────

/** Files that legitimately hold a fetch of their own, and why each cannot bypass the watcher. */
const ALLOWED: Record<string, string> = {
  "lib/identity/read-gates.ts": "wraps window.fetch at call time (after px-cache): the watcher is inside it",
  "lib/feed-cache.ts": "server-side feed cache (page render), never the browser's writes",
  "lib/identity/server-fetch.ts": "server-side fetch for the page render, never the browser's writes",
  "lib/px-cache.ts": "the watcher itself",
};

function sources(dir: string, out: string[] = []): string[] {
  for (const name of readdirSync(dir)) {
    const path = join(dir, name);
    if (name === "node_modules" || name.startsWith(".")) continue;
    if (statSync(path).isDirectory()) sources(path, out);
    else if (/\.(ts|tsx)$/.test(name) && !/\.test\./.test(name)) out.push(path);
  }
  return out;
}

it("no client code writes around the watched fetch (XHR, beacons, a captured fetch)", () => {
  const offenders: string[] = [];
  for (const file of ["app", "lib", "components"].flatMap((d) => sources(d))) {
    if (file in ALLOWED || file.startsWith("app/api/") || file.startsWith("app/v1/")) continue;  // server routes
    const code = codeOnly(file);
    // A default parameter (`fetcher: typeof fetch = fetch`) reads the global at CALL time, so it
    // is the watched fetch; a module- or closure-level copy taken earlier would not be.
    if (/\bXMLHttpRequest\b|\bsendBeacon\s*\(|\bfetch\.bind\s*\(|\b(const|let|var)\s+\w+\s*(:[^=]+)?=\s*(window\.|globalThis\.)?fetch\s*;/.test(code)) {
      offenders.push(file);
    }
  }
  expect(offenders, "write through the console's fetch (lib/px-cache.ts watches it), or say why here").toEqual([]);
});

it("the watcher loads with the console: the identity provider imports px-cache", () => {
  expect(readFileSync("components/identity/identity-provider.tsx", "utf8")).toContain('from "../../lib/px-cache"');
  expect(codeOnly("lib/px-cache.ts")).toMatch(/\nwatchWrites\(\);/);
});
