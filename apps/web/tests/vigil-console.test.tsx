// @vitest-environment happy-dom

/**
 * OPERATION VIGIL'S CONSOLE (BOSSAPP-1678, S6): Tasks and Health & Reports.
 *
 * The pure parts (grades, rules, region lists, settings diffs, the run view's step and lane
 * derivation), the Reliability / AI SRE fold (old links land on their tab), and the screens
 * mounted against a fake API: the catalogue, the settings with the engine's explanations, the
 * fleet overview from a run's health file.
 */
import React, { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { consoleParams } from "../app/legacy-areas";
import { AREA_ACCESS } from "../lib/identity/areas";
import { isCommunityPrimaryNavVisible } from "../lib/edition";
import {
  availText, enginesFromSetup, gradeOf, gradeText, keptText, lanesFor, overridesFrom, paramDoc, parseRegionInput,
  periodText, regionsInScope, reportFiles, ruleMatches, ruleText, setIn, stepsFromFiles, trafficShares,
  type SettingsRegistry, type VigilRegion,
} from "../lib/vigil";
import { scheduleCron, scheduleText } from "../app/vigil/new-task";
import { heatRows, latestReadable } from "../app/vigil/health-home";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn(), refresh: vi.fn() }),
  useSearchParams: () => new URLSearchParams(window.location.search),
  usePathname: () => "/",
}));

const region = (key: string, p: Partial<VigilRegion> = {}): VigilRegion => ({
  key, display_name: key, tier: 2, status: "active", traffic_weight: 1, groups: [], manual_fields: [], labels: {},
  source: "discovered", last_seen_at: null, updated_at: null, ...p,
});

// ── pure ─────────────────────────────────────────────────────────────────────────────────────

describe("grades", () => {
  it("are the four grades by the cutoffs, and missing data is Unknown, never good", () => {
    expect(gradeOf(96)).toBe("healthy");
    expect(gradeOf(84)).toBe("watch");
    expect(gradeOf(69)).toBe("at_risk");
    expect(gradeOf(58)).toBe("unhealthy");
    expect(gradeOf(null)).toBe("unknown");
    expect(gradeOf(Number.NaN)).toBe("unknown");
    expect(gradeOf(91, { healthy: 95, watch: 85, at_risk: 70 })).toBe("watch");
    expect(gradeText(84.4)).toBe("Watch · 84");
    expect(gradeText(null)).toBe("Unknown");
    // The engine's own grade wins (a missed availability objective capped it).
    expect(gradeText(92, "at_risk")).toBe("At risk · 92");
  });
});

describe("the region catalogue", () => {
  it("says each group rule in words", () => {
    expect(ruleText({ kind: "top_traffic", n: 6 })).toBe("top 6 by traffic");
    expect(ruleText({ kind: "regex", pattern: "^eu-" })).toBe("region =~ ^eu-");
    expect(ruleText({ kind: "label", label: "launch_wave", equals: "frontier" })).toBe('label launch_wave = "frontier"');
    expect(ruleText({ kind: "status", in: ["building"] })).toBe("status = building");
    expect(ruleText(null)).toBe("by hand");
  });

  it("previews a rule like the engine applies it", () => {
    const rs = [region("us-east-1", { traffic_weight: 14 }), region("eu-west-1", { traffic_weight: 11, labels: { geo: "eu" } }),
                region("eu-north-2", { traffic_weight: 1 }), region("me-central-2", { status: "building", traffic_weight: 0 }),
                region("old-1", { status: "retired", traffic_weight: 99 })];
    expect(ruleMatches({ kind: "regex", pattern: "^eu-" }, rs)).toEqual(["eu-west-1", "eu-north-2"]);
    expect(ruleMatches({ kind: "top_traffic", n: 2 }, rs)).toEqual(["us-east-1", "eu-west-1"]);
    expect(ruleMatches({ kind: "label", label: "geo", equals: "eu" }, rs)).toEqual(["eu-west-1"]);
    expect(ruleMatches({ kind: "status", in: ["building"] }, rs)).toEqual(["me-central-2"]);
    expect(ruleMatches({ kind: "regex", pattern: "([" }, rs)).toEqual([]);
    const share = trafficShares(rs);
    expect(share["us-east-1"]).toBeCloseTo(53.85, 1);
    expect(share["old-1"]).toBe(0);
  });

  it("reads a pasted list, a CSV with labels, and a Prometheus label_values answer", () => {
    expect(parseRegionInput("us-east-1\n\n# comment\neu-west-1\nus-east-1")).toEqual([{ key: "us-east-1" }, { key: "eu-west-1" }]);
    expect(parseRegionInput("key,display_name,geo\nus-east-1,N. Virginia,us")).toEqual([
      { key: "us-east-1", display_name: "N. Virginia", labels: { geo: "us" } }]);
    expect(parseRegionInput('{"status":"success","data":["ap-south-2","sa-east-2"]}')).toEqual([{ key: "ap-south-2" }, { key: "sa-east-2" }]);
    expect(parseRegionInput('[{"key":"x-1","display_name":"X"}]')).toEqual([{ key: "x-1", display_name: "X" }]);
  });
});

