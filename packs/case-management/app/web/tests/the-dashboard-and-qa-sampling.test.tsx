import { describe, expect, it, vi } from "vitest";

import { Dashboard } from "../components/dashboard";
import { QaSampling } from "../components/qa-sampling";
import { ApiError } from "../lib/api/client";
import { mockCaseApi, seedDashboard } from "../lib/api/mock";
import { button, buttons, click, field, mount, never, type, withOverrides } from "./_render";

const fail = () => Promise.reject(new ApiError({ status: 502, reason: "The case service answered 502." }));

describe("the dashboard", () => {
  it("says it is loading, what failed, and when the range is empty", async () => {
    const base = mockCaseApi({ user: "u-mlro-1" });
    expect((await mount(<Dashboard />, withOverrides(base, { dashboard: never }))).textContent).toMatch(/Loading metrics/);
    expect((await mount(<Dashboard />, withOverrides(base, { dashboard: fail }))).querySelector('[role="alert"]')?.textContent).toMatch(/502/);
    const empty = { ...seedDashboard(), tiles: [], inflow: [] };
    expect((await mount(<Dashboard />, withOverrides(base, { dashboard: async () => empty }))).textContent).toMatch(/No activity in this range/);
  });

  it("shows linked tiles and labelled bars, and refetches on a filter", async () => {
    const api = mockCaseApi({ user: "u-mlro-1" });
    const spy = vi.spyOn(api, "dashboard");
    const el = await mount(<Dashboard />, api);
    const tiles = [...el.querySelectorAll("a.cm-tile")];
    expect(tiles.length).toBe(6);
    expect(tiles[0].getAttribute("href")).toBe("/?state=open");
    expect(el.textContent).toMatch(/SLA met.*93\.4%/);
    // Every bar carries its number in text, never colour alone.
    expect([...el.querySelectorAll(".cm-bar-value")].length).toBe(18);
    await type(field(el, "Queue"), "q-aml-high");
    expect(spy).toHaveBeenLastCalledWith({ from: "2026-12-01", to: "2026-12-30", queue_id: "q-aml-high" });
  });
});

describe("QA sampling", () => {
  it("says it is loading, what failed, and that no sample is drawn", async () => {
    const base = mockCaseApi({ user: "u-qa-1" });
    expect((await mount(<QaSampling />, withOverrides(base, { qaSamples: never }))).textContent).toMatch(/Loading samples/);
    expect((await mount(<QaSampling />, withOverrides(base, { qaSamples: fail }))).querySelector('[role="alert"]')).not.toBeNull();
    expect((await mount(<QaSampling />, withOverrides(base, { qaSamples: async () => [] }))).textContent).toMatch(/No sample drawn yet/);
  });

  it("scores an item; a fail needs a finding", async () => {
    const api = mockCaseApi({ user: "u-qa-1" });
    const spy = vi.spyOn(api, "submitQaReview");
    const el = await mount(<QaSampling />, api);
    expect(el.textContent).toMatch(/2\/3 reviewed · 1 fail/);
    await click(button(el, "Review"));
    const dialog = el.querySelector('[role="dialog"]') as HTMLElement;
    const fail = [...dialog.querySelectorAll<HTMLInputElement>('input[name="qa-result"]')][2];
    await click(fail);
    expect(button(dialog, "Submit").disabled).toBe(true);
    await type(field(dialog, "Finding"), "Reason code does not match the evidence");
    await click(button(dialog, "Submit"));
    expect(spy).toHaveBeenCalledWith("QA-2026-W52", expect.objectContaining({ item_ref: "ALR-000091", result: "fail" }));
    expect(el.textContent).toMatch(/Fail · 0/);
  });

  it("is read only for anyone but a QA reviewer", async () => {
    const el = await mount(<QaSampling />, mockCaseApi({ user: "u-mlro-1" }));
    expect(buttons(el, "Review").length).toBe(0);
  });
});
