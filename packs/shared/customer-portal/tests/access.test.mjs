// @vitest-environment node
// Access control over HTTP: a customer sees, uploads to and writes on only their own items;
// another customer's item answers exactly like a missing one; staff-only fields never leave.
import http from "node:http";

import { afterEach, describe, expect, it } from "vitest";

import { createPortalHandler } from "../server/http.mjs";
import { createClaimsStub } from "../server/providers/claims-stub.mjs";
import { lastSignIn, makePortal } from "./support.mjs";

const servers = [];
afterEach(async () => {
  await Promise.all(servers.splice(0).map((s) => new Promise((r) => s.close(r))));
});

async function serve(ctx) {
  const handler = createPortalHandler(ctx.portal, { secureCookies: false });
  const server = http.createServer((req, res) => handler(req, res));
  servers.push(server);
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  const base = `http://127.0.0.1:${server.address().port}/portal/api`;
  return async function call(method, path, { body, cookie, type = "application/json" } = {}) {
    const res = await fetch(base + path, {
      method,
      headers: { ...(body !== undefined ? { "content-type": type } : {}), ...(cookie ? { cookie } : {}) },
      body: body === undefined ? undefined : (typeof body === "string" ? body : JSON.stringify(body)),
    });
    const text = await res.text();
    return { status: res.status, body: text ? JSON.parse(text) : null, headers: res.headers };
  };
}

async function signIn(ctx, call, contact) {
  await call("POST", "/sign-in", { body: { contact } });
  const { token } = lastSignIn(ctx.mailer);
  const res = await call("POST", "/sign-in/link", { body: { token } });
  expect(res.status).toBe(200);
  const setCookie = res.headers.get("set-cookie");
  expect(setCookie).toMatch(/HttpOnly/);
  expect(setCookie).toMatch(/SameSite=Strict/);
  return setCookie.split(";")[0];
}

const PDF = Buffer.from("%PDF-1.4\n% synthetic test document\n").toString("base64");

describe("disputes: one customer, another's item", () => {
  it("lists only the customer's own items", async () => {
    const ctx = makePortal();
    const call = await serve(ctx);
    const cookie = await signIn(ctx, call, "customer.one@example.test");
    const res = await call("GET", "/items", { cookie });
    expect(res.status).toBe(200);
    expect(res.body.items.map((i) => i.ref)).toEqual(["DSP-1001"]);
  });

  it("answers another customer's item exactly like a missing one (404, same body)", async () => {
    const ctx = makePortal();
    const call = await serve(ctx);
    const cookie = await signIn(ctx, call, "customer.one@example.test");
    const theirs = await call("GET", "/items/DSP-1002", { cookie });
    const missing = await call("GET", "/items/DSP-9999", { cookie });
    expect(theirs.status).toBe(404);
    expect(theirs.body).toEqual(missing.body);
    const audit = await ctx.store.listAudit();
    expect(audit.some((e) => e.event === "portal.access.denied" && e.item_ref === "DSP-1002")).toBe(true);
  });

  it("cannot upload to, or message on, another customer's item", async () => {
    const ctx = makePortal();
    const call = await serve(ctx);
    const cookie = await signIn(ctx, call, "customer.two@example.test");
    const up = await call("POST", "/items/DSP-1001/documents/doc-d-1",
      { cookie, body: { filename: "a.pdf", content_type: "application/pdf", data_base64: PDF } });
    expect(up.status).toBe(404);
    const msg = await call("POST", "/items/DSP-1001/messages", { cookie, body: { body: "hello" } });
    expect(msg.status).toBe(404);
    const item = await ctx.provider.getItem("DSP-1001");
    expect(item.requested_documents[0].status).toBe("requested");
    expect(item.messages).toHaveLength(1);
  });

  it("the owner can upload a requested document and post a message", async () => {
    const ctx = makePortal();
    const call = await serve(ctx);
    const cookie = await signIn(ctx, call, "customer.one@example.test");
    const up = await call("POST", "/items/DSP-1001/documents/doc-d-1",
      { cookie, body: { filename: "../../receipt.pdf", content_type: "application/pdf", data_base64: PDF } });
    expect(up.status).toBe(200);
    expect(up.body).toMatchObject({ id: "doc-d-1", status: "received", filename: "receipt.pdf" });
    const again = await call("POST", "/items/DSP-1001/documents/doc-d-1",
      { cookie, body: { filename: "r.pdf", content_type: "application/pdf", data_base64: PDF } });
    expect(again.status).toBe(409);
    const msg = await call("POST", "/items/DSP-1001/messages", { cookie, body: { body: "Uploaded, thanks." } });
    expect(msg.status).toBe(201);
    expect(msg.body).toMatchObject({ from: "customer", body: "Uploaded, thanks." });
  });

  it("refuses a file whose contents do not match its type, and a too-large one", async () => {
    const ctx = makePortal({ effectiveConfig: { limits: { portal_upload_max_mb: 1 } } });
    const call = await serve(ctx);
    const cookie = await signIn(ctx, call, "customer.one@example.test");
    const fake = await call("POST", "/items/DSP-1001/documents/doc-d-1", { cookie,
      body: { filename: "x.pdf", content_type: "application/pdf", data_base64: Buffer.from("MZ\x90\x00").toString("base64") } });
    expect(fake.status).toBe(415);
    const exe = await call("POST", "/items/DSP-1001/documents/doc-d-1", { cookie,
      body: { filename: "x.exe", content_type: "application/x-msdownload", data_base64: PDF } });
    expect(exe.status).toBe(415);
    const big = Buffer.concat([Buffer.from("%PDF-"), Buffer.alloc(1024 * 1024 + 10)]).toString("base64");
    const large = await call("POST", "/items/DSP-1001/documents/doc-d-1", { cookie,
      body: { filename: "big.pdf", content_type: "application/pdf", data_base64: big } });
    expect(large.status).toBe(413);
  });
});

