// @vitest-environment happy-dom

/**
 * v1.5.3: metric sources edit in place and archive (never picked anew); tasks edit as a new
 * version and archive with a confirm (BOSSAPP-1688); discovery says where new regions go and what
 * will happen before anything is saved.
 */
import React, { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { pickableSources, type TaskDefinition, type VigilSource, type VigilTask } from "../lib/vigil";
import { editedDefinition } from "../app/vigil/task-edit";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn(), refresh: vi.fn() }),
  useSearchParams: () => new URLSearchParams(window.location.search),
  usePathname: () => "/",
}));

let routes: Record<string, unknown> = {};
let calls: { url: string; method: string; body: unknown }[] = [];
let host: HTMLDivElement;
let root: Root | null = null;
beforeEach(() => {
  routes = {}; calls = [];
  host = document.createElement("div"); document.body.appendChild(host);
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input); const method = init?.method ?? "GET";
    calls.push({ url, method, body: init?.body ? JSON.parse(String(init.body)) : null });
    const path = url.replace(/^https?:\/\/[^/]+/, "").split("?")[0];
    const body = routes[`${method} ${path}`] ?? (method === "GET" ? routes[path] : undefined);
    return new Response(JSON.stringify(body ?? { detail: "not found" }), { status: body === undefined ? 404 : 200, headers: { "content-type": "application/json" } });
  }));
});
afterEach(async () => { await act(async () => { root?.unmount(); }); root = null; host.remove(); vi.unstubAllGlobals(); });
const mount = async (el: React.ReactElement) => {
  root = createRoot(host);
  await act(async () => { root!.render(el); });
  for (let i = 0; i < 8; i += 1) await act(async () => { await new Promise((r) => setTimeout(r, 5)); });
};
const settle = async () => { for (let i = 0; i < 6; i += 1) await act(async () => { await new Promise((r) => setTimeout(r, 5)); }); };
const click = async (sel: string) => { await act(async () => { (document.querySelector(sel) as HTMLButtonElement).click(); }); await settle(); };
const type = async (sel: string, value: string) => {
  const el = document.querySelector(sel) as HTMLInputElement;
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(el, value);
    el.dispatchEvent(new Event("input", { bubbles: true }));
  });
};

const MCP: VigilSource = { id: "vs_mcp1", name: "Grafana via MCP", kind: "mcp", archived: false, used_by: [{ id: "vt_1", name: "Weekly" }],
  config: { server_id: "grafana", profile: "grafana_mcp", query_tool: "query_prometheus", dashboard_tool: "get_dashboard_by_uid",
            profile_options: { datasource_uid: "prom-a", region_label: "cluster" }, timeout_s: 30 } };
const FLOOR: VigilSource = { id: "vs_floor1", name: "Demo floor", kind: "boss_floor", archived: true, used_by: [], config: { project_id: "ops" } };

describe("metric sources", () => {
  it("an archived source is never offered to a new task, but a task that reads it keeps it", () => {
    expect(pickableSources([MCP, FLOOR]).map((x) => x.id)).toEqual(["vs_mcp1"]);
    expect(pickableSources([MCP, FLOOR], "vs_floor1").map((x) => x.id)).toEqual(["vs_mcp1", "vs_floor1"]);
  });

  it("edits a source in place with the Add form: same fields, the kind fixed, what the form does not show kept", async () => {
    routes["/v1/vigil/sources"] = { sources: [MCP, FLOOR] };
    routes["/v1/vigil/sources/profiles"] = { profiles: [{ name: "grafana_mcp", label: "Grafana MCP", built_in: true, needs_datasource: true }] };
    routes["PATCH /v1/vigil/sources/vs_mcp1"] = { source: MCP };
    const { MetricSources } = await import("../app/vigil/sources");
    await mount(<MetricSources />);
    expect(host.querySelector('[data-testid="vg-source-users-vs_mcp1"]')?.textContent).toContain("read by 1 task: Weekly");
    expect(host.querySelector('[data-testid="vg-source-archived-vs_floor1"]')?.textContent).toBe("Archived");
    // Delete is offered only when no live task reads it.
    expect((host.querySelector('[data-testid="vg-source-delete-vs_mcp1"]') as HTMLButtonElement).disabled).toBe(true);
    await click('[data-testid="vg-source-edit-vs_mcp1"]');
    const sheet = document.querySelector('[data-testid="vg-source-edit-sheet"]')!;
    expect((sheet.querySelector('[data-testid="vg-source-kind-prometheus"]') as HTMLButtonElement).disabled).toBe(true);
    expect((sheet.querySelector('[data-testid="vg-source-datasource"]') as HTMLInputElement).value).toBe("prom-a");
    await type('[data-testid="vg-source-datasource"]', "prom-b");
    await click('[data-testid="vg-source-save"]');
    const sent = calls.find((c) => c.method === "PATCH");
    expect(sent?.url).toContain("/v1/vigil/sources/vs_mcp1");
    expect(sent?.body).toMatchObject({ name: "Grafana via MCP", kind: "mcp", config: {
      server_id: "grafana", profile: "grafana_mcp", timeout_s: 30, profile_options: { datasource_uid: "prom-b", region_label: "cluster" } } });
  });

  it("archives a source only after a confirm that says what happens to its tasks", async () => {
    routes["/v1/vigil/sources"] = { sources: [MCP] };
    routes["POST /v1/vigil/sources/vs_mcp1/archive"] = { source: { ...MCP, archived: true } };
    const { MetricSources } = await import("../app/vigil/sources");
    await mount(<MetricSources />);
    await click('[data-testid="vg-source-archive-vs_mcp1"]');
    expect(calls.some((c) => c.url.endsWith("/archive"))).toBe(false);
    expect(document.querySelector('[data-testid="vg-source-archive-confirm"]')?.textContent).toContain("The 1 task that reads it keeps it");
    await click('[data-testid="vg-source-archive-confirm-yes"]');
    expect(calls.some((c) => c.method === "POST" && c.url.endsWith("/v1/vigil/sources/vs_mcp1/archive"))).toBe(true);
  });
});

