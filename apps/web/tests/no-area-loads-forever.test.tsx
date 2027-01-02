// @vitest-environment happy-dom
/**
 * NO AREA LOADS FOREVER (operator, 2027-01-02: the run page
 * `?area=delivery_workflows&wfr=wfr_…&tab=runs&page=full&from=work` "loads forever").
 *
 * A console read the API never answered left its area on "Loading…" with nothing to press. Every
 * same-origin GET the console sends now has a deadline for its answer to begin (lib/px-cache.ts
 * READ_TIMEOUT_MS), and an area whose read fails, times out, or answers 4xx/5xx draws its error
 * state with Retry (components/area-load-error.tsx), never a spinner.
 *
 * Breaks if a hung read is not aborted by its deadline, if the run page stays on "Loading" past it,
 * if a 4xx or 5xx is drawn as loading, if Retry does not read again, or if the deadline cuts off a
 * streamed reply or a caller's own signal.
 */
import React, { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../app/workflows/studio-parts", () => import("./_helpers/studio-parts-stub"));

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
const cache = await import("../lib/px-cache");
const { DeliveryWorkflows } = await import("../app/delivery-workflows-ui");

/** The deadline in this test; the page must show its error within DEADLINE + SLACK. */
const DEADLINE_MS = 300;
const SLACK_MS = 2_000;

const RUN = {
  id: "wfr_page", status: "running", standing: "working", workflow_key: "standard_product_delivery",
  workflow_name: "Standard Product Delivery", version: 1, step_count: 1, steps_done: 0,
  current_step: "build", waiting_on: null, blocked_reason: null, error: null, updated_at: null,
  input: { title: "Word of the Day" }, finished: false, actions: [],
  steps: [{ step_id: "build", kind: "capability", status: "running", capability: "build",
            output: {}, evidence: [], error: null, approval: {}, due_at: null,
            timeout_applied: null, attempt: 1, started_at: null, completed_at: null }],
};
const VIEWS: Record<string, unknown> = {
  capabilities: { capabilities: [], blocks: [], manual_approval_risk_floor: 2 },
  catalogue: { items: [] }, installed: { items: [] },
  custom_steps: { steps: [], bindable: { skills: [], mcp_servers: [] } },
  schedules: { schedules: [] },
};

/** How the runs read answers: never (until aborted), with a status, or with the run. */
let runs: "hang" | number | "ok" = "ok";
let runReads = 0;
let root: Root | null = null;
let host: HTMLElement | null = null;

function hang(init?: RequestInit): Promise<Response> {
  return new Promise((_resolve, reject) => {
    init?.signal?.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")));
  });
}

beforeEach(() => {
  runs = "ok"; runReads = 0;
  cache.resetPxCache();
  cache.setReadTimeoutForTests(DEADLINE_MS);
  window.history.replaceState(null, "", "/?area=delivery_workflows&wfr=wfr_page&tab=runs&page=full&from=work");
  vi.stubGlobal("fetch", vi.fn(async (input: unknown, init?: RequestInit) => {
    const method = (init?.method ?? "GET").toUpperCase();
    if (method !== "GET") return Response.json({ ok: true, requeued: [] });
    const view = new URL(String(input), "http://localhost").searchParams.get("view") ?? "";
    if (view === "runs") {
      runReads += 1;
      if (runs === "hang") return hang(init);
      if (typeof runs === "number") return Response.json({ error: `API returned ${runs}` }, { status: runs });
      return Response.json({ runs: [RUN] });
    }
    return Response.json(VIEWS[view] ?? {});
  }));
});

afterEach(() => {
  act(() => root?.unmount());
  host?.remove();
  root = null; host = null;
  cache.setReadTimeoutForTests();
  vi.unstubAllGlobals();
});

async function mount() {
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
  await act(async () => root!.render(<DeliveryWorkflows projectId="word-of-the-day" actor="ceo" />));
}

async function waitFor(testId: string, withinMs: number): Promise<number> {
  const started = Date.now();
  while (Date.now() - started < withinMs) {
    if (host?.querySelector(`[data-testid="${testId}"]`)) return Date.now() - started;
    await act(async () => { await new Promise((r) => setTimeout(r, 25)); });
  }
  throw new Error(`${testId} did not show within ${withinMs} ms; the page shows: ${host?.textContent?.slice(0, 160)}`);
}

describe("the run page, when its read does not come back", () => {
  it("shows the error state with Retry within the deadline, and Retry reads again", async () => {
    runs = "hang";
    await mount();
    const took = await waitFor("dw-error", DEADLINE_MS + SLACK_MS);
    expect(took).toBeLessThan(DEADLINE_MS + SLACK_MS);
    expect(host!.querySelector('[data-testid="dw-loading"]')).toBeNull();
    expect(host!.querySelector('[data-testid="dw-error"]')!.textContent).toMatch(/did not answer/);
    const reads = runReads;
    runs = "ok";
    await act(async () => { host!.querySelector<HTMLButtonElement>('[data-testid="dw-error-retry"]')!.click(); });
    await waitFor("run-full-page", SLACK_MS);
    expect(runReads).toBeGreaterThan(reads);
  });

  for (const status of [404, 422, 500, 503]) {
    it(`answers ${status} with the error state, not a spinner`, async () => {
      runs = status;
      await mount();
      await waitFor("dw-error", SLACK_MS);
      expect(host!.querySelector('[data-testid="dw-error-retry"]')).not.toBeNull();
    });
  }
});

describe("the console's read deadline", () => {
  it("aborts a same-origin read whose answer never begins", async () => {
    runs = "hang";
    cache.watchWrites();
    const started = Date.now();
    await expect(fetch("/api/delivery-workflows?view=runs")).rejects.toMatchObject({ name: "TimeoutError" });
    expect(Date.now() - started).toBeLessThan(DEADLINE_MS + SLACK_MS);
  });

  it("leaves a streamed reply and a caller's own signal alone", async () => {
    const seen: Array<AbortSignal | null | undefined> = [];
    vi.stubGlobal("fetch", vi.fn(async (_input: unknown, init?: RequestInit) => {
      seen.push(init?.signal);
      return new Response("ok");
    }));
    cache.watchWrites();
    await fetch("/api/agent-turn", { headers: { Accept: "text/event-stream" } });
    const own = new AbortController();
    await fetch("/api/delivery-workflows?view=runs", { signal: own.signal });
    await fetch("/api/delivery-workflows?view=runs");
    expect(seen[0]).toBeUndefined();
    expect(seen[1]).toBe(own.signal);
    expect(seen[2]).toBeInstanceOf(AbortSignal);
  });
});
