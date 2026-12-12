// @vitest-environment happy-dom

/**
 * Operation Vigil P1 (DESIGN-team-packs §5–§7): Start from a dashboard, the preview against
 * Grafana thresholds, thresholds in the signal editor, the noise profile, neutral fleet names.
 */
import React, { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  breachesOf, thresholdPatch, thresholdsOf, persistenceWords, signalPreviews, thresholdSourceWords, thresholdWords, understood,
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
    expect(breachesOf({ threshold_breaches: [{ signal: "a", band: "sev3" }, { signal: "a", band: "sev2", kind: "spike" }] }))
      .toEqual({ breaches: [{ signal: "a", band: "sev3" }], spikes: [{ signal: "a", band: "sev2", kind: "spike" }] });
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