const DEF: TaskDefinition = {
  name: "Weekly", signal_set_id: "vss_1", source_id: "vs_mcp1", region_selector: { groups: ["Highest traffic"] },
  health_model: { standard: true, skills: [{ name: "inline-skill" }] }, period: { days: 7 }, retention_days: 21,
  outputs: { internal: true, confluence: null }, approval: { publish: "auto" },
  settings: { health: { availability_target: 0.995 }, root_cause: { engine: "codex", budget_usd: 5 } },
  schedule: { cadence: "weekly", weekday: 0, hour: 6, minute: 0, timezone: "UTC" },
};
const TASK: VigilTask = { id: "vt_1", org_id: "o", project_id: "ops", name: "Weekly", status: "active", version: 3, schedule: null,
  definition: DEF, source: { id: "vs_mcp1", name: "Grafana via MCP", archived: true } } as unknown as VigilTask;

describe("editing a task", () => {
  it("changes only what was edited and keeps everything else of the definition", () => {
    const d = editedDefinition(DEF, { name: "Weekly (EU)", groups: ["EU"], include: ["eu-west-1"], all: false, setId: "vss_2", cadence: "daily",
      weekday: 0, hour: 7, timezone: "Europe/Dublin", noise: "strict", confluence: { space: "OPS", title: "" }, rootCause: { max_per_run: 2 } });
    expect(d.name).toBe("Weekly (EU)");
    expect(d.region_selector).toEqual({ groups: ["EU"], include: ["eu-west-1"] });
    expect(d.signal_set_id).toBe("vss_2");
    expect(d.schedule).toEqual({ cadence: "daily", minute: 0, hour: 7, timezone: "Europe/Dublin" });
    expect(d.settings).toEqual({ health: { availability_target: 0.995 }, noise: { profile: "strict" }, root_cause: { engine: "codex", budget_usd: 5, max_per_run: 2 } });
    expect(d.outputs).toEqual({ internal: true, confluence: { space: "OPS" } });
    expect(d.approval).toEqual({ publish: "person" });            // Confluence waits for a person
    expect(d.health_model).toEqual(DEF.health_model);             // not on the sheet: kept as it was
    expect(d.retention_days).toBe(21);
    const cron = editedDefinition({ ...DEF, schedule: { cron: "0 6 * * 1-5", timezone: "UTC" } }, { name: "W", groups: [], include: [], all: true,
      setId: "vss_1", cadence: "custom", weekday: 0, hour: 0, timezone: "", noise: null, confluence: null, rootCause: {} });
    expect(cron.schedule).toEqual({ cron: "0 6 * * 1-5", timezone: "UTC" });
    expect(cron.settings).toEqual({ health: { availability_target: 0.995 }, root_cause: { engine: "codex", budget_usd: 5 } });
  });

  it("saves through the validated task API as the next version, at the version it was opened", async () => {
    routes["/v1/vigil/groups"] = { groups: [{ name: "Highest traffic", tier: 0 }, { name: "EU", tier: 1 }] };
    routes["/v1/vigil/regions"] = { regions: [] };
    routes["/v1/vigil/signal-sets"] = { signal_sets: [{ id: "vss_1", name: "Service SLO", signal_count: 7 }] };
    routes["/v1/vigil/sources"] = { sources: [MCP] };
    routes["PUT /v1/vigil/tasks/vt_1"] = { task: { ...TASK, version: 4 } };
    const saved = vi.fn();
    const { EditTask } = await import("../app/vigil/task-edit");
    await mount(<EditTask task={TASK} onClose={() => {}} onSaved={saved} />);
    await click('[data-testid="vg-edit-group-EU"]');
    await click('[data-testid="vg-edit-noise-sensitive"]');
    expect(document.querySelector('[data-testid="vg-edit-save"]')?.textContent).toContain("Save as version 4");
    await click('[data-testid="vg-edit-save"]');
    const sent = calls.find((c) => c.method === "PUT");
    expect(sent?.body).toMatchObject({ expected_version: 3, definition: { name: "Weekly", source_id: "vs_mcp1",
      region_selector: { groups: ["Highest traffic", "EU"] }, settings: { noise: { profile: "sensitive" } } } });
    expect(saved).toHaveBeenCalled();
  });
});

