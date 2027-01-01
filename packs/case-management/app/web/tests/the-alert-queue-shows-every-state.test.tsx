import { describe, expect, it, vi } from "vitest";

import { AlertQueue } from "../components/alert-queue";
import { ApiError } from "../lib/api/client";
import { mockCaseApi } from "../lib/api/mock";
import { button, buttons, click, field, key, mount, never, type, withOverrides } from "./_render";

describe("the alert queue", () => {
  it("says it is loading while the alerts are on their way", async () => {
    const el = await mount(<AlertQueue />, withOverrides(mockCaseApi(), { alerts: never }));
    expect(el.querySelector('[role="status"]')?.textContent).toMatch(/Loading alerts/);
  });

  it("says what failed and retries", async () => {
    const base = mockCaseApi();
    const alerts = vi.fn().mockRejectedValueOnce(new ApiError({ status: 503, reason: "The case service is not answering." }))
      .mockImplementation(base.alerts);
    const el = await mount(<AlertQueue />, withOverrides(base, { alerts }));
    expect(el.querySelector('[role="alert"]')?.textContent).toMatch(/not answering/);
    await click(button(el, "Retry"));
    expect(el.querySelector("tbody")?.textContent).toMatch(/ALR-000123/);
  });

  it("says nothing matches and clears the filters", async () => {
    const el = await mount(<AlertQueue />);
    await type(field(el, "Search"), "no-such-alert");
    expect(el.textContent).toMatch(/No alerts match/);
    await click(button(el, "Clear filters"));
    expect(el.querySelectorAll("tbody tr").length).toBeGreaterThan(0);
  });

  it("lists open alerts soonest SLA first, with queue load and SLA badges", async () => {
    const el = await mount(<AlertQueue />);
    const ids = [...el.querySelectorAll("tbody tr td:first-child .cm-mono")].map((n) => n.textContent);
    expect(ids[0]).toBe("ALR-000126"); // already breached
    expect(ids[1]).toBe("ALR-000124"); // 2 h left
    expect(el.querySelector(".cm-sla-breached")?.textContent).toMatch(/over/);
    expect(el.querySelector(".cm-sla-warn")).not.toBeNull();
    expect(el.textContent).toMatch(/12 breach < 4 h/);
    // PII stays masked in the list: subjects by their display label only.
    expect(el.textContent).toMatch(/Customer A/);
  });

  it("claims with the button and with the C key, J moving the cursor", async () => {
    const api = mockCaseApi({ user: "u-analyst-1" });
    const spy = vi.spyOn(api, "transitionAlert");
    const el = await mount(<AlertQueue />, api);
    await click(buttons(el, "Claim")[0]);
    expect(spy).toHaveBeenCalledWith("ALR-000126", "claim");
    await key("j"); await key("j");
    await key("c");
    expect(spy).toHaveBeenCalledTimes(2);
    expect(el.textContent).toMatch(/claimed/);
  });

  it("asks for a reason and a note before a false-positive close", async () => {
    const api = mockCaseApi({ user: "u-analyst-1" });
    const spy = vi.spyOn(api, "transitionAlert");
    const el = await mount(<AlertQueue />, api);
    await click(button(el, "Close FP"));
    const dialog = el.querySelector('[role="dialog"]') as HTMLElement;
    expect(dialog).not.toBeNull();
    const send = button(dialog, "Send for approval");
    expect(send.disabled).toBe(true);
    await type(field(dialog, "Reason"), "FP-EXPLAINED-BUSINESS");
    await type(field(dialog, "Note"), "Seasonal trade, invoices on file");
    expect(send.disabled).toBe(false);
    await click(send);
    expect(spy).toHaveBeenCalledWith("ALR-000124", "close_fp", { reason_code: "FP-EXPLAINED-BUSINESS", note: "Seasonal trade, invoices on file" });
  });

  it("never lets the maker approve their own false-positive close", async () => {
    const mine = mockCaseApi({ user: "u-analyst-2" });
    // Analyst 2 made ALR-000127's FP close; give them the checker role too.
    const me = await mine.me();
    const api = withOverrides(mine, { me: async () => ({ ...me, roles: ["analyst", "checker"] }) });
    const el = await mount(<AlertQueue />, api);
    const row = [...el.querySelectorAll("tbody tr")].find((r) => r.textContent?.includes("ALR-000127")) as HTMLElement;
    const approve = button(row, "Approve");
    expect(approve.disabled).toBe(true);
    expect(approve.title).toBe("You are the maker");
  });
});
