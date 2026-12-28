// New test (G13 PR #635 fix-up, RFC 8058): a real one-click mail client POSTs
// application/x-www-form-urlencoded `List-Unsubscribe=One-Click` to the exact URL copied from
// the List-Unsubscribe header (token in the query string, not the body). POST must read the
// token from req.query in that case. Proved against both the SMTP and the Resend path: a
// marketing send is suppressed after it, a transactional send is not. No test reaches the
// network or uses a real credential.
import { test } from "node:test";
import assert from "node:assert/strict";

import { createApp } from "../../server.mjs";
import { loadEmailConfig } from "../../email/config.mjs";
import { startFakeResend, fakeResendKey } from "./fake-resend.mjs";
import { startFakeSmtp } from "./fake-smtp.mjs";

const BASE_URL = "https://shop.example.test";
const quiet = { error() {}, log() {} };

async function boot({ env = {}, options = {} } = {}) {
  const config = loadEmailConfig({ APP_BASE_URL: BASE_URL, APP_NAME: "Shop", ...env });
  const app = createApp(config, { logger: quiet, markUserVerified: async () => {}, isMarketingOptedIn: async () => true, ...options });
  const server = await new Promise((resolve) => {
    const s = app.listen(0, "127.0.0.1", () => resolve(s));
  });
  const base = `http://127.0.0.1:${server.address().port}`;
  const email = app.locals.email;
  return {
    email, base,
    close: () => new Promise((r) => server.close(r)),
  };
}

// Extract the exact unsubscribe URL (with its query-string token) from a List-Unsubscribe
// header, the way a one-click mail client would: `<mailto:...>, <https://.../unsubscribe?token=...>`.
// The header is built from APP_BASE_URL (a configured production host, per the acceptance
// criteria) — the criteria don't require that host to resolve to the test server, so the
// path+query are reissued against the local server the test actually booted.
function oneClickUrlFrom(listUnsubscribeHeader, localBase) {
  const m = listUnsubscribeHeader.match(/<(https?:\/\/[^>]+)>/);
  assert.ok(m, "a List-Unsubscribe header carries an http(s) one-click URL");
  const url = new URL(m[1]);
  assert.equal(url.origin, BASE_URL, "the one-click URL is built from the configured APP_BASE_URL");
  return `${localBase}${url.pathname}${url.search}`;
}

// New test: GET must never unsubscribe (mail-link scanners and preview fetchers prefetch GET
// links). Only POST, including RFC 8058's one-click resubmission, performs the suppression.
test("GET /api/email/unsubscribe never unsubscribes; only POST does", async () => {
  const smtp = await startFakeSmtp();
  const t = await boot({ env: { SMTP_HOST: smtp.host, SMTP_PORT: String(smtp.port), SMTP_TLS: "none" } });
  try {
    const sent = await t.email.send("abandoned_cart", { to: "ada@example.com", vars: { url: "/cart" } });
    const token = sent.unsubscribe_token;
    const url = `${t.base}/api/email/unsubscribe?token=${encodeURIComponent(token)}`;

    const get1 = await fetch(url);
    assert.equal(get1.status, 200);
    const getBody = await get1.json();
    assert.equal(getBody.unsubscribed, false, "GET confirms but does not unsubscribe");

    await t.email.send("abandoned_cart", { to: "ada@example.com", vars: { url: "/cart" } });
    assert.equal(smtp.state.messages.length, 2, "the address is still subscribed after a GET");

    const post = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/x-www-form-urlencoded" },
      body: "List-Unsubscribe=One-Click",
    });
    assert.equal(post.status, 200);
    const postBody = await post.json();
    assert.equal(postBody.unsubscribed, true, "POST performs the suppression");

    await t.email.send("abandoned_cart", { to: "ada@example.com", vars: { url: "/cart" } });
    assert.equal(smtp.state.messages.length, 2, "marketing mail is suppressed only after the POST");
  } finally { await t.close(); await smtp.close(); }
});

test("RFC 8058 one-click POST (SMTP path): suppresses marketing, never suppresses transactional", async () => {
  const smtp = await startFakeSmtp();
  const t = await boot({ env: { SMTP_HOST: smtp.host, SMTP_PORT: String(smtp.port), SMTP_TLS: "none" } });
  try {
    await t.email.send("abandoned_cart", { to: "ada@example.com", vars: { url: "/cart" } });
    const [cartMsg] = smtp.state.messages;
    // SMTP headers can fold across lines (RFC 5322): the continuation starts with whitespace.
    const headerMatch = cartMsg.raw.match(/List-Unsubscribe:((?:.|\r?\n[ \t])+)/i);
    assert.ok(headerMatch, "the marketing message carries List-Unsubscribe");
    const oneClickUrl = oneClickUrlFrom(headerMatch[1], t.base);

    const r = await fetch(oneClickUrl, {
      method: "POST",
      headers: { "Content-Type": "application/x-www-form-urlencoded" },
      body: "List-Unsubscribe=One-Click",
    });
    assert.equal(r.status, 200);

    await t.email.send("abandoned_cart", { to: "ada@example.com", vars: { url: "/cart" } });
    assert.equal(smtp.state.messages.length, 1, "marketing mail to the unsubscribed address is suppressed");

    await t.email.send("welcome", { to: "ada@example.com", vars: { url: "/start" } });
    assert.equal(smtp.state.messages.length, 2, "transactional mail still sends after one-click unsubscribe");
  } finally { await t.close(); await smtp.close(); }
});

test("RFC 8058 one-click POST (Resend path): suppresses marketing, never suppresses transactional", async () => {
  const apiKey = fakeResendKey();
  const resend = await startFakeResend({ apiKey });
  const t = await boot({ env: { RESEND_API_KEY: apiKey }, options: { resendApiBase: resend.url } });
  try {
    await t.email.send("abandoned_cart", { to: "ada@example.com", vars: { url: "/cart" } });
    const [cartMsg] = resend.state.emails;
    const header = cartMsg.body.headers && cartMsg.body.headers["List-Unsubscribe"];
    assert.ok(header, "the marketing message carries List-Unsubscribe over Resend too");
    const oneClickUrl = oneClickUrlFrom(header, t.base);

    const r = await fetch(oneClickUrl, {
      method: "POST",
      headers: { "Content-Type": "application/x-www-form-urlencoded" },
      body: "List-Unsubscribe=One-Click",
    });
    assert.equal(r.status, 200);

    await t.email.send("abandoned_cart", { to: "ada@example.com", vars: { url: "/cart" } });
    assert.equal(resend.state.emails.length, 1, "marketing mail to the unsubscribed address is suppressed");

    await t.email.send("welcome", { to: "ada@example.com", vars: { url: "/start" } });
    assert.equal(resend.state.emails.length, 2, "transactional mail still sends after one-click unsubscribe");
  } finally { await t.close(); await resend.close(); }
});
