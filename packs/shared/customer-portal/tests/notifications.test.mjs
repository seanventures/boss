// @vitest-environment node
// Notifications: one G13 template per status change, overlay branding, in-app always, email
// rate-limited per item, deduplicated, and never carrying case detail.
import { describe, expect, it } from "vitest";

import { DEFAULT_TEMPLATES } from "../../../../templates/apps/transactional-email/stacks/node/email/templates.mjs";
import { emailTheme, portalConfig } from "../server/config.mjs";
import { createClaimsStub } from "../server/providers/claims-stub.mjs";
import { createDisputesStub } from "../server/providers/disputes-stub.mjs";
import { portalTemplates, statusTemplateName } from "../server/templates.mjs";
import { clock, g13Mailer, makePortal, render, validateTemplates } from "./support.mjs";

const HOUR = 3_600_000;

describe("templates", () => {
  const disputes = createDisputesStub();
  const claims = createClaimsStub();
  const templates = portalTemplates(disputes, claims);

  it("are a valid G13 template set with one template per status of each pack", () => {
    expect(() => validateTemplates(templates)).not.toThrow();
    for (const p of [disputes, claims]) {
      for (const s of p.statuses) expect(templates[statusTemplateName(p, s.key)], s.key).toBeDefined();
    }
    for (const name of Object.keys(templates)) {
      expect(name.startsWith("portal_"), `${name} would shadow a G13 template`).toBe(true);
      expect(DEFAULT_TEMPLATES[name]).toBeUndefined();
    }
  });

  it("render through G13 with the customer words for the status", () => {
    const msg = render(templates, "portal_claim_adjuster_assigned",
      { appName: "Example Mutual", url: "https://portal.example.test/portal/items/CLM-2001", ref: "CLM-2001" });
    expect(msg.subject).toBe("Your claim CLM-2001: Adjuster assigned");
    expect(msg.text).toContain("An adjuster is looking after your claim");
    expect(msg.html).toContain('href="https://portal.example.test/portal/items/CLM-2001"');
    expect(msg.class).toBe("transactional");
  });

  it("escape everything a person or a pack supplied, and keep CR/LF out of the subject", () => {
    const msg = render(templates, "portal_dispute_received",
      { appName: "<b>Org</b>", url: "https://portal.example.test/x?a=1&b=\"2\"", ref: "DSP-1\r\nBcc: x@example.test" });
    expect(msg.html).not.toContain("<b>Org</b>");
    expect(msg.html).toContain("&lt;b&gt;Org&lt;/b&gt;");
    expect(msg.html).toContain("&amp;b=&quot;2&quot;");
    expect(msg.subject).not.toMatch(/[\r\n]/);
  });

  it("take the overlay's branding, and refuse a colour white text cannot be read on", () => {
    const cfg = portalConfig({ branding: { portal_org_name: "Example Bank", portal_primary_color: "#0b5d3b",
      portal_logo_url: "https://cdn.example.test/logo.png" } });
    const msg = render(templates, "portal_sign_in",
      { appName: cfg.branding.orgName, url: "https://portal.example.test/s", code: "123456", minutes: 15 },
      emailTheme(cfg.branding));
    expect(msg.subject).toBe("Your Example Bank sign-in link");
    expect(msg.html).toContain("background:#0b5d3b");
    expect(msg.html).toContain('src="https://cdn.example.test/logo.png"');
    expect(portalConfig({ branding: { portal_primary_color: "#ffff00" } }).branding.primaryColor).toBe("#1e4f8c");
    expect(portalConfig({ branding: { portal_primary_color: "red;background:url(x)" } }).branding.primaryColor).toBe("#1e4f8c");
    expect(portalConfig({ branding: { portal_logo_url: "javascript:alert(1)" } }).branding.logoUrl).toBe("");
  });
});