describe("claims: staff-only fields never reach the customer", () => {
  it("projects the item to the customer shape", async () => {
    const now = (() => new Date("2026-12-10T10:00:00Z"));
    const ctx = makePortal({ provider: createClaimsStub({ now }), now });
    const call = await serve(ctx);
    const cookie = await signIn(ctx, call, "policyholder.one@example.test");
    const res = await call("GET", "/items/CLM-2001", { cookie });
    expect(res.status).toBe(200);
    const text = JSON.stringify(res.body);
    for (const leak of ["fraud_flags", "late_notification", "reserve", "4200", "adjuster_notes", "customer_id"]) {
      expect(text).not.toContain(leak);
    }
    expect(res.body).toMatchObject({ ref: "CLM-2001", kind: "claim", status_label: "We need documents" });
    expect(res.body.requested_documents.map((d) => d.label)).toEqual(["Photos of the damage", "Repair estimate"]);
    expect((await call("GET", "/items/CLM-2002", { cookie })).status).toBe(404);
  });
});

describe("the HTTP surface", () => {
  it("every customer route needs a session", async () => {
    const ctx = makePortal();
    const call = await serve(ctx);
    for (const [m, p, body] of [["GET", "/items"], ["GET", "/items/DSP-1001"], ["GET", "/notifications"],
      ["POST", "/items/DSP-1001/messages", { body: "x" }],
      ["POST", "/items/DSP-1001/documents/doc-d-1", { content_type: "application/pdf", data_base64: PDF }]]) {
      const res = await call(m, p, { body, cookie: "portal_session=forged" });
      expect(res.status, `${m} ${p}`).toBe(401);
    }
  });

  it("a malformed path escape is a 404, not a crash", async () => {
    const ctx = makePortal();
    const call = await serve(ctx);
    const cookie = await signIn(ctx, call, "customer.one@example.test");
    expect((await call("GET", "/items/%E0%A4%A", { cookie })).status).toBe(404);
  });

  it("a POST that is not JSON is refused (a cross-site form cannot send JSON)", async () => {
    const ctx = makePortal();
    const call = await serve(ctx);
    const res = await call("POST", "/sign-in", { body: "contact=customer.one%40example.test",
      type: "application/x-www-form-urlencoded" });
    expect(res.status).toBe(415);
    expect(ctx.mailer.outbox).toHaveLength(0);
  });

  it("the sign-in answer is identical for known and unknown addresses", async () => {
    const ctx = makePortal();
    const call = await serve(ctx);
    const a = await call("POST", "/sign-in", { body: { contact: "customer.one@example.test" } });
    const b = await call("POST", "/sign-in", { body: { contact: "nobody@example.test" } });
    expect([a.status, a.body]).toEqual([b.status, b.body]);
  });

  it("sign-out ends the session", async () => {
    const ctx = makePortal();
    const call = await serve(ctx);
    const cookie = await signIn(ctx, call, "customer.one@example.test");
    expect((await call("POST", "/sign-out", { cookie, body: {} })).status).toBe(200);
    expect((await call("GET", "/items", { cookie })).status).toBe(401);
  });

  it("a rate-limited sign-in says when to retry", async () => {
    const ctx = makePortal({ effectiveConfig: { limits: { portal_sign_in_per_contact_per_15min: 1 } } });
    const call = await serve(ctx);
    await call("POST", "/sign-in", { body: { contact: "customer.one@example.test" } });
    const res = await call("POST", "/sign-in", { body: { contact: "customer.one@example.test" } });
    expect(res.status).toBe(429);
    expect(Number(res.headers.get("retry-after"))).toBeGreaterThan(0);
  });

  it("a customer can read and mark only their own notifications", async () => {
    const ctx = makePortal();
    const call = await serve(ctx);
    await ctx.portal.notify(ctx.provider.setStatus("DSP-1002", "provisional_credit"));
    const one = await signIn(ctx, call, "customer.one@example.test");
    expect((await call("GET", "/notifications", { cookie: one })).body.notifications).toEqual([]);
    const two = await signIn(ctx, call, "customer.two@example.test");
    const list = (await call("GET", "/notifications", { cookie: two })).body.notifications;
    expect(list).toHaveLength(1);
    expect((await call("POST", `/notifications/${list[0].id}/read`, { cookie: one, body: {} })).status).toBe(404);
    expect((await call("POST", `/notifications/${list[0].id}/read`, { cookie: two, body: {} })).status).toBe(200);
  });
});