describe("settings", () => {
  it("saves only what differs from the shipped defaults", () => {
    const defaults = { sensitivity: 4, false_positives: { fdr_q: 0.02, ensemble: "primary+1" },
                       detectors: { latency: { enabled: ["latency", "pelt"], params: { latency: { min_rel: 0.2 } } } } };
    let edited = setIn(defaults, "sensitivity", 6);
    edited = setIn(edited, "detectors.latency.params.latency.min_rel", 0.3);
    edited = setIn(edited, "detectors.latency.enabled", ["latency"]);
    expect(defaults.sensitivity).toBe(4); // never mutated
    expect(overridesFrom(defaults, edited)).toEqual({
      sensitivity: 6, detectors: { latency: { enabled: ["latency"], params: { latency: { min_rel: 0.3 } } } } });
    expect(overridesFrom(defaults, defaults)).toEqual({});
  });

  it("finds a parameter's explanation under the store's name or S2's", () => {
    const reg = { aliases: { baseline_how: { min_dur: "min_dur_s" } },
                  detectors: { baseline_how: { doc: "d", params: { min_dur_s: { doc: "Windows shorter than this are dropped" }, weeks: { doc: "w" } } } } } as unknown as SettingsRegistry;
    expect(paramDoc(reg, "baseline_how", "min_dur")?.doc).toMatch(/dropped/);
    expect(paramDoc(reg, "baseline_how", "weeks")?.doc).toBe("w");
    expect(paramDoc(reg, "nope", "x")).toBeNull();
  });

  it("offers the engines and models BOSS can route to, one row per engine", () => {
    const setup = { routing: { sources: [
      { engine: "codex", label: "Codex", working: true, models: ["gpt-5-codex", null] },
      { engine: "codex", label: "Codex", working: false, models: ["o4"] },
      { engine: "claude", label: "Claude", working: true, models: [] }] } };
    expect(enginesFromSetup(setup)).toEqual([
      { engine: "codex", label: "Codex", working: true, models: ["gpt-5-codex", "o4"] },
      { engine: "claude", label: "Claude", working: true, models: [] }]);
    expect(enginesFromSetup(null)).toEqual([]);
  });
});