describe("notify()", () => {
  it("a status change makes an in-app notification and sends that status's email", async () => {
    const { portal, provider, mailer, store } = makePortal();
    const out = await portal.notify(provider.setStatus("DSP-1001", "provisional_credit"));
    expect(out).toMatchObject({ email: "sent", template: "portal_dispute_provisional_credit" });
    expect(mailer.outbox).toHaveLength(1);
    expect(mailer.outbox[0]).toMatchObject({ to: "customer.one@example.test",
      subject: "Your dispute DSP-1001: Temporary credit issued" });
    expect(mailer.outbox[0].text).toContain("https://portal.example.test/portal/items/DSP-1001");
    const notes = await store.listNotifications("cust-d-001");
    expect(notes).toHaveLength(1);
    expect(notes[0]).toMatchObject({ item_ref: "DSP-1001", event: "status_changed", title: "Temporary credit issued", email_status: "sent" });
  });

  it("emails never carry case detail: no message text, no staff fields", async () => {
    const now = clock();
    const { portal, provider, mailer } = makePortal({ provider: createClaimsStub({ now }), now });
    await portal.notify(provider.addTeamMessage("CLM-2001", "Your payout of 4200 is pending a fraud review."));
    await portal.notify(provider.requestDocument("CLM-2001", { label: "Police report" }));
    const all = JSON.stringify(mailer.outbox);
    for (const secret of ["4200", "fraud", "Police report", "late_notification"]) expect(all).not.toContain(secret);
    expect(mailer.outbox.map((m) => m.template)).toEqual(["portal_message_received", "portal_document_requested"]);
  });

  it("rate-limits email per customer per item per hour; in-app notifications still arrive", async () => {
    const now = clock();
    const { portal, provider, mailer, store } = makePortal({ now, provider: createDisputesStub({ now }),
      effectiveConfig: { limits: { portal_email_per_item_per_hour: 2 } } });
    const results = [];
    for (const s of ["under_review", "provisional_credit", "with_card_network"]) {
      now.advance(60_000);
      results.push((await portal.notify(provider.setStatus("DSP-1001", s))).email);
    }
    expect(results).toEqual(["sent", "sent", "rate_limited"]);
    expect(mailer.outbox).toHaveLength(2);
    expect(await store.listNotifications("cust-d-001")).toHaveLength(3);
    const audit = await store.listAudit();
    expect(audit.filter((e) => e.event === "portal.notification.rate_limited")).toHaveLength(1);

    // Another item's email is not held back by this one, and the window moves on.
    expect((await portal.notify(provider.setStatus("DSP-1002", "provisional_credit"))).email).toBe("sent");
    now.advance(HOUR);
    expect((await portal.notify(provider.setStatus("DSP-1001", "resolved_in_favour"))).email).toBe("sent");
  });

  it("the same event delivered twice sends one email", async () => {
    const { portal, provider, mailer } = makePortal();
    const event = provider.setStatus("DSP-1001", "under_review");
    expect((await portal.notify(event)).email).toBe("sent");
    expect((await portal.notify(event)).email).toBe("duplicate");
    expect(mailer.outbox).toHaveLength(1);
  });

  it("the overlay can turn email off; in-app stays", async () => {
    const { portal, provider, mailer, store } = makePortal({ effectiveConfig: { rules: { portal_email_notifications: false } } });
    expect((await portal.notify(provider.setStatus("DSP-1001", "under_review"))).email).toBe("disabled");
    expect(mailer.outbox).toHaveLength(0);
    expect(await store.listNotifications("cust-d-001")).toHaveLength(1);
  });

  it("a failing mail server is recorded, never thrown at the pack's workflow", async () => {
    const ctx = makePortal({ mailer: { async send() { throw new Error("535 authentication failed"); } } });
    const out = await ctx.portal.notify(ctx.provider.setStatus("DSP-1001", "under_review"));
    expect(out.email).toBe("failed");
    expect((await ctx.store.listNotifications("cust-d-001"))[0].email_status).toBe("failed");
  });

  it("works with G13's own mailer shape (send(template, {to, vars, dedupeKey}))", async () => {
    const now = clock();
    const provider = createClaimsStub({ now });
    const mailer = g13Mailer(portalTemplates(provider), { primaryColor: "#0b5d3b" });
    const { portal } = makePortal({ provider, now, mailer,
      effectiveConfig: { branding: { portal_org_name: "Example Mutual" } } });
    await portal.notify(provider.setStatus("CLM-2001", "approved"));
    expect(mailer.outbox[0]).toMatchObject({ to: "policyholder.one@example.test", subject: "Your claim CLM-2001: Approved" });
    expect(mailer.outbox[0].html).toContain("Example Mutual");
    expect(mailer.outbox[0].dedupeKey).toMatch(/^portal:CLM-2001:status_changed:approved:/);
  });
});
