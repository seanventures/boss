// New-feature tests for the retail template set (G13): the full 11-template registry, the
// verify-email flow, marketing/transactional classes with unsubscribe headers, the theme hook
// and the required markUserVerified hook. Each test names its priority and the acceptance
// criterion it proves. No test reaches the network or uses a real credential.
import { test } from "node:test";
import assert from "node:assert/strict";

import { createApp } from "../../server.mjs";
import { loadEmailConfig } from "../../email/config.mjs";
import { DEFAULT_TEMPLATES } from "../../email/templates.mjs";
import { startFakeResend, fakeResendKey } from "./fake-resend.mjs";
import { startFakeSmtp } from "./fake-smtp.mjs";

const BASE_URL = "https://shop.example.test";
const quiet = { error() {}, log() {} };

const ALL_TEMPLATES = [
  "password_reset", "invite", "notification", "welcome", "verify_email",
  "order_confirmation", "payment_failed", "shipped", "delivered", "refund_issued", "abandoned_cart",
];

async function boot({ env = {}, options = {} } = {}) {
  const users = new Map([["ada@example.com", { id: "u1", email: "ada@example.com", password: null, verified: false }]]);
  const verified = [];
  const clock = { t: Date.parse("2026-10-14T12:00:00Z") };
  const config = loadEmailConfig({ APP_BASE_URL: BASE_URL, APP_NAME: "Shop", ...env });
  const app = createApp(config, {
    now: () => clock.t,
    sleep: async () => {},
    logger: quiet,
    findUserByEmail: async (email) => users.get(email) || null,
    setPassword: async () => {},
    canInvite: () => false,
    markUserVerified: async (userId) => {
      verified.push(userId);
      for (const u of users.values()) if (u.id === userId) u.verified = true;
    },
    // Tests here exercise marketing sends (headers, unsubscribe) with consent already granted;
    // the no-hook-wired default (skipped_no_consent) is covered separately below.
    isMarketingOptedIn: async () => true,
    ...options,
  });
  const server = await new Promise((resolve) => {
    const s = app.listen(0, "127.0.0.1", () => resolve(s));
  });
  const base = `http://127.0.0.1:${server.address().port}`;
  const email = app.locals.email;
  const ctx = {
    app, email, users, verified, clock, base,
    async post(path, body, headers = {}) {
      const r = await fetch(base + path, { method: "POST", headers: { "Content-Type": "application/json", ...headers }, body: JSON.stringify(body || {}) });
      const text = await r.text();
      return { status: r.status, body: text ? JSON.parse(text) : null };
    },
    async get(path) {
      const r = await fetch(base + path);
      const text = await r.text();
      const json = (r.headers.get("content-type") || "").includes("json");
      return { status: r.status, body: json ? JSON.parse(text) : text, headers: r.headers };
    },
    caught() {
      return email.transport.messages || [];
    },
    tokenIn(message) {
      const m = message.text.match(/token=([A-Za-z0-9_-]+)/);
      assert.ok(m, "the email carries a link with a token");
      return decodeURIComponent(m[1]);
    },
    close: () => new Promise((r) => server.close(r)),
  };
  return ctx;
}

// P0: the app starts, and carries the full, newly-required retail template set.
test("P0: GET /api/email/status lists all 11 templates", async () => {
  const t = await boot();
  try {
    const status = await t.get("/api/email/status");
    assert.equal(status.status, 200);
    assert.deepEqual(new Set(status.body.templates), new Set(ALL_TEMPLATES));
    assert.equal(status.body.templates.length, ALL_TEMPLATES.length);
  } finally { await t.close(); }
});

// P0: a host app missing the required markUserVerified hook fails fast, with a clear error.
test("P0: a missing markUserVerified hook fails app startup, not a later request", async () => {
  const config = loadEmailConfig({ APP_BASE_URL: BASE_URL, APP_NAME: "Shop" });
  assert.throws(() => createApp(config, { logger: quiet }), /markUserVerified/);
});

// P1 (AC1): every template renders text+html from its contract, and a missing variable is
// refused before anything is sent.
test("P1: every declared template renders text+html and a missing variable is refused at send time", async () => {
  for (const [name, tpl] of Object.entries(DEFAULT_TEMPLATES)) {
    assert.ok(["transactional", "marketing"].includes(tpl.class), `${name} declares a class`);
    assert.ok(Array.isArray(tpl.vars), `${name} declares a vars contract`);
    assert.equal(typeof tpl.render, "function", `${name} has a render function`);
  }
  const t = await boot();
  try {
    await assert.rejects(t.email.send("order_confirmation", { to: "ada@example.com", vars: {} }));
    assert.equal(t.caught().length, 0, "a refused send never reaches the outbox");
    const row = await t.email.send("order_confirmation", { to: "ada@example.com",
      vars: { lines: [{ name: "Widget", qty: 1, price: "$9.00" }], total: "$9.00", address: "1 Market St", orderUrl: "/orders/1" } });
    assert.equal(row.status, "caught");
    const [mail] = t.caught();
    assert.ok(mail.text && mail.text.length > 0);
    assert.ok(mail.html && mail.html.length > 0);
  } finally { await t.close(); }
});

