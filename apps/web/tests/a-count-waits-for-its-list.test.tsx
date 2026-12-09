// @vitest-environment happy-dom
/**
 * A count waits for its list (UI re-walk 4, R4-5).
 *
 * While a list loads, the screen used to draw its count from the empty list it starts with:
 * "All 0 · Running 0 · … · Failed 0" on Runs for the five seconds the read took (the operator's
 * original screenshot), "0 commits" beside the commits skeleton, "From BOSS · 0 to add" beside
 * "Loading…". A zero before the first answer reads as "there is nothing", which is false.
 * lib/loaded-count.ts says a count only once its list has answered; these screens use it.
 *
 * Breaks if any of them draws a number before the first answer, or loses the number after it.
 */
import React, { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ refresh: vi.fn(), push: vi.fn(), replace: vi.fn() }),
  useSearchParams: () => new URLSearchParams(window.location.search),
  usePathname: () => "/",
}));
const shelf = vi.hoisted(() => ({ answer: null as null | (() => void) }));
vi.mock("../lib/workflow-api", async (orig) => ({
  ...(await orig<object>()),
  fetchLibraryShelf: () => new Promise((resolve) => {
    shelf.answer = () => resolve({ bossSamples: true, projects: [], items: [
      { source: "boss", publisher: "BOSS", version: "1.0", updated_at: null, installed: false, installed_version: null,
        update_available: null, waiting: [], published_here: false, needs: [], agents: [], tags: [], samples: [], rules: null,
        state: "ready", kind: "pack", fit_score: 0, id: "pk1", name: "API partner", icon: "plugs-connected", summary: "x",
        workflows: [{ key: "w1", name: "W1", description: "", steps: [] }] },
      { source: "boss", publisher: "BOSS", version: "1.0", updated_at: null, installed: false, installed_version: null,
        update_available: null, waiting: [], published_here: false, needs: [], agents: [], tags: [], samples: [], rules: null,
        state: "ready", kind: "pack", fit_score: 0, id: "pk2", name: "SRE", icon: "heartbeat", summary: "y",
        workflows: [{ key: "w2", name: "W2", description: "", steps: [] }] },
    ] });
  }),
}));
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

import { FX_DEPLOYMENTS, FX_HEALTH, FX_KNOWLEDGE, FX_ONBOARDING, FX_OVERVIEW, FX_RUNS, FX_SETTINGS, FX_SUMMARY, FX_WORK } from "../lib/project-experience-fixtures";
import { loadedCount, loadedCountWords } from "../lib/loaded-count";
import * as cache from "../lib/px-cache";

const P = "helpdesk-ai-demo";
const settle = async (n = 8) => { for (let i = 0; i < n; i++) await act(async () => { await new Promise((r) => setTimeout(r, 0)); }); };
let release: (() => void) | null = null;
let host: HTMLDivElement;
let root: Root;

beforeEach(() => {
  cache.resetPxCache();
  window.sessionStorage.clear();
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});
afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
  vi.unstubAllGlobals();
});

describe("the rule", () => {
  it("nothing before the first answer, the real number after it", () => {
    expect(loadedCount(0, false)).toBeNull();
    expect(loadedCount(undefined, true)).toBeNull();
    expect(loadedCount(0, true)).toBe(0);
    expect(loadedCountWords(0, false, "commit")).toBe("");
    expect(loadedCountWords(1, true, "commit")).toBe("1 commit");
    expect(loadedCountWords(5, true, "commit")).toBe("5 commits");
  });
});

describe("the screens", () => {
  it("Runs: no number on any filter while the runs are read; the counts once they answer", async () => {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const path = new URL(String(input), "http://console.test").pathname;
      const body = path === "/v1/projects/summary" ? FX_SUMMARY
        : path === `/v1/projects/${P}/runs` ? await new Promise((r) => { release = () => r(FX_RUNS); })
        : ({ overview: FX_OVERVIEW, work: FX_WORK, knowledge: FX_KNOWLEDGE, deployments: FX_DEPLOYMENTS,
             onboarding: { ...FX_ONBOARDING, state: "ready" }, settings: FX_SETTINGS, health: FX_HEALTH } as Record<string, unknown>)[path.split("/").pop()!]
          ?? {};
      return new Response(JSON.stringify(body), { status: 200, headers: { "content-type": "application/json" } });
    }));
    window.history.replaceState(null, "", `/?org=org_1&project_id=${P}&area=project&tab=runs`);
    const { ProjectPage } = await import("../app/projects/project-page");
    await act(async () => root.render(<ProjectPage projectId={P} actor="ceo" orgId="org_1" />));
    await settle();
    const filters = () => host.querySelector("[data-testid='px-runs-filters']")?.textContent ?? "";
    expect(filters()).toContain("All");
    expect(filters()).not.toMatch(/\d/);
    release?.();
    await settle();
    expect(filters()).toMatch(/All\s*\d+/);
  }, 30_000);

  it("Library: 'From BOSS' with no '0 to add' while the shelf is read; the number once it answers", async () => {
    const { BossPacks } = await import("../app/workflows/library-boss-packs");
    await act(async () => root.render(
      <BossPacks projectId={P} hasOwn examples={{}} onStart={() => {}} onOpen={() => {}} onLibraryChanged={() => {}} />));
    await settle();
    const head = () => host.querySelector("[data-testid='wf-boss-strip-head']")?.textContent ?? "";
    expect(head()).toContain("From BOSS");
    expect(head()).not.toMatch(/\d+ to add/);
    shelf.answer?.();
    await settle();
    expect(head()).toMatch(/2 to add/);
  });
});
