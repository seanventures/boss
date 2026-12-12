// @vitest-environment happy-dom

/**
 * Final acceptance (main 65ada8f25, "READY with conditions"): the console items.
 * Create fix offers buildable projects and says a refusal; agent_slots in Settings; dry-run
 * numbers; the viewer told they lack access instead of "wrote no report".
 */
import React, { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { knobDoc, settingsProblems } from "../lib/vigil";
import { dryRunNumbers } from "../app/vigil/new-task";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn(), refresh: vi.fn() }),
  useSearchParams: () => new URLSearchParams(window.location.search),
  usePathname: () => "/",
}));

let host: HTMLDivElement;
let root: Root | null = null;
beforeEach(() => { host = document.createElement("div"); document.body.appendChild(host); window.history.replaceState(null, "", "/"); });
afterEach(() => { act(() => root?.unmount()); root = null; host.remove(); vi.unstubAllGlobals(); });

const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
const settle = async () => { for (let i = 0; i < 6; i += 1) await act(async () => { await new Promise((r) => setTimeout(r, 5)); }); };

describe("the dry run says what it found", () => {
  it("shows regions, series, findings, problems and cost", () => {
    const got = dryRunNumbers({ regions_collected: 3, regions_not_collected: 1, series: 84, findings: 5, problems: 2, agent_usd: 0.074, agent_tokens: 2400 });
    expect(got.map((x) => `${x.value} ${x.label}`)).toEqual(["3 (1 not collected) regions", "84 series", "5 findings", "2 problems", "$0.07 · 2,400 tok cost"]);
  });
});

describe("agent slots in Settings", () => {
  const reg = { knobs: { "parallelism.agent_slots": { label: "Agent runs at once, per engine", doc: "…", lo: 1, hi: 16, unit: "runs" } },
                kinds: {}, aliases: {}, detectors: {}, ensembles: {}, retention_hard_max_days: 365, kind_detectors: {}, kind_primary: {} } as never;
  it("explains the knob for each engine and checks each engine's value", () => {
    expect(knobDoc(reg, "parallelism.agent_slots.codex")?.label).toBe("Agent runs at once, per engine");
    expect(settingsProblems(reg, { parallelism: { agent_slots: { codex: 1, claude_code: 40 } } })).toEqual([
      { path: "parallelism.agent_slots.claude_code", label: "Agent runs at once, per engine: claude_code", text: "must be between 1 and 16 runs; it is 40" }]);
    expect(settingsProblems(reg, { parallelism: { agent_slots: {} } })).toEqual([]);
  });
});

describe("Create fix", () => {
  const P = { id: "P1", title: "nginx-edge leak", services: ["nginx-edge"], findings: [] } as never;
  it("offers the projects the person can build in, and says the API's refusal in the sheet", async () => {
    vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
      if (String(url).endsWith("/v1/projects")) {
        return json({ items: [{ id: "edge", name: "Edge", project_type: "app" }, { id: "operations", name: "Operations", project_type: "operations" }] });
      }
      if (init?.method === "POST") return json({ detail: "BOSS has no project 'edge' that you can build in: pick one of your projects" }, 404);
      return json({});
    }));
    const { CreateFix } = await import("../app/vigil/problem-actions");
    root = createRoot(host);
    await act(async () => { root!.render(<CreateFix runId="vr_1" p={P} repos={["example-org/edge"]} />); });
    await act(async () => { (host.querySelector('[data-testid="vg-problem-fix"]') as HTMLButtonElement).click(); });
    await settle();
    const sheet = document.querySelector('[data-testid="vg-fix-sheet"]') as HTMLElement;
    expect(sheet.querySelector('[data-testid="vg-fix-project-edge"]')).not.toBeNull();
    expect(sheet.querySelector('[data-testid="vg-fix-project-operations"]')).toBeNull();      // not a place to build
    await act(async () => { (sheet.querySelector('[data-testid="vg-fix-project-edge"]') as HTMLButtonElement).click(); });
    await act(async () => { (sheet.querySelector('[data-testid="vg-fix-send"]') as HTMLButtonElement).click(); });
    await settle();
    expect(document.querySelector('[data-testid="vg-fix-refused"]')?.textContent).toContain("no project 'edge'");
  });
});

describe("a viewer without run content", () => {
  it("is told they have no access, not that the run wrote no report", async () => {
    const RUN = { run_id: "vr_1", org_id: "o", project_id: "ops", task_id: "vt_1", version: 1, status: "complete", file_count: 9, bytes: 1, checksum: "c",
                  legal_hold: false, period_start: "2026-12-05T00:00:00Z", period_end: "2026-12-12T00:00:00Z", created_at: "2026-12-12T07:00:00Z",
                  expires_at: "2027-01-02T07:00:00Z", deleted_at: null, counts: {}, available: true, tombstone: null };
    vi.stubGlobal("fetch", vi.fn(async (url: string) => {
      const u = String(url);
      if (u.includes("/v1/vigil/runs")) return json({ runs: [RUN] });
      if (u.includes("/v1/vigil/reports/vr_1/json")) return json({ detail: "forbidden" }, 403);
      return json({ detail: "not found" }, 404);
    }));
    const { HealthHome } = await import("../app/vigil/health-home");
    root = createRoot(host);
    await act(async () => { root!.render(<HealthHome projectId="p1" actor="viewer" />); });
    await settle();
    expect(host.querySelector('[data-testid="vg-no-access"]')?.textContent).toContain("You don't have access to this run's results");
    expect(host.textContent).not.toContain("wrote no report");
  });
});