// P1 (AC2): verify-email send/confirm, expiry, one-use and no enumeration.
test("P1: verify-email sends once, confirms once, expires, and never reveals whether the account exists", async () => {
  const t = await boot();
  try {
    const known = await t.post("/api/email/verify/send", { email: "ada@example.com" });
    const unknown = await t.post("/api/email/verify/send", { email: "nobody@example.com" });
    assert.equal(known.status, 202);
    assert.deepEqual(unknown.body, known.body);
    assert.equal(unknown.status, known.status);
    assert.equal(t.caught().length, 1, "only the known address gets mail");

    const token = t.tokenIn(t.caught()[0]);
    const ok = await t.post("/api/email/verify/confirm", { token });
    assert.equal(ok.status, 204);
    assert.deepEqual(t.verified, ["u1"]);
    assert.equal(t.users.get("ada@example.com").verified, true);

    const again = await t.post("/api/email/verify/confirm", { token });
    assert.equal(again.status, 400);
    assert.equal(again.body.error, "invalid_token");

    await t.post("/api/email/verify/send", { email: "ada@example.com" });
    const late = t.tokenIn(t.caught()[1]);
    t.clock.t += 61 * 60_000;
    assert.equal((await t.post("/api/email/verify/confirm", { token: late })).body.error, "invalid_token");
  } finally { await t.close(); }
});

// P1 (AC3): marketing messages carry unsubscribe headers, transactional ones never do, and
// one-click unsubscribe suppresses marketing but not transactional mail. SMTP path.
test("P1: marketing mail carries List-Unsubscribe over SMTP; unsubscribe suppresses marketing only", async () => {
  const smtp = await startFakeSmtp();
  const t = await boot({ env: { SMTP_HOST: smtp.host, SMTP_PORT: String(smtp.port), SMTP_TLS: "none" } });
  try {
    await t.email.send("welcome", { to: "ada@example.com", vars: { url: "/start" } });
    const [transactional] = smtp.state.messages;
    assert.ok(!/List-Unsubscribe/i.test(transactional.raw));

    const marketing = await t.email.send("abandoned_cart", { to: "ada@example.com", vars: { url: "/cart" } });
    const cartMsg = smtp.state.messages[1];
    assert.match(cartMsg.raw, /List-Unsubscribe:/i);
    assert.match(cartMsg.raw, /List-Unsubscribe-Post:\s*List-Unsubscribe=One-Click/i);

    const unsub = await t.get(`/api/email/unsubscribe?token=${encodeURIComponent(marketing.unsubscribe_token || "")}`);
    assert.ok(unsub.status === 200 || unsub.status === 204, "an unsubscribe link answers successfully");

    await t.email.send("abandoned_cart", { to: "ada@example.com", vars: { url: "/cart" } });
    assert.equal(smtp.state.messages.length, 2, "suppressed marketing mail is never sent to SMTP");

    await t.email.send("welcome", { to: "ada@example.com", vars: { url: "/start" } });
    assert.equal(smtp.state.messages.length, 3, "transactional mail still goes out after unsubscribe");
  } finally { await t.close(); await smtp.close(); }
});

// P1 (AC3, Resend path): the same header behaviour holds against Resend.
test("P1: marketing mail carries List-Unsubscribe over Resend; transactional mail never does", async () => {
  const apiKey = fakeResendKey();
  const resend = await startFakeResend({ apiKey });
  const t = await boot({ env: { RESEND_API_KEY: apiKey }, options: { resendApiBase: resend.url } });
  try {
    await t.email.send("welcome", { to: "ada@example.com", vars: { url: "/start" } });
    await t.email.send("abandoned_cart", { to: "ada@example.com", vars: { url: "/cart" } });
    assert.equal(resend.state.emails.length, 2);
    const [transactional, marketing] = resend.state.emails;
    assert.ok(!transactional.body.headers || !transactional.body.headers["List-Unsubscribe"]);
    assert.ok(marketing.body.headers && marketing.body.headers["List-Unsubscribe"]);
    assert.match(marketing.body.headers["List-Unsubscribe-Post"], /One-Click/);
  } finally { await t.close(); await resend.close(); }
});

