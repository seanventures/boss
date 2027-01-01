// @vitest-environment node
// The status-provider interface: both stubs conform, and a provider that falls short is named
// finding by finding (the disputes and claims packs run providerFindings on their real ones).
import { describe, expect, it } from "vitest";

import { assertStatusProvider, projectItem, providerFindings } from "../server/provider.mjs";
import { createClaimsStub } from "../server/providers/claims-stub.mjs";
import { createDisputesStub } from "../server/providers/disputes-stub.mjs";

describe.each([["disputes", createDisputesStub], ["claims", createClaimsStub]])("the %s stub", (_name, make) => {
  it("conforms to the interface", () => {
    expect(providerFindings(make())).toEqual([]);
  });

  it("finds its customers by contact, case-insensitively, and nobody else", async () => {
    const p = make();
    const items = await Promise.all((await p.listItems("x")).map((i) => i.ref));
    expect(items).toEqual([]);
    const first = (await p.getItem((await p.listItems(p.kind === "claim" ? "cust-c-001" : "cust-d-001"))[0].ref));
    const customer = await p.getCustomer(first.customer_id);
    expect(await p.findCustomerByContact(customer.email.toUpperCase())).toEqual(customer);
    expect(await p.findCustomerByContact("nobody@example.test")).toBeNull();
  });

  it("every item projects to the customer shape with known statuses", async () => {
    const p = make();
    for (const cid of ["cust-d-001", "cust-d-002", "cust-c-001", "cust-c-002"]) {
      for (const row of await p.listItems(cid)) {
        const view = projectItem(p, await p.getItem(row.ref));
        expect(view.status_text, row.ref).not.toBe("");
        for (const t of view.timeline) expect(p.statuses.map((s) => s.key)).toContain(t.status);
      }
    }
  });

  it("uses synthetic contacts only", () => {
    const p = make();
    return Promise.all(["cust-d-001", "cust-d-002", "cust-c-001", "cust-c-002"].map(async (id) => {
      const c = await p.getCustomer(id);
      if (c) expect(c.email).toMatch(/@example\.test$/);
    }));
  });
});

describe("providerFindings", () => {
  it("names every gap at once", () => {
    const findings = providerFindings({ kind: "Bad Kind", labels: {}, statuses: [
      { key: "open", label: "Open", customer_text: "" }, { key: "open", label: "", customer_text: "x" }] });
    expect(findings).toEqual(expect.arrayContaining([
      expect.stringContaining("kind"),
      expect.stringContaining("labels"),
      "findCustomerByContact must be a function",
      "getItem must be a function",
      "statuses[0].customer_text is empty",
      "statuses[1].key open is listed twice",
      "statuses[1].label is empty",
      "at least one status must be terminal",
    ]));
    expect(() => assertStatusProvider({})).toThrow(/not a status provider/);
  });

  it("an unknown document status projects as requested, an unknown message author as the team", () => {
    const p = createDisputesStub();
    const view = projectItem(p, { ref: "R", title: "t", status: "received",
      requested_documents: [{ id: "d", label: "L", status: "deleted_by_staff" }],
      messages: [{ id: "m", at: "2026-12-01T00:00:00Z", from: "adjuster", body: "b" }] });
    expect(view.requested_documents[0].status).toBe("requested");
    expect(view.messages[0].from).toBe("team");
  });
});
