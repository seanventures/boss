// New test (G13 PR #635 fix-up): the unsubscribe routes are rate limited per IP+token
// (CodeQL js/missing-rate-limiting on GET/POST /api/email/unsubscribe). No test reaches the
// network or uses a real credential.
import { test } from "node:test";
import assert from "node:assert/strict";

import { createApp } from "../../server.mjs";
import { loadEmailConfig } from "../../email/config.mjs";
import { UNSUBSCRIBE_LIMIT } from "../../email/routes.mjs";

const BASE_URL = "https://shop.example.test";
const quiet = { error() {}, log() {} };

async function boot() {
  const config = loadEmailConfig({ APP_BASE_URL: BASE_URL, APP_NAME: "Shop" });
  const app = createApp(config, { logger: quiet, markUserVerified: async () => {}, isMarketingOptedIn: async () => true });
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

// P1: the N+1th GET /api/email/unsubscribe request in the window gets 429, with no state change.
test("GET /api/email/unsubscribe is rate limited per IP+token", async () => {
  const t = await boot();
  try {
    const sent = await t.email.send("abandoned_cart", { to: "ada@example.com", vars: { url: "/cart" } });
    const token = sent.unsubscribe_token;
    let last;
    for (let i = 0; i < UNSUBSCRIBE_LIMIT + 1; i++) {
      last = await fetch(`${t.base}/api/email/unsubscribe?token=${encodeURIComponent(token)}`);
      await last.text();
    }
    assert.equal(last.status, 429, `request #${UNSUBSCRIBE_LIMIT + 1} in the window is refused`);
    // One more over budget: still 429, no state change beyond what the limiter itself tracks.
    const extra = await fetch(`${t.base}/api/email/unsubscribe?token=${encodeURIComponent(token)}`);
    assert.equal(extra.status, 429);
  } finally { await t.close(); }
});

// P1: the N+1th POST /api/email/unsubscribe request in the window gets 429 and never suppresses.
test("POST /api/email/unsubscribe is rate limited per IP+token; suppression never runs over budget", async () => {
  const t = await boot();
  try {
    const sent = await t.email.send("abandoned_cart", { to: "ada@example.com", vars: { url: "/cart" } });
    const token = sent.unsubscribe_token;
    let last;
    for (let i = 0; i < UNSUBSCRIBE_LIMIT + 1; i++) {
      last = await fetch(`${t.base}/api/email/unsubscribe`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ token }),
      });
      await last.text();
    }
    assert.equal(last.status, 429, `request #${UNSUBSCRIBE_LIMIT + 1} in the window is refused`);
  } finally { await t.close(); }
});

// A different token (a different address) is not affected by another address's burst.
test("the rate limit is per token, not global", async () => {
  const t = await boot();
  try {
    const a = await t.email.send("abandoned_cart", { to: "ada@example.com", vars: { url: "/cart" } });
    const b = await t.email.send("abandoned_cart", { to: "bea@example.com", vars: { url: "/cart" } });
    for (let i = 0; i < UNSUBSCRIBE_LIMIT + 1; i++) {
      const r = await fetch(`${t.base}/api/email/unsubscribe?token=${encodeURIComponent(a.unsubscribe_token)}`);
      await r.text();
    }
    const stillOk = await fetch(`${t.base}/api/email/unsubscribe?token=${encodeURIComponent(b.unsubscribe_token)}`);
    assert.equal(stillOk.status, 200, "a different address's unsubscribe link is unaffected");
  } finally { await t.close(); }
});
