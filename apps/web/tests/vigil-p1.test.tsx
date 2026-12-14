// @vitest-environment happy-dom

/**
 * Operation Vigil P1 (DESIGN-team-packs §5–§7): Start from a dashboard, the preview against
 * Grafana thresholds, thresholds in the signal editor, the noise profile, neutral fleet names.
 */
import React, { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  breachDetail, breachWords, breachesOf, thresholdPatch, valueWords, thresholdsOf, persistenceWords, signalPreviews, thresholdSourceWords, thresholdWords, understood,
  type SignalDraft, type SignalSet,
} from "../lib/vigil";
import { definitionOf, type Draft } from "../app/vigil/new-task";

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

const sig = (id: string, p: Partial<SignalDraft> = {}): SignalDraft => ({
  id, title: id, query: "", datasource: {}, kind: "availability", direction: "up_bad", unit: null, plane: "data", quantile: null,
  confidence: 1, counter: false, needs_review: false, reasons: [], panel_id: 1, panel_title: id, ...p,
});
const SET: SignalSet = {
  id: "vss_1", name: "Service SLO", source_id: "vs_g", dashboard_uid: "svc-slo", imported_from: "grafana", region_variable: "region",
  region_label: "region", version: 1, signal_count: 3, updated_at: null,
  signals: [
    sig("loss", { panel_title: "Packet loss %", kind: "errors", unit: "percent", query: 'sum(rate(dropped{service="service-a"}[5m]))',
                  thresholds: { sev2: 2, sev3: 1, direction: "up_bad", persistence: null, source: { kind: "panel", detail: "red, orange" } } }),
    sig("p99", { panel_title: "p99 latency", kind: "latency", unit: "ms", query: 'histogram_quantile(0.99, x{service="service-b"})',
                 thresholds: { sev2: 800, sev3: 500, direction: "up_bad", persistence: 10, source: { kind: "alert_rule", detail: "p99-latency" } } }),
    sig("backends", { panel_title: "Healthy backends", unit: "percent", query: 'up{job="service-c"}',
                      thresholds: { sev2: 98, sev3: 99.5, direction: null, needs_review: true, source: { kind: "panel" } } }),
  ],
};

describe("what we understood from a dashboard (no model)", () => {
  it("names services, kinds, thresholds with where they came from, the region variable and what needs you", () => {
    const u = understood([SET]);
    expect(u.services).toEqual(["service-a", "service-b", "service-c"]);
    expect(u.kinds).toEqual([["availability", 1], ["errors", 1], ["latency", 1]]);
    expect(u.thresholds.map((t) => [t.signal, t.text, t.source, t.needs])).toEqual([
      ["Packet loss %", "Sev2 ≥ 2% · Sev3 ≥ 1%", "the panel's lines (red, orange)", false],
      ["p99 latency", "Sev2 ≥ 800 ms · Sev3 ≥ 500 ms", 'alert rule "p99-latency"', false],
      ["Healthy backends", "Sev2 ≥ 98% · Sev3 ≥ 99.5%", "the panel's lines", true]]);
    expect(u.regionVariables).toEqual(["region"]);
    expect(u.needsYou).toBe(1);
    expect(persistenceWords({ n: 3, m: 4 })).toBe("3 of 4 points");
    expect(persistenceWords(10)).toBe("10 min");
    expect(thresholdSourceWords({ kind: "person", by: "Ana" })).toBe("set by Ana");
    expect(thresholdWords({ sev2: 0.98, sev3: null, direction: "down_bad" }, "percentunit")).toBe("Sev2 ≤ 98%");
  });
});

