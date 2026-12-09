// @vitest-environment happy-dom
/**
 * The console's polled and mount-time loads are GETs, and every server-action POST is a write
 * (review of #506).
 *
 * The loads that went through server actions (the Shepherd's overview every 20 s, a deployment's
 * status every 4 s, a build's activity, a conversation, Metatron, agent processes) each emptied
 * every kept answer: a server action is a POST, and lib/px-cache.ts must count every POST as a
 * write. A "read claim" that let the next POST pass was unsound — a form write made during a slow
 * read took the claim and stale answers stayed drawn as current. So the loads read with GETs
 * (lib/console-reads.ts), in their actions' own words and refusal shapes, and every server-action
 * POST ends the kept answers. Only a writing GET's POST twin (`/load`) is known as a read, by its
 * path.
 *
 * Breaks if a load sends a POST, if a refusal stops reading as step-up / forbidden / consent to
 * callAction, if an action's words change, or if a write (a form action) during a slow read ever
 * leaves the kept answers in place.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { wantsStepUp, wasForbidden } from "../lib/identity/mirror";

const cache = await import("../lib/px-cache");
const reads = await import("../lib/console-reads");

type Route = { status?: number; body?: unknown };
let sent: { method: string; path: string }[];
function engine(answer: (path: string, method: string) => Route | undefined) {
  sent = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input instanceof Request ? input.url : input), window.location.href);
    const method = String(init?.method ?? "GET").toUpperCase();
    sent.push({ method, path: url.pathname });
    const a = answer(url.pathname, method) ?? { status: 404, body: { detail: "Not here" } };
    return new Response(JSON.stringify(a.body ?? {}), { status: a.status ?? 200, headers: { "content-type": "application/json" } });
  }));
}
const keptKeys = () => Object.keys(window.sessionStorage).filter((k) => k.startsWith("boss.px1:"));

beforeEach(() => {
  cache.resetPxCache();
  window.sessionStorage.clear();
  cache.setPxCacheScope("prn_operator");
});
afterEach(() => vi.unstubAllGlobals());

describe("every load reads with a GET, on its action's route", () => {
  it("never a POST (except a writing GET's twin), and the same paths the actions read", async () => {
    engine(() => ({ body: { ok: true, calls: [], items: [] } }));
    await reads.readShepherdOverview("p1");
    await reads.readDeployment("dep_1");
    await reads.readDeliveryDefaults();
    await reads.readRefs("acme", "app");
    await reads.readMeetingEvidence("mtg_1", "p1");
    await reads.readConversationMessages("thr_1", "p1", "ceo");
    await reads.readAgentProcessRuns("p1");
    await reads.readAgentProcessRun("p1", "apr_1");
    await reads.readMetatronTheater("p1", "ceo");
    await reads.readQaBenchmarkReport("qa_1");
    await reads.readCodeTaskActivity("crun_1");
    await reads.readFocusedAgents("p1");
    await reads.readProcessManager("p1");
    expect(sent.filter((s) => s.method !== "GET")).toEqual([]);
    expect(sent.map((s) => s.path)).toEqual([
      "/v1/shepherd/overview", "/v1/delivery/deployments/dep_1", "/v1/delivery/defaults",
      "/v1/delivery/repos/acme/app/refs", "/v1/meetings/mtg_1/evidence", "/v1/agent/threads/thr_1/transcript",
      "/v1/agent-processes/runs", "/v1/agent-processes/runs/apr_1", "/v1/metatron/theater",
      "/v1/qa/benchmark-apps/runs/qa_1/report", "/v1/code-tasks/crun_1/activity", "/v1/focused-agents",
      "/v1/process-manager",
    ]);
  });

  it("a writing GET goes to its POST twin, and that twin ends no kept answer", async () => {
    engine((path) => (path === "/v1/projects/summary" ? { body: { items: [] } } : { body: { ok: true } }));
    await cache.pxGet("/v1/projects/summary");
    expect(keptKeys()).toHaveLength(1);
    await reads.readMetatronCaptainSession("p1", "ceo");
    await reads.readAgentProcessTemplates("p1");
    expect(sent.filter((s) => s.method === "POST").map((s) => s.path))
      .toEqual(["/v1/metatron/session/load", "/v1/agent-processes/templates/load"]);
    expect(keptKeys()).toHaveLength(1);
  });
});

describe("only the console's own twin call is a read; a real write on a /load path is a write", () => {
  it("POST /v1/ambient/demo/load (Agent ops' Load demo) ends the kept answers", async () => {
    engine((path) => (path === "/v1/projects/summary" ? { body: { items: [] } } : { body: { ok: true } }));
    await cache.pxGet("/v1/projects/summary");
    expect(keptKeys()).toHaveLength(1);
    await fetch("/v1/ambient/demo/load", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
    expect(keptKeys()).toEqual([]);
  });
});

describe("refusals and words are the actions' own", () => {
  it("step-up and forbidden reach callAction as data.identity; consent as data.consent", async () => {
    engine((path) => (path.includes("deployments") ? { status: 401, body: { error: "step_up_required" } }
      : path.includes("shepherd") ? { status: 403, body: { error: "forbidden", permission: "autopilot:read" } }
      : { status: 409, body: { error: "consent_required", consent: { grant: "github:write", why: "x" } } }));
    expect(wantsStepUp(await reads.readDeployment("dep_1"))).toBe(true);
    expect(wasForbidden(await reads.readShepherdOverview("p1"))).toBe(true);
    const consent = await reads.readConversationMessages("thr_1", "p1", "ceo");
    expect(consent.ok).toBe(false);
    expect(consent.error).toBe("Needs your consent");
  });

  it("each failure says what its action said", async () => {
    engine(() => ({ status: 500, body: { detail: "the planner is down" } }));
    expect(await reads.readDeployment("dep_1")).toEqual({ error: "500" });
    expect(await reads.readShepherdOverview("p1")).toEqual({ error: "overview 500" });
    expect((await reads.readAgentProcessRuns("p1")).error).toBe("the planner is down");
    expect((await reads.readConversationMessages("t", "p1", "ceo")).error).toBe("the planner is down");
    expect(await reads.readQaBenchmarkReport("qa_1")).toBeNull();
    expect(await reads.readCodeTaskActivity("crun_1")).toEqual([]);
    expect(await reads.readMeetingEvidence("m", "p1")).toEqual({ ok: false, phase_timeline: [], artifact_links: [] });
    expect(await reads.readAgentProcessRun("p1", " ")).toEqual({ ok: false, error: "run id is required." });
  });
});

describe("callRead answers a refusal as callAction does, without the press relay", () => {
  it("step-up: confirms, then reads once more; forbidden: refreshes the mirror", async () => {
    const { callRead } = await import("../lib/call-action");
    const { installMirror } = await import("../lib/identity/mirror");
    const stepUp = vi.fn(async () => true);
    const refresh = vi.fn(async () => {});
    installMirror({ check: () => ({ allowed: true, reason: "", needsStepUp: false }) as never, stepUp, refresh });
    try {
      let n = 0;
      engine(() => (n++ === 0 ? { status: 401, body: { error: "step_up_required" } } : { body: { id: "dep_1", status: "succeeded" } }));
      const d = await callRead(reads.readDeployment, "deployment:read")("dep_1");
      expect(stepUp).toHaveBeenCalledTimes(1);
      expect(d).toEqual({ id: "dep_1", status: "succeeded" });
      engine(() => ({ status: 403, body: { error: "forbidden", permission: "autopilot:read" } }));
      await callRead(reads.readShepherdOverview, "autopilot:read")("p1");
      expect(refresh).toHaveBeenCalledTimes(1);
      expect(sent.every((c) => c.method === "GET")).toBe(true);    // never a POST, never the relay
    } finally {
      installMirror(null);
    }
  });
});

describe("every server-action POST is a write", () => {
  it("a form-action write made while a slow read is pending ends the kept answers", async () => {
    let release!: () => void;
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.includes("/v1/delivery/deployments/")) await new Promise<void>((r) => { release = r; });
      void init;
      return new Response("{}", { status: 200 });
    }));
    await cache.pxGet("/v1/projects/summary");
    expect(keptKeys()).toHaveLength(1);
    const slowRead = reads.readDeployment("dep_1");                   // the 4 s poll, in flight
    // A `<form action={serverAction}>` submit: Next posts it with `Next-Action`.
    await fetch("", { method: "POST", headers: { "Next-Action": "a1b2", Accept: "text/x-component" } });
    expect(keptKeys()).toEqual([]);
    expect(cache.cachedPx("/v1/projects/summary")).toBeNull();
    release();
    await slowRead;
    // The read that started before the write is not kept as current either.
    expect(cache.cachedPx("/v1/delivery/deployments/dep_1")).toBeNull();
  });
});
