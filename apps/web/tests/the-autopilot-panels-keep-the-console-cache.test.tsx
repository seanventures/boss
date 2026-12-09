// @vitest-environment happy-dom
/**
 * Mounting Focused agents or the Process manager never ends the console's kept answers (review of
 * #506). Both loaded through server actions — POSTs, which lib/px-cache.ts must count as writes —
 * so each mount emptied every kept answer and undid the stale-while-revalidate speed-up. They read
 * with GETs through the /v1 proxy now. Breaks if either goes back to a non-GET read, or if a
 * failed read stops saying so in its words.
 */
import React, { act, useState } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { $, mountAs, stubFetch, unmount, type Call } from "./_helpers/multirepo-fixtures";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ refresh: vi.fn(), push: vi.fn(), replace: vi.fn() }),
  useSearchParams: () => new URLSearchParams(window.location.search),
  usePathname: () => "/",
}));

// THE BROWSER'S RULE, HERE: the press relay is a server action, and React refuses a browser
// function handed to it. In vitest it would be a plain function and hide the mistake.
const relay = vi.hoisted(() => ({ calls: 0 }));
vi.mock("../app/press-relay", () => ({
  runPressedAction: async () => {
    relay.calls += 1;
    throw new Error("Client Functions cannot be passed directly to Server Functions");
  },
}));

const cache = await import("../lib/px-cache");
const { FocusedAgents } = await import("../app/focused-agents-ui");
const { ProcessManager } = await import("../app/process-manager-ui");
const { readProcessManager } = await import("../lib/console-reads");

const keptKeys = () => Object.keys(window.sessionStorage).filter((k) => k.startsWith("boss.px1:"));
let calls: Call[];
beforeEach(() => {
  relay.calls = 0;
  cache.resetPxCache();
  window.sessionStorage.clear();
  calls = stubFetch((c) => (c.path === "/v1/projects/summary" ? { body: { items: [] } }
    : c.path === "/v1/focused-agents" ? { body: { items: [] } }
    : c.path === "/v1/process-manager" ? { body: { api_reachable: true, proposals: [] } } : undefined));
});
afterEach(() => { unmount(); vi.unstubAllGlobals(); });

it.each([
  ["Focused agents", () => <FocusedAgents projectId="p1" actor="ceo" />],
  ["the Process manager", () => <ProcessManager projectId="p1" actor="ceo" />],
])("mounting %s keeps every kept answer", async (_name, panel) => {
  function Console() {
    const [on, setOn] = useState(false);
    return <>{on ? panel() : null}<button type="button" data-testid="open-panel" onClick={() => setOn(true)} /></>;
  }
  await mountAs(<Console />, "owner");                   // one signed-in console: reads are kept
  await cache.pxGet("/v1/projects/summary");
  expect(keptKeys()).toHaveLength(1);
  await act(async () => { $("[data-testid=open-panel]")!.click(); });
  for (let i = 0; i < 6; i += 1) await act(async () => { await new Promise((r) => setTimeout(r, 0)); });
  expect(calls.some((c) => c.path === "/v1/focused-agents" || c.path === "/v1/process-manager")).toBe(true);
  // Through the real UI call path (callRead), never the press relay a browser would refuse.
  expect(relay.calls).toBe(0);
  expect(document.body.textContent ?? "").not.toMatch(/Client Functions|unavailable/i);
  expect(calls.filter((c) => c.method !== "GET")).toEqual([]);
  expect(cache.cachedPx("/v1/projects/summary")).not.toBeNull();
  expect(keptKeys().some((k) => k.endsWith("/v1/projects/summary"))).toBe(true);
});

it("a read that fails still says so in the panel's own words", async () => {
  stubFetch(() => ({ status: 503, body: {} }));
  expect(await readProcessManager("p1")).toEqual({ ok: false, status: 503, error: "Process manager runtime is unavailable." });
  expect(await readProcessManager(" ")).toEqual({ ok: false, error: "project_id is required." });
});

it("their loads are GETs, never server actions (a server action is a POST the watcher counts as a write)", async () => {
  const { codeOnly } = await import("./_helpers/source");
  for (const [file, read] of [["app/focused-agents-ui.tsx", "readFocusedAgents("], ["app/process-manager-ui.tsx", "readProcessManager("]]) {
    const code = codeOnly(file);
    expect(code, file).toContain(`callRead(${read.replace("(", "")}, "autopilot:read")`);
    expect(code, file).not.toMatch(/callAction\(load[A-Za-z]*Action/);
  }
});