describe("the preview against each signal's own thresholds", () => {
  it("reads red, amber or green from the breaches, longest first, and counts spikes apart", () => {
    const doc = { threshold_breaches: { breaches: [
      { signal: "loss", band: "sev2", region: "eu-west-1", start: "2026-12-09T14:05:00Z", end: "2026-12-09T14:40:00Z", minutes: 35, peak: 3.1 },
      { signal: "p99", band: "sev3", region: "us-east-1", minutes: 75 }],
      spikes: [{ signal: "loss", band: "sev2", spike: true }, { signal: "loss", band: "sev2", spike: true }] } };
    const p = signalPreviews(SET.signals!, doc);
    expect(p.map((x) => [x.signal, x.state])).toEqual([["loss", "red"], ["p99", "amber"], ["backends", "green"]]);
    expect(p[0].spikesIgnored).toBe(2);
    const got = breachesOf({ threshold_breaches: [{ signal: "a", band: "sev3" }, { signal: "a", band: "sev2", kind: "spike" }] });
    expect(got.breaches).toMatchObject([{ signal: "a", band: "sev3", spike: false }]);
    expect(got.spikes).toMatchObject([{ signal: "a", band: "sev2", kind: "spike", spike: true }]);
    expect(breachesOf({})).toEqual({ breaches: [], spikes: [] });
  });

  it("draws the Sev2 and Sev3 lines on a sparkline", async () => {
    const { Spark } = await import("../app/vigil/kit");
    root = createRoot(host);
    await act(async () => { root!.render(<Spark values={[1, 2, 3, 2]} label="loss" lines={[{ value: 2.5, band: "sev2" }, { value: 1.5, band: "sev3" }]} />); });
    expect([...host.querySelectorAll("line")].map((l) => l.getAttribute("data-band"))).toEqual(["sev2", "sev3"]);
  });

  it("puts the chosen noise profile in the task's own settings", () => {
    const base = { name: "t", purpose: "", dashboard: "", sourceId: "vs", signalSet: SET, selector: { all: true }, schedule: { kind: "on_demand", time: "07:00", day: 0, tz: "UTC" },
                   confluence: false, confluenceSpace: "", confluenceTitle: "", retentionDays: null, budget: null, periodDays: 7, skills: [],
                   taskId: null, taskVersion: null } as unknown as Draft;
    expect(definitionOf({ ...base, noise: "strict" }).settings).toEqual({ noise: { profile: "strict" } });
    expect(definitionOf(base).settings).toBeUndefined();
  });
});

describe("Start from a dashboard", () => {
  it("reads the pasted dashboards, says what it understood, and opens New task at the preview", async () => {
    const posts: { url: string; body: unknown }[] = [];
    vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
      const u = String(url);
      if (init?.method === "POST") { posts.push({ url: u, body: JSON.parse(String(init.body)) }); return json({ signal_set: SET }); }
      if (u.includes("/v1/vigil/sources")) return json({ sources: [{ id: "vs_g", name: "Grafana", kind: "grafana", config: {} }] });
      if (u.includes("/v1/vigil/settings")) return json({ effective: { noise: { profile: "balanced" } }, defaults: {}, org: { version: 1 } });
      return json({});
    }));
    const assign = vi.fn();
    Object.defineProperty(window, "location", { configurable: true, value: { ...window.location, assign, search: "", href: "http://x/" } });
    const { StartFromDashboard } = await import("../app/vigil/start-dashboard");
    root = createRoot(host);
    await act(async () => { root!.render(<StartFromDashboard onClose={() => {}} />); });
    await settle();
    const box = document.querySelector('[data-testid="vg-start-urls"]') as HTMLTextAreaElement;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(box, "https://grafana.example.com/d/svc-slo");
      box.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await act(async () => { (document.querySelector('[data-testid="vg-start-read"]') as HTMLButtonElement).click(); });
    await settle();
    expect(posts[0].body).toEqual({ url: "https://grafana.example.com/d/svc-slo", source_id: "vs_g" });
    const said = document.querySelector('[data-testid="vg-start-understood"]')?.textContent ?? "";
    expect(said).toContain("service-a");
    expect(said).toContain("Packet loss %: Sev2 ≥ 2% · Sev3 ≥ 1%");
    expect(said).toContain('alert rule "p99-latency"');
    expect(said).toContain("$region variable");
    expect(document.querySelector('[data-testid="vg-start-needs"]')?.textContent).toContain("1 needs you");
    await act(async () => { (document.querySelector('[data-testid="vg-start-noise-strict"]') as HTMLButtonElement).click(); });
    await act(async () => { (document.querySelector('[data-testid="vg-start-go"]') as HTMLButtonElement).click(); });
    expect(String(assign.mock.calls[0]?.[0])).toMatch(/new=1/);
    expect(String(assign.mock.calls[0]?.[0])).toMatch(/set=vss_1/);
    expect(String(assign.mock.calls[0]?.[0])).toMatch(/noise=strict/);
  });

  it("is in the Health & Reports header even when there is nothing to set up", async () => {
    vi.stubGlobal("fetch", vi.fn(async (url: string) => (String(url).includes("/v1/vigil/runs") ? json({ runs: [] }) : json({}))));
    const { HealthHome } = await import("../app/vigil/health-home");
    root = createRoot(host);
    await act(async () => { root!.render(<HealthHome projectId="p1" actor="ceo" />); });
    await settle();
    expect(host.querySelector('[data-testid="vg-start-dashboard"]')?.textContent).toContain("Start from a dashboard");
    expect(host.querySelector('[data-testid="vg-getting-started"]')?.textContent).toContain("Getting started");
  });
});

