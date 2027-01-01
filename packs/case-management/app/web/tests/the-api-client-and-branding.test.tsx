import { describe, expect, it, vi } from "vitest";

import { Shell } from "../components/shell";
import { ApiError, httpCaseApi } from "../lib/api/client";
import { mockCaseApi, seedConfig } from "../lib/api/mock";
import { brandStyle } from "../lib/app-context";
import { mount, withOverrides } from "./_render";

function fakeFetch(status: number, body: unknown) {
  return vi.fn(async () => new Response(body === undefined ? "" : JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } }));
}

describe("the typed client", () => {
  it("calls the pack API's paths", async () => {
    const f = fakeFetch(200, {});
    const api = httpCaseApi({ fetch: f as unknown as typeof fetch });
    await api.alerts({ queue_id: "q-aml-high", state: "open" });
    await api.transitionAlert("ALR-000123", "claim");
    await api.verdict("D-1", "approve", "");
    const calls = f.mock.calls as unknown as [string, RequestInit][];
    expect(calls.map((c) => [c[1].method, c[0]])).toEqual([
      ["GET", "/v1/packs/case-mgmt/alerts?queue_id=q-aml-high&state=new%2Cqueued%2Cin_triage%2Cpending_fp_approval"],
      ["POST", "/v1/packs/case-mgmt/alerts/ALR-000123/transition"],
      ["POST", "/v1/packs/case-mgmt/decisions/D-1/verdict"],
    ]);
    expect(JSON.parse(String(calls[1][1].body))).toEqual({ action: "claim" });
  });

  it("reads the case-core envelopes and field names into the screens' shapes", async () => {
    const alerts = { alerts: [{ alert_id: "ALR-000123", type: "aml_tm", risk_band: "high", risk_score: 82,
      amount_total: "48000.00", state: "queued", ingested_at: "2026-12-29T04:00:00Z", sla_due_at: "2026-12-31T04:00:00Z",
      subject: { display_name: "Subject C-0001", masked: true }, sla: "red" }] };
    const queues = { queues: [{ id: "q-aml-high", name: "AML – High risk", alert_types: ["aml_tm"], open: 40,
      oldest_age_hours: 41, breaching_within_horizon: 12, clearance_rate_per_hour: 1 }] };
    const f = vi.fn(async (url: string) => new Response(JSON.stringify(url.includes("/queues") ? queues : alerts), { status: 200 }));
    const api = httpCaseApi({ fetch: f as unknown as typeof fetch, token: () => "t-1" });
    const page = await api.alerts({});
    expect(page.items[0]).toMatchObject({ alert_id: "ALR-000123", subject_display: "Subject C-0001", amount_total: 48000, breached: true });
    expect((await api.queues())[0]).toMatchObject({ queue_id: "q-aml-high", open_count: 40, breaching_4h: 12, clearance_per_hour: 1 });
    expect((f.mock.calls[0] as unknown as [string, RequestInit])[1].headers).toEqual({ Authorization: "Bearer t-1" });
  });

  it("turns a refused move into an ApiError with the allowed moves", async () => {
    const api = httpCaseApi({ fetch: fakeFetch(409, { reason: "You are the maker", allowed: ["return", "reject"] }) as unknown as typeof fetch });
    const err = await api.verdict("D-1", "approve", "").catch((e) => e);
    expect(err).toBeInstanceOf(ApiError);
    expect(err).toMatchObject({ status: 409, message: "You are the maker", allowed: ["return", "reject"] });
  });

  it("reads a SAR 404 as no SAR, and a dropped connection in words", async () => {
    expect(await httpCaseApi({ fetch: fakeFetch(404, { detail: "Not Found" }) as unknown as typeof fetch }).sar("CASE-2026-0042")).toBeNull();
    const down = httpCaseApi({ fetch: (async () => { throw new TypeError("fetch failed"); }) as unknown as typeof fetch });
    await expect(down.me()).rejects.toMatchObject({ status: 0, message: "The case service is not answering. Try again shortly." });
  });
});

describe("branding from the overlay", () => {
  it("shows the org name and applies the primary colour as the accent token", async () => {
    const cfg = seedConfig();
    cfg.branding.org_name = "Harbour Savings (sample)";
    cfg.branding.primary_color = "#0F7A4D";
    const el = await mount(<Shell active="/"><p>body</p></Shell>, withOverrides(mockCaseApi(), { config: async () => cfg }));
    expect(el.querySelector(".cm-org")?.textContent).toBe("Harbour Savings (sample)");
    expect((el.querySelector(".cm-app") as HTMLElement).style.getPropertyValue("--accent")).toBe("#0F7A4D");
    expect(el.querySelector('[aria-current="page"]')?.textContent).toBe("Queue");
  });

  it("falls back to the pack default for a colour that is not a hex value", () => {
    const cfg = seedConfig();
    cfg.branding.primary_color = "red; background: url(x)";
    expect(brandStyle(cfg)).toEqual({ "--accent": "#2457C5" });
  });
});
