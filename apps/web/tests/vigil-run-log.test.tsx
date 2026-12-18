// @vitest-environment happy-dom

/**
 * The run as it runs (operator 2026-12-12): the progress header and the live run log.
 * Helpers, the panel's filters and following, and the hook reading the log by cursor.
 */
import React, { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { errorLine, filterLog, logText, mergeLog, pipelineNodes, runCost, runProgress, type LogLine, type PipelineView } from "../lib/vigil";
import { failureReason } from "../app/vigil/failed-run";
import { LOG_KEEP, argsText, resultText, turnView } from "../lib/vigil";
import { approvalCountsOf, type ProjectsSummary } from "../lib/project-experience";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const L = (t: number, id: string, step: string, msg: string, p: Partial<LogLine> = {}): LogLine =>
  ({ t, id, step, level: "info", msg, ...p });
const step = (step_id: string, status: string, p: Record<string, unknown> = {}) =>
  ({ step_id, kind: "x", status, started_at: null, completed_at: null, duration_s: 0, tokens: 0, cost_usd: 0, attempts: 1, items: 1, last_error: null, ...p });
const ORDER = ["scope", "collect_region", "fan_in", "validate", "impact", "render", "publish", "root_cause", "learn"];

describe("the run log's lines", () => {
  it("merges new lines by time, drops the grace window's repeats, and caps the list", () => {
    const a = [L(1, "s:1:1", "scope", "scope · 12 regions")];
    const b = mergeLog(a, [L(1, "s:1:1", "scope", "scope · 12 regions"), L(3, "c:1:1", "collect_region", "collect us-east-1 · started"),
                           L(2, "c:2:1", "collect_region", "collect eu-west-1 · started")]);
    expect(b.map((l) => l.t)).toEqual([1, 2, 3]);
    expect(mergeLog(b, [], 2)).toBe(b);
    expect(mergeLog(b, [L(4, "x:1:1", "render", "render v1")], 2).map((l) => l.t)).toEqual([3, 4]);
  });

  it("filters by step, region and errors, and copies as a console prints", () => {
    const lines = [L(1, "a", "collect_region", "collect us-east-1 · started", { region: "us-east-1" }),
                   L(2, "b", "collect_region", "query x failed · timeout", { region: "eu-west-1", level: "warn" }),
                   L(3, "c", "validate", "validate F-7 → agent (claude_code/sonnet)")];
    expect(filterLog(lines, { step: "collect_region", region: null, errorsOnly: false })).toHaveLength(2);
    expect(filterLog(lines, { step: null, region: "eu-west-1", errorsOnly: false }).map((l) => l.id)).toEqual(["b"]);
    expect(filterLog(lines, { step: null, region: null, errorsOnly: true }).map((l) => l.id)).toEqual(["b"]);
    expect(logText([lines[1]])).toMatch(/^\d\d:\d\d:\d\d WARN query x failed · timeout$/);
  });

  it("clips a step's error to one line for anyone who can see the run", () => {
    expect(errorLine("TimeoutError: the source took 30 s\nTraceback (most recent call last):\n  File secret.py")).toBe("TimeoutError: the source took 30 s");
    expect(errorLine("x".repeat(500))).toHaveLength(200);
  });
});

describe("the progress header", () => {
  it("names the step, what it is doing now, an ETA in Collect, and never reads full while steps run", () => {
    const now = Date.parse("2026-12-12T14:10:00Z");
    const pv = { workflow_status: "running", steps: ORDER.map((id, i) => step(id, i < 1 ? "completed" : i === 1 ? "running" : "pending",
      { started_at: i === 0 ? "2026-12-12T14:00:00Z" : i === 1 ? "2026-12-12T14:02:00Z" : null })),
      lanes: [{ region: "a", status: "collected" }, { region: "b", status: "collected" }, { region: "c", status: "running" }, { region: "d", status: "queued" }] } as unknown as PipelineView;
    const logs = [L(now - 240000, "a:1", "collect_region", "collect a · 36 series · 4 findings", { region: "a" }),
                  L(now, "b:1", "collect_region", "collect b · 36 series · 4 findings", { region: "b" })];
    const p = runProgress(pv, logs, now);
    expect(runProgress(pv, logs, now + 60000).etaText).toBe("about 7 m 0 s left in Collect");
    expect(runProgress(pv, logs.slice(0, 1), now).etaText).toBeNull();
    expect([p.index, p.total, p.name, p.state]).toEqual([2, 9, "Collect + Detect", "running"]);
    expect(p.doing).toBe("collect b · 36 series · 4 findings");
    expect(p.percent).toBe(16);                           // Scope + half of Collect, of 9
    expect(p.etaText).toBe("about 8 m 0 s left in Collect");
    expect(p.elapsedS).toBe(600);
    // Every step but Learn done: 90 %, not 100.
    const late = { workflow_status: "running", lanes: [], steps: ORDER.map((id) => step(id, id === "learn" ? "running" : "completed")) } as unknown as PipelineView;
    expect(runProgress(late, [], now).percent).toBe(88);       // 8 of 9: never 100 while Learn runs
    const done = { workflow_status: "completed", lanes: [], steps: ORDER.map((id) => step(id, "completed")) } as unknown as PipelineView;
    expect(runProgress(done, [], now)).toMatchObject({ percent: 100, state: "done" });
  });

  it("says a failed or waiting step in words, with what to do", () => {
    const failed = { workflow_status: "failed", lanes: [], steps: ORDER.map((id, i) => step(id, i < 3 ? "completed" : i === 3 ? "failed" : "pending",
      i === 3 ? { last_error: "RuntimeError: codex exited 2\nstack…" } : {})) } as unknown as PipelineView;
    const f = runProgress(failed, [], Date.now());
    expect(f.state).toBe("failed");
    expect(f.problem?.words).toBe("Validate failed: RuntimeError: codex exited 2");
    const waiting = { workflow_status: "running", lanes: [], steps: ORDER.map((id, i) => step(id, i < 6 ? "completed" : i === 6 ? "waiting" : "pending")) } as unknown as PipelineView;
    expect(runProgress(waiting, [], Date.now()).problem?.todo).toContain("Approvals");
  });
});

let host: HTMLDivElement;
let root: Root | null = null;
beforeEach(() => { host = document.createElement("div"); document.body.appendChild(host); });
afterEach(() => { act(() => root?.unmount()); root = null; host.remove(); vi.unstubAllGlobals(); });

describe("the panel", () => {
  it("filters by step and errors, and follows new lines until the reader scrolls up", async () => {
    const { RunLogPanel } = await import("../app/vigil/run-log");
    const lines = [L(1, "a", "collect_region", "collect us-east-1 · started", { region: "us-east-1" }),
                   L(2, "b", "validate", "validate F-7 · the agent could not run · TimeoutError", { level: "error" })];
    const state = { lines, running: true, error: null, denied: false, truncated: false, loaded: true };
    root = createRoot(host);
    await act(async () => { root!.render(<RunLogPanel state={state} />); });
    expect(host.querySelectorAll('[data-testid="vg-log-line"]')).toHaveLength(2);
    await act(async () => { (host.querySelector('[data-testid="vg-run-log-errors"]') as HTMLButtonElement).click(); });
    expect([...host.querySelectorAll('[data-testid="vg-log-line"]')].map((n) => n.textContent)).toEqual([expect.stringContaining("could not run")]);
    await act(async () => { (host.querySelector('[data-testid="vg-run-log-errors"]') as HTMLButtonElement).click(); });
    await act(async () => { (host.querySelector('[data-testid="vg-run-log-step-collect_region"]') as HTMLButtonElement).click(); });
    expect(host.querySelectorAll('[data-testid="vg-log-line"]')).toHaveLength(1);
    expect(host.querySelector('[data-testid="vg-run-log-follow"]')?.textContent).toContain("Following");
  });

  it("asks for run content access instead of showing an empty log", async () => {
    const { RunLogPanel } = await import("../app/vigil/run-log");
    root = createRoot(host);
    await act(async () => { root!.render(<RunLogPanel state={{ lines: [], running: true, error: null, denied: true, truncated: false, loaded: true }} />); });
    expect(host.querySelector('[data-testid="vg-run-log-denied"]')?.textContent).toContain("run_content:read");
  });

  it("the hook reads by cursor while the run runs and stops when it ends", async () => {
    const calls: string[] = [];
    const pages = [
      { run_id: "vr_1", status: "running", running: true, cursor: "0123456789ab.1", truncated: false, lines: [L(1, "a", "scope", "scope · 3 regions")] },
      { run_id: "vr_1", status: "complete", running: false, cursor: "0123456789ab.1,ba9876543210.1", truncated: false, lines: [L(1, "a", "scope", "scope · 3 regions"), L(5, "b", "learn", "learn · sealing the run folder")] },
    ];
    vi.stubGlobal("fetch", vi.fn(async (url: string) => {
      calls.push(String(url));
      const page = pages[Math.min(calls.length - 1, pages.length - 1)];
      return new Response(JSON.stringify(page), { status: 200, headers: { "content-type": "application/json" } });
    }));
    vi.useFakeTimers();
    const { useRunLog } = await import("../app/vigil/run-log");
    let seen: LogLine[] = [];
    function Probe() { const s = useRunLog("vr_1", true); seen = s.lines; return null; }
    root = createRoot(host);
    await act(async () => { root!.render(<Probe />); });
    await act(async () => { await vi.advanceTimersByTimeAsync(2100); });
    await act(async () => { await vi.advanceTimersByTimeAsync(6000); });
    vi.useRealTimers();
    expect(calls[0]).toBe("/v1/vigil/runs/vr_1/log");
    expect(calls[1]).toBe("/v1/vigil/runs/vr_1/log?after=0123456789ab.1");
    expect(calls).toHaveLength(2);                       // the run ended: no more polls
    expect(seen.map((l) => l.id)).toEqual(["a", "b"]);
  });
});

describe("re-test after #549", () => {
  it("reads the run's agent spend when the pipeline's own totals are 0", () => {
    expect(runCost({ agent_tokens: 41000, agent_usd: 0.52 }, { tokens: 0, cost_usd: 0 })).toEqual({ tokens: 41000, usd: 0.52 });
    expect(runCost({ root_cause_tokens: 9000, root_cause_usd: 0.2 }, { tokens: 0, cost_usd: 0 })).toEqual({ tokens: 9000, usd: 0.2 });
    expect(runCost({}, { tokens: 120, cost_usd: 0.01 })).toEqual({ tokens: 120, usd: 0.01 });
    const nodes = pipelineNodes({ steps: [step("root_cause", "completed")], lanes: [], counts: { root_cause_tokens: 9000, root_cause_usd: 0.2 } } as never);
    expect(nodes[0].tok).toBe("9.0k tok · $0.20");
  });

  it("names the step that failed, not the one cancelled after it", () => {
    const pv = { steps: [step("learn", "cancelled", { last_error: "cancelled with the run" }),
                         step("root_cause", "failed", { last_error: "a agent.run job acts on someone's behalf and nobody is acting here" }),
                         step("render", "completed")] } as never;
    expect(failureReason(pv)?.step).toBe("root cause");
    expect(failureReason({ steps: [step("learn", "cancelled")] } as never)?.step).toBe("learn");
  });
});

describe("Create fix", () => {
  const P = { id: "P1", title: "nginx-edge leak", services: ["nginx-edge"], findings: [] } as never;

  it("asks for the project when the skill names none, and says a refusal in the sheet", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify({ detail: "name the BOSS project that builds example-org/edge" }),
      { status: 422, headers: { "content-type": "application/json" } })));
    const { CreateFix } = await import("../app/vigil/problem-actions");
    root = createRoot(host);
    await act(async () => { root!.render(<CreateFix runId="vr_1" p={P} repos={["example-org/edge"]} />); });
    await act(async () => { (host.querySelector('[data-testid="vg-problem-fix"]') as HTMLButtonElement).click(); });
    const sheet = document.querySelector('[data-testid="vg-fix-sheet"]') as HTMLElement;
    const send = sheet.querySelector('[data-testid="vg-fix-send"]') as HTMLButtonElement;
    expect(send.disabled).toBe(true);
    expect((sheet.querySelector('[data-testid="vg-fix-project"]') as HTMLInputElement).required).toBe(true);
    const box = sheet.querySelector('[data-testid="vg-fix-project"]') as HTMLInputElement;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(box, "edge");
      box.dispatchEvent(new Event("input", { bubbles: true }));
    });
    expect(send.disabled).toBe(false);
    await act(async () => { send.click(); });
    for (let i = 0; i < 5; i += 1) await act(async () => { await new Promise((r) => setTimeout(r, 5)); });
    expect(document.querySelector('[data-testid="vg-fix-refused"]')?.textContent).toContain("name the BOSS project");
  });

  it("takes the project the skill names", async () => {
    const { CreateFix } = await import("../app/vigil/problem-actions");
    root = createRoot(host);
    await act(async () => { root!.render(<CreateFix runId="vr_1" p={P} repos={["example-org/edge"]} projects={{ "example-org/edge": "edge" }} />); });
    await act(async () => { (host.querySelector('[data-testid="vg-problem-fix"]') as HTMLButtonElement).click(); });
    const sheet = document.querySelector('[data-testid="vg-fix-sheet"]') as HTMLElement;
    expect((sheet.querySelector('[data-testid="vg-fix-send"]') as HTMLButtonElement).disabled).toBe(false);
    expect((sheet.querySelector('[data-testid="vg-fix-project"]') as HTMLInputElement).value).toBe("edge");
  });
});