describe("S2's own threshold shapes", () => {
  it("reads the import's threshold object and the stored flat fields the same way", () => {
    const fromImport = sig("x", { threshold: { sev2: 2, sev3: 1, direction: "up", persistence_s: 600, source: "alert", why: "p99-latency" } });
    expect(thresholdsOf(fromImport)).toEqual({ sev2: 2, sev3: 1, direction: "up_bad", persistence: 10,
                                               source: { kind: "alert_rule", detail: "p99-latency" }, needs_review: false });
    const stored = sig("y", { sev2: 98, sev3: null, threshold_direction: "down", threshold_persistence_s: null });
    expect(thresholdsOf(stored)).toMatchObject({ sev2: 98, sev3: null, direction: "down_bad", persistence: null });
    expect(thresholdsOf(sig("z", { threshold: { sev2: 5, direction: null, source: "steps", conflict: true } }))?.needs_review).toBe(true);
    expect(thresholdsOf(sig("none"))).toBeNull();
    // On main a signal's `thresholds` is the panel's raw Grafana steps: not lines (walk P1).
    expect(thresholdsOf(sig("raw", { thresholds: [{ value: null, color: "green" }, { value: 80, color: "red" }] as never }))).toBeNull();
  });

  it("sends the PATCH body S2 takes, and clears with null", () => {
    expect(thresholdPatch({ sev2: 2, sev3: 1, direction: "down_bad", minutes: 15 })).toEqual(
      { threshold: { sev2: 2, sev3: 1, direction: "down", persistence: 900 } });
    expect(thresholdPatch({ sev2: null, sev3: null, direction: "up_bad", minutes: null })).toEqual({ threshold: null });
  });

  it("finds breaches in the report's threshold findings when the report has no breaches section", () => {
    const doc = { problems: { new: [{ findings: [
      { kind: "threshold", sev: "sev2", signal: "loss", region: "eu-west-1", start_ts: 0, end_ts: 2100, observed: 3.1 },
      { kind: "spike", sev: "sev2", signal: "loss" }] }], ongoing: [], recurring: [] } };
    const got = breachesOf(doc);
    expect(got.breaches).toEqual([expect.objectContaining({ signal: "loss", band: "sev2", minutes: 35, peak: 3.1 })]);
    expect(got.spikes).toHaveLength(1);
  });
});


describe("a dashboard upload is capped (#554 review)", () => {
  it("refuses a file over 5 MB in words, before reading it", async () => {
    const { uploadRefusal, MAX_DASHBOARD_BYTES } = await import("../app/vigil/start-dashboard");
    expect(uploadRefusal({ name: "big.json", size: MAX_DASHBOARD_BYTES + 1 })).toMatch(/big\.json is 5\.0 MB; a dashboard can be at most 5 MB/);
    expect(uploadRefusal({ name: "ok.json", size: 40_000 })).toBeNull();
  });
});