describe("runs", () => {
  const files = ["scope.json", "collect/us-east-1/latency.parquet", "collect/eu-west-1/latency.parquet", "coverage/ap-south-2.json",
                 "findings.jsonl", "problems.json", "health.json", "report/v1.html", "report/v2.html", "report/v1.json"];

  it("reads each step's state from the files the run wrote", () => {
    const done = stepsFromFiles(files, "complete");
    expect(done.map((s) => s.state)).toEqual(["done", "done", "done", "done", "todo", "done", "todo"]);
    expect(done.find((s) => s.key === "render")?.files).toHaveLength(3);
    const running = stepsFromFiles(["scope.json"], "running");
    expect(running.slice(0, 3).map((s) => s.state)).toEqual(["done", "running", "todo"]);
    expect(stepsFromFiles(["scope.json"], "failed")[1].state).toBe("failed");
    expect(reportFiles({ files: files.map((path) => ({ path, bytes: 1, sha256: "x" })) }, "html")).toEqual(["report/v2.html", "report/v1.html"]);
  });

  it("draws one lane per group in tier order, a region not collected in red", () => {
    const inScope = regionsInScope({ regions: [{ key: "us-east-1", tier: 0, groups: ["Big-6"] }, "eu-west-1", "ap-south-2", "ca-west-1"] }, files,
      [region("eu-west-1", { tier: 0, groups: ["Big-6", "EU"] }), region("ap-south-2", { groups: ["Standard"] }), region("ca-west-1", { groups: ["Standard"] })]);
    const lanes = lanesFor(inScope, files, { "Big-6": 0, EU: 1, Standard: 2 }, "complete");
    expect(lanes.map((l) => l.name)).toEqual(["Big-6", "Standard"]);
    expect(lanes[0].regions.map((r) => r.state)).toEqual(["done", "done"]);
    expect(lanes[1].regions).toEqual([{ key: "ap-south-2", state: "failed" }, { key: "ca-west-1", state: "failed" }]);
    const live = lanesFor(inScope, files, { "Big-6": 0, Standard: 2 }, "running", 1);
    expect(live[1].regions.map((r) => r.state)).toEqual(["failed", "running"]);
  });

  it("says the period, retention and availability in words", () => {
    expect(periodText("2026-12-01T00:00:00Z", "2026-12-08T00:00:00Z")).toBe("Dec 1–7");
    expect(periodText("2026-12-28T00:00:00Z", "2027-01-04T00:00:00Z")).toBe("Dec 28 – Jan 3");
    expect(keptText({ expires_at: "2026-12-29T07:00:00Z", legal_hold: false, tombstone: null })).toBe("kept until Dec 29");
    expect(keptText({ expires_at: null, legal_hold: false, tombstone: { deleted_at: "2026-12-29T00:00:00Z", by: "retention" } }))
      .toBe("deleted on Dec 29 by retention");
    expect(availText(0.99934)).toBe("99.93%");
    expect(availText(null)).toBe("—");
  });

  it("lands on the newest report it can still read", () => {
    const r = (run_id: string, status: string, available = true) => ({ run_id, status, available }) as never;
    expect(latestReadable([r("a", "running"), r("b", "complete", false), r("c", "complete")])).toMatchObject({ run_id: "c" });
    expect(latestReadable([])).toBeNull();
  });

  it("puts each group's regions under it, worst first, and a region in no group last", () => {
    const g = (name: string, score: number | null, members: string[] = []) => ({ name, score, grade: "", availability: null, traffic: 0, members });
    const rows = heatRows([g("Big-6", 58, ["us-east-1", "eu-west-1"])], [g("us-east-1", 76), g("eu-west-1", 58), g("lone-1", null)]);
    expect(rows.map((r) => `${r.group ? "G" : ""}${r.name}`)).toEqual(["GBig-6", "eu-west-1", "us-east-1", "GNo group", "lone-1"]);
  });
});

describe("a task's schedule", () => {
  it("is said in words and kept as a cron", () => {
    const s = { kind: "weekly" as const, time: "07:00", day: 0, tz: "Europe/London" };
    expect(scheduleText(s)).toBe("Mondays 07:00 · Europe/London");
    expect(scheduleCron(s)).toBe("0 7 * * 1");
    expect(scheduleCron({ ...s, kind: "daily", time: "06:30" })).toBe("30 6 * * *");
    expect(scheduleCron({ ...s, kind: "on_demand" })).toBeNull();
  });
});

