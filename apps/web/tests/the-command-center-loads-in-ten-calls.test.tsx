// @vitest-environment happy-dom
/**
 * THE COMMAND CENTER LOADS IN AT MOST TEN CALLS (console perf audit 2027-01-01, finding 8).
 *
 * The audit counted 133-142 browser reads in the Command Center's first 20 s on the laptop
 * install: every panel polled its own endpoint, the view was read twice (UTC, then the viewer's
 * zone), the Ask BOSS composer read four catalogues nobody had opened, and closed or
 * below-the-fold shelves read theirs anyway. The fix is one aggregate read
 * (GET /v1/command-center/view?include=…) that carries the panels' data, lazy shelves, and no
 * per-item reads.
 *
 * This mounts the overview section as page.tsx does (BuildHome, the check-in, the KG lifecycle
 * card, the Command Center with its Ask BOSS composer, seeded from the server's first paint) and
 * counts every fetch it makes over 20 s of the page being open and Live.
 */
import React, { act } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { mount, settle, unmount } from "./_helpers/live-render";
import { apps, view } from "./_helpers/command-center-view-fixture";
import { setConsoleLive } from "../lib/console-live";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ refresh: vi.fn(), push: vi.fn(), replace: vi.fn(), prefetch: vi.fn() }),
  useSearchParams: () => new URLSearchParams(), usePathname: () => "/",
}));
vi.mock("../app/command-center/actions", () => ({ cleanUpOldAction: async () => ({ ok: true }) }));
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
(globalThis as { React?: typeof React }).React = React;

const { CommandCenter } = await import("../app/command-center-ui");
const { AskBossHero } = await import("../app/ask-boss-hero");
const { BuildHome } = await import("../app/build-home");
const { CheckinCard } = await import("../app/improve/checkin-card");
const { KgLifecycleCard } = await import("../app/knowledge/kg-lifecycle");
const { viewerZone } = await import("../lib/command-center-view");

/** The most reads the Command Center may make in its first 20 s (audit target). */
const BUDGET = 10;

let calls: string[] = [];

function stubFetch() {
  calls = [];
  vi.stubGlobal("fetch", vi.fn(async (input: unknown) => {
    const url = String(input);
    calls.push(url);
    const json = (body: unknown, etag?: string) => new Response(JSON.stringify(body), {
      status: 200, headers: { "content-type": "application/json", ...(etag ? { etag } : {}) } });
    if (url.startsWith("/v1/command-center/view")) return json(page(), "\"cc-1\"");
    if (url.startsWith("/v1/factory/apps")) return json(apps(), "\"a1\"");
    if (url.startsWith("/v1/knowledge/setup")) return json({ steps: [], has_code: false });
    // Anything else: the API is up but has nothing for it (a reader must cope; its cadence holds).
    return new Response(JSON.stringify({ detail: "not in this test" }), { status: 503 });
  }));
}

/** The view as the API answers `include=apps,ambient,blockers,resources`. */
function page() {
  return { ...view(), etag: "\"cc-1\"", infra_incident: null, apps: apps(),
           ambient: { items: [], counts: { needs_you: 0, running: 0 } }, environment_blockers: [],
           resources: { level: "ok", reasons: [], machine: { MemTotal: 8192, MemAvailable: 4096 } } };
}

/** A real browser's observer: it reports at once, and what is under the fold is not in view. */
class BelowTheFold {
  private readonly cb: IntersectionObserverCallback;
  constructor(cb: IntersectionObserverCallback) { this.cb = cb; }
  observe(target: Element) {
    queueMicrotask(() => this.cb([{ target, isIntersecting: false, intersectionRatio: 0 } as unknown as IntersectionObserverEntry],
                                 this as unknown as IntersectionObserver));
  }
  unobserve() {}
  disconnect() {}
  takeRecords() { return []; }
}

type Seed = "rendered" | "streamed" | "none";

function overview(seed: Seed) {
  const projectId = "p1";
  return (
    <section className="ov-cc" data-area="overview" aria-label="Command center">
      <BuildHome modelReady projects={[{ id: projectId, name: "Shop" }]} />
      <CheckinCard projectId={projectId} actor="ceo" />
      <KgLifecycleCard projectId={projectId} actor="ceo" orgId="org_1" projectType="app" />
      <CommandCenter projectId={projectId} orgId="org_1" actor="ceo" viewer="ceo"
        initial={null} initialWire={seed === "rendered" ? page() : null} initialError={null} tz={viewerZone()}
        initialWireP={seed === "streamed" ? Promise.resolve({ wire: page(), everRan: true, error: null }) : null}
        composer={<AskBossHero projectId={projectId} actor="ceo" orgId="org_1" deploymentAvailable layout="hero" />} />
    </section>
  );
}

async function openFor(ms: number) {
  for (let t = 0; t < ms; t += 1000) {
    await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
  }
  await settle();
}

beforeEach(() => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  window.history.replaceState(null, "", "/?area=overview");
  setConsoleLive(true);
  try { window.localStorage.clear(); window.sessionStorage.clear(); } catch { /* none */ }
  stubFetch();
  vi.stubGlobal("IntersectionObserver", BelowTheFold);
  // A laid-out page: the Build box fills the first screen, everything after it is below.
  vi.spyOn(Element.prototype, "getBoundingClientRect").mockReturnValue(
    { top: 1300, left: 270, width: 980, height: 1, bottom: 1301, right: 1250, x: 270, y: 1300, toJSON: () => ({}) } as DOMRect);
});
afterEach(() => {
  unmount();
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  setConsoleLive(true);
});

describe("the Command Center's reads", () => {
  for (const seed of ["rendered", "streamed", "none"] as Seed[]) {
    it(`stays within ${BUDGET} calls over its first 20 s (first paint: ${seed})`, async () => {
      await mount(overview(seed));
      await openFor(20_000);
      const reads = calls.filter((u) => u.startsWith("/v1/") || u.startsWith("/api/"));
      // The list is in the message so a regression names what it added.
      expect(reads.length, reads.join("\n")).toBeLessThanOrEqual(BUDGET);
    });
  }

  it("reads the view in one zone only (never UTC first, then the viewer's)", async () => {
    await mount(overview("none"));
    await openFor(12_000);
    const zones = new Set(calls.filter((u) => u.startsWith("/v1/command-center/view"))
      .map((u) => new URL(u, "http://x").searchParams.get("tz")));
    expect([...zones]).toEqual([viewerZone()]);
  });
});