describe("a long live session stays bounded (re-test after #549: memory)", () => {
  it("keeps the newest lines only, says so, and leaves no timer after unmount", async () => {
    let n = 0;
    vi.stubGlobal("fetch", vi.fn(async () => {
      n += 1;
      const lines = Array.from({ length: 50 }, (_, i) => L(n * 100 + i, `w:${n}:${i}`, "collect_region", `poll ${n} line ${i}`));
      return new Response(JSON.stringify({ run_id: "vr_1", status: "running", running: true, cursor: `0123456789ab.${n}`, truncated: false, lines }),
                          { status: 200, headers: { "content-type": "application/json" } });
    }));
    vi.useFakeTimers();
    const { useRunLog } = await import("../app/vigil/run-log");
    let seen: { lines: LogLine[]; truncated: boolean } = { lines: [], truncated: false };
    function Probe() { const s = useRunLog("vr_1", true); seen = s; return null; }
    root = createRoot(host);
    await act(async () => { root!.render(<Probe />); });
    for (let i = 0; i < 120; i += 1) await act(async () => { await vi.advanceTimersByTimeAsync(2000); });
    expect(n).toBeGreaterThan(100);
    expect(seen.lines.length).toBe(LOG_KEEP);
    expect(seen.lines[seen.lines.length - 1].msg).toBe(`poll ${n} line 49`);
    expect(seen.truncated).toBe(true);
    act(() => root?.unmount());
    root = null;
    expect(vi.getTimerCount()).toBe(0);
    vi.useRealTimers();
  });
});