describe("the rail", () => {
  it("has Tasks and Health & Reports on by default, read with vigil:read", () => {
    expect(isCommunityPrimaryNavVisible("tasks")).toBe(true);
    expect(isCommunityPrimaryNavVisible("health")).toBe(true);
    expect(isCommunityPrimaryNavVisible("reliability")).toBe(false);
    expect(isCommunityPrimaryNavVisible("ai-sre")).toBe(false);
    expect(AREA_ACCESS.tasks).toEqual({ permission: "vigil:read" });
    expect(AREA_ACCESS.health).toEqual({ permission: "vigil:read" });
  });

  it("sends Reliability and AI SRE links to their tab in Health & Reports, keeping the rest", () => {
    const rel = consoleParams(new URLSearchParams("org=o1&project_id=p1&area=reliability"));
    expect(rel.changed).toBe(true);
    expect(Object.fromEntries(rel.params)).toEqual({ org: "o1", project_id: "p1", area: "health", view: "incidents" });
    expect(consoleParams(new URLSearchParams("area=ai-sre")).params.get("view")).toBe("sre");
    expect(consoleParams(new URLSearchParams("area=AI SRE")).params.get("area")).toBe("health");
    expect(consoleParams(new URLSearchParams("area=Health %26 Reports")).params.get("area")).toBe("health");
    expect(consoleParams(new URLSearchParams("area=health")).changed).toBe(false);
    expect(consoleParams(new URLSearchParams("area=tasks")).changed).toBe(false);
  });
});

// ── mounted against a fake API ───────────────────────────────────────────────────────────────

type Call = { url: string; method: string; body: unknown };
let calls: Call[] = [];
let routes: Record<string, unknown> = {};
let root: Root | null = null;
let host: HTMLDivElement;

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
}

beforeEach(() => {
  calls = [];
  routes = {};
  host = document.createElement("div");
  document.body.appendChild(host);
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const method = init?.method ?? "GET";
    calls.push({ url, method, body: init?.body ? JSON.parse(String(init.body)) : null });
    const path = url.replace(/^https?:\/\/[^/]+/, "");
    const key = `${method} ${path.split("?")[0]}`;
    if (key in routes) return json(routes[key]);
    if (path.split("?")[0] in routes && method === "GET") return json(routes[path.split("?")[0]]);
    return json({ detail: "not found" }, 404);
  }));
});

afterEach(async () => {
  await act(async () => { root?.unmount(); });
  root = null;
  host.remove();
  vi.unstubAllGlobals();
  window.history.replaceState(null, "", "/");
});

async function mount(el: React.ReactElement) {
  root = createRoot(host);
  await act(async () => { root!.render(el); });
  for (let i = 0; i < 8; i += 1) await act(async () => { await new Promise((r) => setTimeout(r, 5)); });
}