describe("archiving a task", () => {
  it("asks first, then archives; an archived task offers Restore and says it reads an archived source", async () => {
    routes["/v1/vigil/tasks"] = { tasks: [TASK] };
    routes["/v1/vigil/tasks/vt_1"] = { task: TASK };
    routes["/v1/vigil/tasks/vt_1/runs"] = { runs: [] };
    routes["/v1/vigil/tasks/vt_1/versions"] = { versions: [] };
    routes["POST /v1/vigil/tasks/vt_1/archive"] = { task: { ...TASK, status: "archived" } };
    const { TasksTab } = await import("../app/vigil/tasks-list");
    await mount(<TasksTab projectId="p1" selected="vt_1" onRun={() => {}} onNew={() => {}} onSelect={() => {}} />);
    expect(host.querySelector('[data-testid="vg-task-source-archived"]')?.textContent).toContain("Grafana via MCP");
    await click('[data-testid="vg-task-archive"]');
    expect(calls.some((c) => c.url.endsWith("/archive"))).toBe(false);
    expect(document.querySelector('[data-testid="vg-task-archive-confirm"]')?.textContent).toContain("Its schedule stops");
    await click('[data-testid="vg-task-archive-confirm-yes"]');
    expect(calls.some((c) => c.method === "POST" && c.url.endsWith("/v1/vigil/tasks/vt_1/archive"))).toBe(true);
  });

  it("an archived task cannot run, and is restored from the task detail", async () => {
    const gone = { ...TASK, status: "archived" };
    routes["/v1/vigil/tasks"] = { tasks: [] };
    routes["/v1/vigil/tasks/vt_1"] = { task: gone };
    routes["/v1/vigil/tasks/vt_1/runs"] = { runs: [] };
    routes["/v1/vigil/tasks/vt_1/versions"] = { versions: [] };
    routes["POST /v1/vigil/tasks/vt_1/restore"] = { task: { ...TASK, status: "paused" } };
    const { TasksTab } = await import("../app/vigil/tasks-list");
    await mount(<TasksTab projectId="p1" selected="vt_1" onRun={() => {}} onNew={() => {}} onSelect={() => {}} />);
    expect(host.querySelector('[data-testid="vg-task-archived"]')).not.toBeNull();
    expect((host.querySelector('[data-testid="vg-task-run"]') as HTMLButtonElement).disabled).toBe(true);
    expect(host.querySelector('[data-testid="vg-task-edit-btn"]')).toBeNull();
    await click('[data-testid="vg-task-restore"]');
    expect(calls.some((c) => c.method === "POST" && c.url.endsWith("/v1/vigil/tasks/vt_1/restore"))).toBe(true);
  });
});

describe("discovering regions", () => {
  it("says where new regions go and what will happen before saving; a catch-all only when picked", async () => {
    routes["/v1/vigil/regions"] = { regions: [] };
    routes["/v1/vigil/groups"] = { groups: [{ name: "All other regions", tier: 2, restricted: false, rule: { kind: "others" }, sort: 3, updated_at: null }] };
    routes["/v1/vigil/sources"] = { sources: [MCP, FLOOR] };
    routes["POST /v1/vigil/regions/discover-from-source"] = { preview: true, added: ["xx-new-1", "xx-new-2"], seen: 3, invalid: 0,
      into: { group: "Holding", create: false, rule: null, restricted: false }, rules: { changed: 0, regions: [] } };
    const { RegionsTab } = await import("../app/vigil/regions");
    await mount(<RegionsTab />);
    await click('[data-testid="vg-discover"]');
    // An archived source is not offered.
    expect(document.querySelector('[data-testid="vg-discover-source-vs_floor1"]')).toBeNull();
    expect((document.querySelector('[data-testid="vg-into-name"]') as HTMLInputElement).value).toMatch(/^Discovered \d{4}-\d{2}-\d{2}$/);
    await click('[data-testid="vg-into-holding"]');
    await click('[data-testid="vg-discover-source-vs_mcp1"]');
    await click('[data-testid="vg-discover-run"]');
    const first = calls.filter((c) => c.method === "POST" && c.url.includes("discover-from-source"));
    expect(first).toHaveLength(1);
    expect(first[0].body).toMatchObject({ source_id: "vs_mcp1", preview: true, into: { holding: true } });
    expect(document.querySelector('[data-testid="vg-discover-plan"]')?.textContent).toContain("Nothing is saved yet");
    await click('[data-testid="vg-discover-save"]');
    const second = calls.filter((c) => c.method === "POST" && c.url.includes("discover-from-source"))[1];
    expect(second.body).toMatchObject({ into: { holding: true } });
    expect((second.body as { preview?: boolean }).preview).toBeUndefined();
    // The catch-all is offered as a place, marked as such, only when picked.
    await act(async () => { root?.unmount(); }); root = null;
    await mount(<RegionsTab />);
    await click('[data-testid="vg-discover"]');
    await click('[data-testid="vg-into-group"]');
    expect(document.querySelector('[data-testid="vg-into-group-All other regions"]')?.textContent).toContain("catch-all");
  });
});