describe("Operations decisions are reachable (re-test after #549)", () => {
  it("counts and lists the Operations project's approvals beside the other projects'", async () => {
    const card = (id: string, needs: number) => ({ id, name: id, needs_you: needs, archived: false }) as never;
    const summary = { items: [card("dogfood", 2), card("shop", 1)], week_cap_usd: null, internal: [card("operations", 3)] } as ProjectsSummary;
    expect(approvalCountsOf(null, summary, "dogfood")).toEqual({ here: 2, elsewhere: 4, total: 6 });
    const { waitingElsewhere } = await import("../app/decision-inbox-ui");
    const w = waitingElsewhere(summary, "dogfood");
    expect(w.projects.find((p) => p.id === "operations")).toMatchObject({ name: "Operations", count: 3 });
    expect(w.projects.find((p) => p.id === "operations")?.href).toContain("project_id=operations");
  });

  it("answers a skill proposal where it is shown, and links to the right queue", async () => {
    const calls: { url: string; method: string }[] = [];
    vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
      calls.push({ url: String(url), method: init?.method ?? "GET" });
      const u = String(url);
      const body = u.includes("/getting-started") ? { project: { project_id: "operations", name: "Operations" }, demo: { loaded: true, series: 1, end: null, load_run: null }, counts: { regions: 1, sources: 1, signal_sets: 1, tasks: 1 }, can_manage: true }
        : u.includes("/v1/decisions/dec_1/approve") ? { ok: true } : u.includes("/v1/decisions/dec_1") ? { status: "pending" } : {};
      return new Response(JSON.stringify(body), { status: 200, headers: { "content-type": "application/json" } });
    }));
    const { ProposalView } = await import("../app/vigil/skill-editor");
    root = createRoot(host);
    await act(async () => { root!.render(<ProposalView p={{ skill_key: "health_fleet", status: "pending", decision_id: "dec_1", consent_id: "c", diff: "", origin: "a file", live: null, review: null, document: "name: fleet" }} />); });
    for (let i = 0; i < 5; i += 1) await act(async () => { await new Promise((r) => setTimeout(r, 5)); });
    const link = host.querySelector('[data-testid="vg-skill-to-approvals"]')?.getAttribute("href") ?? "";
    expect(link).toContain("project_id=operations");
    expect(link).toContain("decision=dec_1");
    await act(async () => { (host.querySelector('[data-testid="vg-skill-approve"]') as HTMLButtonElement).click(); });
    for (let i = 0; i < 5; i += 1) await act(async () => { await new Promise((r) => setTimeout(r, 5)); });
    expect(calls.some((c) => c.method === "POST" && c.url.endsWith("/v1/decisions/dec_1/approve"))).toBe(true);
  });
});