describe("Regions", () => {
  it("lists the catalogue with groups, tiers, traffic share and status, and the group rules in words", async () => {
    routes["/v1/vigil/regions"] = { regions: [
      region("us-east-1", { tier: 0, traffic_weight: 3, groups: ["Big-6", "US"] }),
      region("me-central-2", { tier: 3, traffic_weight: 0, status: "building", groups: ["Build-out"] }),
      region("ap-east-2", { traffic_weight: 1, status: "draining" })] };
    routes["/v1/vigil/groups"] = { groups: [
      { name: "Big-6", tier: 0, restricted: false, rule: { kind: "top_traffic", n: 6 }, sort: 0, updated_at: null },
      { name: "Sovereign", tier: 1, restricted: true, rule: { kind: "regex", pattern: "gov|sov" }, sort: 1, updated_at: null }] };
    const { RegionsTab } = await import("../app/vigil/regions");
    await mount(<RegionsTab />);
    expect(host.querySelector('[data-testid="vg-regions-count"]')?.textContent).toBe("3 regions · 2 groups");
    const row = host.querySelector('[data-testid="vg-region-us-east-1"]')?.textContent ?? "";
    expect(row).toContain("Big-6");
    expect(row).toContain("0 Critical");
    expect(row).toContain("75.0%");
    expect(host.querySelector('[data-testid="vg-region-me-central-2"]')?.textContent).toContain("Building");
    const rules = host.querySelector('[data-testid="vg-group-rules"]')?.textContent ?? "";
    expect(rules).toContain("top 6 by traffic");
    expect(rules).toContain("Restricted view");
    // Every action is a styled button with an icon.
    for (const id of ["vg-discover", "vg-import-csv", "vg-add-rule", "vg-apply-rules"]) {
      const b = host.querySelector(`[data-testid="${id}"]`);
      expect(b?.className, id).toMatch(/\bbutton\b/);
      expect(b?.querySelector("svg"), id).not.toBeNull();
    }
  });

  it("discovers regions the import way: read, confirm the pre-picked chips, one button", async () => {
    routes["/v1/vigil/regions"] = { regions: [region("us-east-1")] };
    routes["/v1/vigil/groups"] = { groups: [] };
    routes["POST /v1/vigil/regions/discover"] = { added: ["eu-west-1"], seen: 1, invalid: 0, rules: { changed: 0, regions: [] } };
    const { RegionsTab } = await import("../app/vigil/regions");
    await mount(<RegionsTab />);
    await act(async () => { (host.querySelector('[data-testid="vg-discover"]') as HTMLButtonElement).click(); });
    const input = document.querySelector('[data-testid="vg-add-input"]') as HTMLTextAreaElement;
    await act(async () => {
      const set = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!;
      set.call(input, '{"status":"success","data":["us-east-1","eu-west-1","bad key"]}');
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await act(async () => { (document.querySelector('[data-testid="vg-add-read"]') as HTMLButtonElement).click(); });
    const preview = document.querySelector('[data-testid="vg-add-preview"]')?.textContent ?? "";
    expect(preview).toContain("1 new");
    expect(preview).toContain("1 not a valid key");
    expect((document.querySelector('[data-testid="vg-add-chip-bad key"]') as HTMLButtonElement).disabled).toBe(true);
    await act(async () => { (document.querySelector('[data-testid="vg-add-confirm"]') as HTMLButtonElement).click(); });
    for (let i = 0; i < 5; i += 1) await act(async () => { await new Promise((r) => setTimeout(r, 5)); });
    const sent = calls.find((c) => c.method === "POST" && c.url.includes("/regions/discover"));
    expect(sent?.body).toEqual({ values: [{ key: "us-east-1" }, { key: "eu-west-1" }] });
    expect(document.querySelector('[data-testid="vg-add-result"]')?.textContent).toContain("1 new region added");
  });
});

describe("Vigil settings", () => {
  const defaults = {
    detectors: { latency: { enabled: ["baseline_how", "latency", "peers"], params: { baseline_how: { weeks: 4, min_dur: "15m" }, latency: { min_rel: 0.2 }, peers: { z: 4 } } } },
    sensitivity: 4, false_positives: { fdr_q: 0.02, ensemble: "primary+1", hard_rules: true },
    tier_overrides: { "0": { sensitivity: 5, min_dur: "10m" } },
    health: { weights: { availability: 0.5, latency: 0.2, errors: 0.15, saturation: 0.1, anomaly_load: 0.05 },
              grade_cutoffs: { healthy: 90, watch: 75, at_risk: 60 }, availability_cap: 69 },
    validator: { engine: null, model: null, adjudicate: true },
    root_cause: { engine: null, model: null, auto_severity: 80, max_per_run: 3, budget_usd: null },
    retention: { default_days: 21, ceiling_days: 90 }, parallelism: { cap: 12, cpu_reserve: 1 },
  };
  const registry = {
    knobs: {
      sensitivity: { label: "Sensitivity", doc: "One knob for how readily Vigil calls something an anomaly." },
      "root_cause.engine": { label: "Root-cause engine", doc: "Set it apart from validation, for example Codex." },
      "root_cause.model": { label: "Root-cause model", doc: "The model that engine uses." },
      "false_positives.ensemble": { label: "Detectors that must agree", doc: "How many must vote.",
                                    options: { "primary+1": "Main and one other.", any: "Any one.", majority: "More than half." } },
    },
    kinds: { latency: "How long requests take." }, aliases: { baseline_how: { min_dur: "min_dur_s" } },
    ensembles: ["primary+1", "any", "majority"], retention_hard_max_days: 90,
    detectors: { baseline_how: { doc: "Same time of week.", params: { min_dur_s: { default: 900, lo: 0, hi: 86400, unit: "seconds", doc: "Windows shorter than this are dropped as blips.", integer: false } } },
                 latency: { doc: "Latency.", params: {} }, peers: { doc: "Peers.", params: {} } },
    kind_detectors: {}, kind_primary: { latency: "latency" },
  };

  it("explains each knob in the engine's words and saves only the changes, at the version it read", async () => {
    routes["/v1/vigil/settings"] = { effective: defaults, defaults, org: { version: 3, settings: {}, updated_by: "ana", updated_at: "2026-12-10T10:00:00Z" } };
    routes["/v1/vigil/settings/registry"] = registry;
    routes["/v1/setup"] = { routing: { sources: [{ engine: "codex", label: "Codex", working: true, models: ["gpt-5-codex"] }] } };
    routes["PUT /v1/vigil/settings"] = { org: { version: 4, settings: {} }, effective: defaults };
    const { SettingsTab } = await import("../app/vigil/settings");
    await mount(<SettingsTab projectId="p1" />);
    const page = host.textContent ?? "";
    expect(page).toContain("One knob for how readily Vigil calls something an anomaly.");
    expect(page).toContain("Set it apart from validation, for example Codex.");
    // A store parameter named differently from S2's still gets S2's explanation.
    expect(host.querySelector('[data-testid="vg-param-availability-baseline_how-min_dur"]')).toBeNull();
    await act(async () => { (host.querySelector('[data-testid="vg-kind-latency"]') as HTMLButtonElement).click(); });
    expect(host.querySelector('[data-testid="vg-param-latency-baseline_how-min_dur"]')?.textContent).toContain("dropped as blips");
    // Root cause on Codex, apart from global routing.
    const engine = host.querySelector('[data-testid="vg-in-root_cause-engine"]') as HTMLSelectElement;
    expect([...engine.options].map((o) => o.value)).toEqual(["", "codex"]);
    await act(async () => {
      const set = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value")!.set!;
      set.call(engine, "codex");
      engine.dispatchEvent(new Event("change", { bubbles: true }));
    });
    await act(async () => { (host.querySelector('[data-testid="vg-in-ensemble-majority"]') as HTMLButtonElement).click(); });
    expect(host.querySelector('[data-testid="vg-settings-savebar"]')?.textContent).toContain("2 changes");
    await act(async () => { (host.querySelector('[data-testid="vg-settings-save"]') as HTMLButtonElement).click(); });
    for (let i = 0; i < 5; i += 1) await act(async () => { await new Promise((r) => setTimeout(r, 5)); });
    const put = calls.find((c) => c.method === "PUT" && c.url.includes("/v1/vigil/settings"));
    expect(put?.body).toEqual({ expected_version: 3, settings: { false_positives: { ensemble: "majority" }, root_cause: { engine: "codex" } } });
  });
});

describe("Health & Reports", () => {
  it("with no run yet, says so and offers New task", async () => {
    routes["/v1/vigil/runs"] = { runs: [] };
    const { HealthHome } = await import("../app/vigil/health-home");
    await mount(<HealthHome projectId="p1" actor="ceo" />);
    expect(host.querySelector('[data-testid="vg-health-empty"]')?.textContent).toContain("No health report yet");
    expect(host.querySelector('[data-testid="vg-health-new-task"]')?.getAttribute("href")).toContain("area=tasks");
  });

  it("shows the fleet grade, availability, groups in priority order and the heatmap from the run's health file", async () => {
    const run = { run_id: "vr_1", org_id: "o", project_id: "ops", task_id: "checkout-weekly", version: 2, status: "complete",
                  file_count: 9, bytes: 2048, checksum: "c", legal_hold: false, period_start: "2026-12-01T00:00:00Z",
                  period_end: "2026-12-08T00:00:00Z", created_at: "2026-12-08T07:00:00Z", expires_at: "2026-12-29T07:00:00Z",
                  deleted_at: null, counts: { problems: 3 }, available: true, tombstone: null };
    const roll = (name: string, score: number | null, members: string[] = [], extra = {}) =>
      ({ name, score, grade: "", availability: 0.9993, traffic: 1, members, ...extra });
    routes["/v1/vigil/runs"] = { runs: [run] };
    routes["/v1/vigil/groups"] = { groups: [{ name: "Standard", tier: 2, restricted: false, rule: null, sort: 1, updated_at: null },
                                            { name: "Big-6", tier: 0, restricted: false, rule: null, sort: 0, updated_at: null }] };
    routes["/v1/vigil/runs/vr_1/files/health.json"] = {
      model: { name: "standard", version: "4" }, fleet: roll("fleet", 84),
      groups: [roll("Standard", 86, ["ca-west-1", "ap-south-2"]), roll("Big-6", 58, ["eu-west-1"], { worst: "eu-west-1" })],
      regions: [roll("eu-west-1", 58), roll("ca-west-1", 89), roll("ap-south-2", null)] };
    routes["/v1/vigil/runs/vr_1/files/problems.json"] = [{ id: "P1", signature: "s", members: [], finding_ids: ["f1"], start: 1733061120,
      end: 1733064720, regions: ["eu-west-1", "us-east-1"], services: ["nginx-edge"], signals: ["worker_rss"], severity: 86,
      origin: "f1", status: "new" }];
    const { HealthHome } = await import("../app/vigil/health-home");
    await mount(<HealthHome projectId="p1" actor="ceo" />);
    expect(host.querySelector('[data-testid="vg-fleet-grade"]')?.textContent).toBe("Watch · 84");
    expect(host.querySelector('[data-testid="vg-fleet-avail"]')?.textContent).toBe("99.93% available");
    expect(host.querySelector('[data-testid="vg-fleet-collected"]')?.textContent).toBe("2 / 3");
    const cards = [...host.querySelectorAll('[data-testid^="vg-gcard-"]')].map((c) => c.getAttribute("data-testid"));
    expect(cards).toEqual(["vg-gcard-Big-6", "vg-gcard-Standard"]);
    expect(host.querySelector('[data-testid="vg-gcard-Big-6"]')?.textContent).toContain("Unhealthy 58");
    // Not collected is grey, never green.
    expect(host.querySelector('[data-testid="vg-heatmap"] [title="ap-south-2"]')).not.toBeNull();
    expect(host.querySelector('[data-testid="vg-prob-P1"]')?.textContent).toContain("Critical · 86");
    expect(host.querySelector('[data-testid="vg-store"]')?.textContent).toContain("kept until Dec 29");
    // The tabs hold what Reliability and AI SRE were.
    const tabs = [...host.querySelectorAll('[role="tab"]')].map((t) => t.textContent);
    expect(tabs).toEqual(["Health", "Reports1", "Problems1", "Incidents", "AI SRE"]);
  });
});