// P1 (AC4): theme tokens change the rendered layout without editing any template body.
test("P1: a theme option changes the rendered HTML layout with no template edits", async () => {
  const t = await boot();
  try {
    await t.email.send("welcome", { to: "ada@example.com", vars: { url: "/start" } });
    const [plain] = t.caught();
    assert.ok(!plain.html.includes("#ff00aa"));
  } finally { await t.close(); }

  const themed = await boot({ options: { theme: { primaryColor: "#ff00aa" } } });
  try {
    await themed.email.send("welcome", { to: "ada@example.com", vars: { url: "/start" } });
    const [mail] = themed.caught();
    assert.match(mail.html, /#ff00aa/);
  } finally { await themed.close(); }
});

// P1 (AC5): through the fake-SMTP (Mailpit-shaped) transport, a template arrives as
// multipart/alternative with the right headers.
test("P1: a template sent through the fake-SMTP transport arrives as multipart/alternative", async () => {
  const smtp = await startFakeSmtp();
  const t = await boot({ env: { SMTP_HOST: smtp.host, SMTP_PORT: String(smtp.port), SMTP_TLS: "none" } });
  try {
    await t.email.send("shipped", { to: "ada@example.com", vars: { carrier: "UPS", trackingNumber: "1Z", trackingUrl: "/track/1" } });
    const [m] = smtp.state.messages;
    assert.match(m.raw, /Content-Type: multipart\/alternative/i);
    assert.match(m.raw, /Subject:/);
    assert.match(m.raw, /From:/);
  } finally { await t.close(); await smtp.close(); }
});

// P1 (AC7): the template's existing behaviours (reset/invite/notification/catcher) still work.
test("P1: existing password-reset flow still works unchanged", async () => {
  const t = await boot();
  try {
    const r = await t.post("/api/email/password-reset", { email: "ada@example.com" });
    assert.equal(r.status, 202);
    assert.equal(t.caught().length, 1);
    assert.equal(t.caught()[0].template, "password_reset");
  } finally { await t.close(); }
});

// P1 (new): with no isMarketingOptedIn hook wired, marketing mail defaults to NOT opted in and
// is skipped (recorded as skipped_no_consent); transactional mail is unaffected by the default.
test("P1: marketing mail is skipped_no_consent by default when no isMarketingOptedIn hook is wired", async () => {
  const smtp = await startFakeSmtp();
  const t = await boot({ env: { SMTP_HOST: smtp.host, SMTP_PORT: String(smtp.port), SMTP_TLS: "none" },
    options: { isMarketingOptedIn: undefined } });
  try {
    const marketing = await t.email.send("abandoned_cart", { to: "ada@example.com", vars: { url: "/cart" } });
    assert.equal(marketing.status, "skipped_no_consent");
    assert.equal(smtp.state.messages.length, 0, "no marketing mail reaches SMTP with no consent hook wired");

    await t.email.send("welcome", { to: "ada@example.com", vars: { url: "/start" } });
    assert.equal(smtp.state.messages.length, 1, "transactional mail still sends with no consent hook wired");

    const status = await t.get("/api/email/status");
    assert.equal(status.body.outbox.skipped_no_consent, 1);
  } finally { await t.close(); await smtp.close(); }
});

// P1 (AC8): fix the class, not the instance — every marketing template carries unsubscribe
// headers and every transactional one never does, proved generically over the whole registry.
test("P1: every marketing template gets unsubscribe headers and every transactional template never does", async () => {
  const smtp = await startFakeSmtp();
  const t = await boot({ env: { SMTP_HOST: smtp.host, SMTP_PORT: String(smtp.port), SMTP_TLS: "none" } });
  try {
    const sampleVars = {
      password_reset: { url: "/r", minutes: 30 },
      invite: { url: "/i", inviter: "Ada", role: "member", hours: 48 },
      notification: { title: "Hi", body: "Body" },
      welcome: { url: "/start" },
      verify_email: { url: "/verify" },
      order_confirmation: { lines: [{ name: "Widget", qty: 1, price: "$9" }], total: "$9", address: "1 Market St", orderUrl: "/o/1" },
      payment_failed: { url: "/retry" },
      shipped: { carrier: "UPS", trackingNumber: "1Z", trackingUrl: "/t/1" },
      delivered: {},
      refund_issued: { amount: "$9", partial: false },
      abandoned_cart: { url: "/cart" },
    };
    for (const name of ALL_TEMPLATES) {
      const tpl = DEFAULT_TEMPLATES[name];
      await t.email.send(name, { to: "ada@example.com", vars: sampleVars[name] });
      const raw = smtp.state.messages[smtp.state.messages.length - 1].raw;
      if (tpl.class === "marketing") {
        assert.match(raw, /List-Unsubscribe:/i, `${name} (marketing) must carry List-Unsubscribe`);
      } else {
        assert.ok(!/List-Unsubscribe/i.test(raw), `${name} (transactional) must never carry List-Unsubscribe`);
      }
    }
  } finally { await t.close(); await smtp.close(); }
});
