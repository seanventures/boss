// @vitest-environment happy-dom

/**
 * BOSSAPP-1689: Operation Vigil's workflows live in the org's internal Operations project, which no
 * picker lists. Every project's Library shows them in an Operations section, to people who can read
 * that project (the projects summary returns it to them only), linking to its own Workflows.
 */
import React, { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const internal = { list: [] as { id: string; name: string; needs: number }[] };
vi.mock("../lib/project-experience", () => ({ useInternalProjects: () => internal.list }));

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
let host: HTMLDivElement;
let root: Root | null = null;
const urls: string[] = [];
beforeEach(() => {
  host = document.createElement("div"); document.body.appendChild(host); urls.length = 0;
  window.history.replaceState(null, "", "/?org=o1&project_id=p_app&area=delivery_workflows&tab=library");
  vi.stubGlobal("fetch", vi.fn(async (u: string) => {
    urls.push(String(u));
    return new Response(JSON.stringify({ items: [
      { definition_id: "d1", workflow_key: "vigil_health_anomaly_report", name: "Health & Anomaly Report", version: 3, step_count: 11,
        steps: [], run_count: 14, last_run: { status: "completed", at: "2026-12-12T06:00:00Z" } },
      { definition_id: "d2", workflow_key: "vigil_demo_fleet", name: "Load the Vigil demo fleet", version: 1, step_count: 1, steps: [], run_count: 2 },
      { definition_id: "d3", workflow_key: "backend_service_setup", name: "Backend Service Setup", version: 1, step_count: 12, steps: [], run_count: 0 }] }),
      { status: 200, headers: { "content-type": "application/json" } });
  }));
});
afterEach(() => { act(() => root?.unmount()); root = null; host.remove(); vi.unstubAllGlobals(); internal.list = []; });
const mount = async (el: React.ReactElement) => {
  root = createRoot(host);
  await act(async () => { root!.render(el); });
  for (let i = 0; i < 5; i += 1) await act(async () => { await new Promise((r) => setTimeout(r, 5)); });
};

describe("the Library's Operations section", () => {
  it("lists the Operations project's workflows with versions and runs, linking to that project's Workflows", async () => {
    internal.list = [{ id: "ops_1", name: "Operations", needs: 0 }];
    const { OperationsLibrary } = await import("../app/workflows/operations-library");
    await mount(<OperationsLibrary projectId="p_app" />);
    expect(urls.some((u) => u.includes("view=library") && u.includes("project_id=ops_1"))).toBe(true);
    const row = host.querySelector('[data-testid="dw-ops-wf-vigil_health_anomaly_report"]');
    expect(row?.textContent).toContain("Health & Anomaly Report");
    expect(row?.textContent).toContain("v3 · 11 steps · 14 runs · last completed");
    const q = new URLSearchParams(row?.querySelector("a")?.getAttribute("href") ?? "");
    expect([q.get("org"), q.get("project_id"), q.get("area"), q.get("wf"), q.get("tab")])
      .toEqual(["o1", "ops_1", "delivery_workflows", "vigil_health_anomaly_report", "library"]);
    expect(host.querySelector('[data-testid="dw-ops-wf-vigil_demo_fleet"]')).not.toBeNull();
    // The standards every project is seeded with are not Vigil's: not listed here.
    expect(host.querySelector('[data-testid="dw-ops-wf-backend_service_setup"]')).toBeNull();
    const runs = new URLSearchParams(host.querySelector('[data-testid="dw-ops-runs"]')?.getAttribute("href") ?? "");
    expect([runs.get("project_id"), runs.get("tab"), runs.get("wf")]).toEqual(["ops_1", "runs", null]);
  });

  it("is not there for someone who cannot read the Operations project", async () => {
    const { OperationsLibrary } = await import("../app/workflows/operations-library");
    await mount(<OperationsLibrary projectId="p_app" />);
    expect(host.querySelector('[data-testid="dw-ops-library"]')).toBeNull();
    expect(urls).toEqual([]);
  });

  it("inside the Operations project, says what these workflows are and who may change them", async () => {
    internal.list = [{ id: "ops_1", name: "Operations", needs: 0 }];
    const { OperationsLibrary } = await import("../app/workflows/operations-library");
    await mount(<OperationsLibrary projectId="ops_1" />);
    expect(host.querySelector('[data-testid="dw-ops-here"]')?.textContent).toContain("permission to manage workflows");
  });
});