describe("an agent run's turns read as turns, not JSON", () => {
  it("says the role, the tool, short arguments and what came back, with the raw record kept", () => {
    const v = turnView({ step: 3, kind: "tool_call", tool: "vigil_series", args: { run_id: "vr_1", finding_id: "F-7", window: { start: 1, end: 2 } },
                         result_preview: JSON.stringify({ series: [1, 2, 3], points: [4, 5] }), tokens: 812 }, 0);
    expect([v.n, v.role, v.tool]).toEqual([3, "tool", "vigil_series"]);
    expect(v.args).toBe("run_id: vr_1 · finding_id: F-7 · window: {…}");
    expect(v.result).toBe("3 series · 2 points");
    expect(v.tokens).toBe(812);
    expect(JSON.parse(v.raw).tool).toBe("vigil_series");
    expect(resultText(JSON.stringify({ text: "Release r2026.12 leaks worker memory" }))).toBe("Release r2026.12 leaks worker memory");
    expect(argsText("plain words")).toBe("plain words");
    const bad = turnView({ kind: "tool_call", tool: "kg_precedent", status: "failed", error: "timed out after 30 s" }, 1);
    expect(bad.failed).toBe(true);
    expect(bad.result).toBe("timed out after 30 s");
  });
});


describe("the log links an agent run to its turns", () => {
  it("opens the agent-run sheet with readable turns", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify({ agent_run: { id: "arun_1", status: "completed", role: "root_cause", engine: "codex", model: "gpt-6-astra",
      tokens: 1000, usd: 0.05, turns: [{ step: 1, kind: "tool_call", tool: "kg_blast_radius", args: { service: "nginx-edge" }, result_preview: "{\"nodes\": [1, 2]}" }] } }),
      { status: 200, headers: { "content-type": "application/json" } })));
    const { RunLogPanel } = await import("../app/vigil/run-log");
    root = createRoot(host);
    const state = { lines: [L(1, "a", "root_cause", "root cause P-1 · tool kg_blast_radius", { agent_run: "arun_1" })], running: false, error: null, denied: false, truncated: false, loaded: true };
    await act(async () => { root!.render(<RunLogPanel state={state} />); });
    await act(async () => { (host.querySelector('[data-testid="vg-log-agent-run"]') as HTMLButtonElement).click(); });
    for (let i = 0; i < 5; i += 1) await act(async () => { await new Promise((r) => setTimeout(r, 5)); });
    const turn = document.querySelector('[data-testid="vg-agent-turn"]')?.textContent ?? "";
    expect(turn).toContain("kg_blast_radius");
    expect(turn).toContain("service: nginx-edge");
    expect(turn).toContain("2 nodes");
  });
});