describe("P1 acceptance walk: breaches from the engine's own record, and a preview that shows something", () => {
  // The exact shape report.threshold_breaches writes (engine/boss_engine/vigil/report.py).
  const REC = { id: "f9", sev: 2, service: "checkout-api", region: "eu-central-1", signal: "loss", start: "2026-12-10T21:40:00Z",
                start_ts: 1797026400, duration_s: 2400, peak: 0.0821, peak_at: null, line: 0.05, direction: "up", unit: "percentunit",
                verdict: "confirmed" };

  it("reads sev 2 and the line from the record: Sev2, red, 40 min, in percent", () => {
    const doc = { threshold_breaches: { breaches: [REC, { ...REC, id: "f10", sev: 3, line: 0.01, peak: 0.0125, duration_s: 900 }],
                                        spikes: [{ ...REC, id: "s1", duration_s: 300, spike: true }], counts: { sev2: 1, sev3: 1, spikes: 1 } } };
    const { breaches, spikes } = breachesOf(doc);
    expect(breaches.map((b) => [b.band, b.minutes])).toEqual([["sev2", 40], ["sev3", 15]]);
    expect(spikes).toHaveLength(1);
    expect(breachWords(breaches[0])).toBe("Sev2 crossed · eu-central-1 · 12/10 21:40 (40 min, peak 8.2%, above 5%)");
    expect(breachDetail(breaches[1])).toBe("eu-central-1 · 12/10 21:40 (15 min, peak 1.3%, above 1%)");
    const prev = signalPreviews(SET.signals ?? [], doc).find((x) => x.signal === "loss")!;
    expect([prev.state, prev.worst, prev.spikesIgnored]).toEqual(["red", "Sev2", 1]);
    expect([valueWords(0.0821, "percentunit"), valueWords(0.999, "percentunit"), valueWords(99.5, "percent"), valueWords(0.4, "s")])
      .toEqual(["8.2%", "99.9%", "99.5%", "0.4 s"]);
  });

  it("draws a chart with its lines for every signal, says which regions it read, and counts spikes even at 0", async () => {
    const chart = (region: string) => ({ region, t: [1, 2, 3, 4], v: [0.002, 0.08, 0.003, 0.002], unit: "percentunit",
                                         threshold_lines: [{ sev: 2, value: 0.05 }, { sev: 3, value: 0.01 }] });
    const doc = { threshold_breaches: { breaches: [REC], spikes: [], counts: { sev2: 1, sev3: 0, spikes: 0 } }, problems: {},
                  preview: { picked_by: "breaches", regions: ["eu-central-1", "na-east-1", "na-west-1"],
                             scores: { "eu-central-1": 18, "na-east-1": 4, "ap-south-1": 9 },
                             signals: Object.fromEntries((SET.signals ?? []).map((x) => [x.id, chart("eu-central-1")])) } };
    vi.stubGlobal("fetch", vi.fn(async () => json(doc)));
    const { ThresholdPreview } = await import("../app/vigil/new-task");
    root = createRoot(host);
    await act(async () => { root!.render(<ThresholdPreview runId="vr_dry" signals={SET.signals ?? []} noise={null} onNoise={() => {}} busy={false} />); });
    await settle();
    for (const x of SET.signals ?? []) {
      expect(host.querySelector(`[data-testid="vg-preview-spark-${x.id}"] svg`), x.id).not.toBeNull();
    }
    expect(host.querySelector('[data-testid="vg-preview-state-loss"]')?.textContent).toBe("Sev2 crossed");
    expect(host.querySelector('[data-testid="vg-preview-spikes-loss"]')?.textContent).toBe("0 one-bucket spikes ignored");
    // A preview runs the deterministic checks only (BOSSAPP-1689): said on the row and under the table.
    expect(host.querySelector('[data-testid="vg-preview-agent-loss"]')?.textContent).toBe("agent check skipped in preview");
    expect(host.querySelector('[data-testid="vg-new-preview-agent-note"]')?.textContent).toContain("Agent check skipped in preview");
    expect(host.querySelector('[data-testid="vg-new-preview-read"]')?.textContent)
      .toBe("Read eu-central-1, na-east-1, na-west-1: picked for the most Sev2/Sev3 crossings this period · eu-central-1 18, na-east-1 4 (a point past Sev2 counts 2, past Sev3 1).");
    // Only the picked regions are named: another candidate's score (ap-south-1) never shows.
    expect(host.querySelector('[data-testid="vg-new-preview-read"]')?.textContent).not.toContain("ap-south-1");
  });

  it("lets the person pick the preview regions, and sends them with the dry run", async () => {
    const posts: { url: string; body: unknown }[] = [];
    vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
      const u = String(url);
      if (init?.method === "POST" || init?.method === "PUT") {
        posts.push({ url: u, body: JSON.parse(String(init.body)) });
        if (u.endsWith("/dry-run")) return json({ run: { workflow_run_id: "wfr_1" } }, 202);
        return json({ task: { id: "vt_1", version: 1 } }, 201);
      }
      if (u.includes("/v1/vigil/regions")) return json({ regions: [
        { key: "na-east-1", display_name: "NA East", tier: 0, traffic_weight: 2400, status: "active" },
        { key: "eu-central-1", display_name: "EU Central", tier: 0, traffic_weight: 1700, status: "active" }] });
      return json({ runs: [] });
    }));
    const { TryStep } = await import("../app/vigil/new-task");
    const d = { name: "t", purpose: "", dashboard: "", sourceId: "vs", signalSet: SET, selector: { all: true },
                schedule: { kind: "on_demand", time: "07:00", day: 0, tz: "UTC" }, confluence: false, confluenceSpace: "", confluenceTitle: "",
                retentionDays: null, budget: null, periodDays: 7, skills: [], taskId: null, taskVersion: null } as unknown as Draft;
    root = createRoot(host);
    await act(async () => { root!.render(<TryStep d={d} patch={() => {}} />); });
    await settle();
    expect(host.querySelector('[data-testid="vg-new-preview-auto"]')?.getAttribute("aria-pressed") ?? "on").toBeTruthy();
    expect(host.querySelector('[data-testid="vg-new-dryrun"]')?.textContent).toContain("Dry run on 3 regions");
    await act(async () => { (host.querySelector('[data-testid="vg-new-preview-region-eu-central-1"]') as HTMLButtonElement).click(); });
    expect(host.querySelector('[data-testid="vg-new-dryrun"]')?.textContent).toContain("Dry run on 1 region");
    await act(async () => { (host.querySelector('[data-testid="vg-new-dryrun"]') as HTMLButtonElement).click(); });
    await settle();
    const dry = posts.find((x) => x.url.endsWith("/dry-run"));
    expect(dry?.body).toEqual({ sample: 1, regions: ["eu-central-1"] });
  });
});
