// @vitest-environment happy-dom
/**
 * AN IDLE PAGE POLLS WITHIN ITS BUDGET (console perf audit 2027-01-01).
 *
 * Every console page carries the top bar: the presence pill (GET /v1/agents/live, every 4 s),
 * the infra strip (GET /v1/infra/storage/incidents/current, every 10 s) and the project strip
 * (every 30 s, hidden or not): 23 reads a minute on a page nobody touched, each queuing behind
 * the page's own reads in the API. They now follow the browser's one event stream (a row asks
 * at once; a slow safety read catches the rest) and poll at 20-30 s only while it is down; a
 * hidden tab reads nothing.
 *
 * Mounted here: the shell's three pollers as ConsoleShell mounts them, with no event stream (a
 * test DOM has no EventSource: the fallback cadence, the worst case), over 60 s.
 */
import React, { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ refresh: vi.fn(), push: vi.fn(), replace: vi.fn(), prefetch: vi.fn() }),
  useSearchParams: () => new URLSearchParams(), usePathname: () => "/",
}));
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const { useAttention, useLivePresence, resetLiveStores } = await import("../lib/agents-live");
const { InfraIncidentProvider, useInfraIncident } = await import("../lib/infra-storage");
const { ProjectStrip } = await import("../app/project-strip");
const { setConsoleLive } = await import("../lib/console-live");

/** The most the top bar may read in a minute on an idle, visible page. */
const BUDGET_PER_MINUTE = 10;

let root: Root | null = null;
let host: HTMLElement | null = null;
let calls: string[] = [];
let hiddenNow = false;

function TopBar() {
  useAttention("p1");
  useLivePresence("p1");
  useInfraIncident("p1");
  return <ProjectStrip projectId="p1" area="overview" chip />;
}

async function mountShell() {
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
  await act(async () => root!.render(<InfraIncidentProvider projectId="p1"><TopBar /></InfraIncidentProvider>));
}

async function openFor(ms: number) {
  for (let t = 0; t < ms; t += 1000) await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
}

beforeEach(() => {
  vi.useFakeTimers();
  calls = [];
  hiddenNow = false;
  Object.defineProperty(document, "visibilityState", { configurable: true, get: () => (hiddenNow ? "hidden" : "visible") });
  Object.defineProperty(document, "hidden", { configurable: true, get: () => hiddenNow });
  setConsoleLive(true);
  vi.stubGlobal("fetch", vi.fn(async (input: unknown) => {
    calls.push(String(input));
    return Response.json({ items: [], incidents: [], projects: [] });
  }));
});
afterEach(() => {
  act(() => root?.unmount());
  host?.remove();
  root = null; host = null;
  resetLiveStores();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

const reads = () => calls.filter((u) => u.startsWith("/v1/") || u.startsWith("/api/"));

describe("the top bar on an idle page", () => {
  it(`reads at most ${BUDGET_PER_MINUTE} times in 60 s (was 23: every 4 s, 10 s and 30 s)`, async () => {
    await mountShell();
    await openFor(59_000);   // one minute: [0 s, 60 s)
    expect(reads().length, reads().join("\n")).toBeLessThanOrEqual(BUDGET_PER_MINUTE);
    // And it still reads: the pill and the strip are not frozen.
    expect(reads().some((u) => u.startsWith("/v1/agents/live"))).toBe(true);
    expect(reads().some((u) => u.startsWith("/v1/infra/storage/incidents/current"))).toBe(true);
  });

  it("a hidden tab reads nothing, and coming back reads at once", async () => {
    await mountShell();
    await openFor(2_000);
    hiddenNow = true;
    await act(async () => { document.dispatchEvent(new Event("visibilitychange")); });
    const before = reads().length;
    await openFor(120_000);
    expect(reads().length - before, reads().slice(before).join("\n")).toBe(0);
    hiddenNow = false;
    await act(async () => { document.dispatchEvent(new Event("visibilitychange")); });
    await openFor(1_000);
    expect(reads().slice(before).some((u) => u.startsWith("/v1/agents/live"))).toBe(true);
  });
});
