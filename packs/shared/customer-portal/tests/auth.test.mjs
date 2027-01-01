// @vitest-environment node
// Sign-in: a magic link and a one-time code, each single use and short-lived; sessions that
// expire; no account enumeration; nothing secret stored or audited.
import { describe, expect, it } from "vitest";

import { PortalError } from "../server/portal.mjs";
import { lastSignIn, makePortal } from "./support.mjs";

const ONE = "customer.one@example.test";
const MIN = 60_000;

async function rejects(promise, code) {
  const err = await promise.then(() => null, (e) => e);
  expect(err, `expected ${code}`).toBeInstanceOf(PortalError);
  expect(err.code).toBe(code);
  return err;
}

describe("magic link", () => {
  it("signs the customer in once, then never again", async () => {
    const { portal, mailer } = makePortal();
    await portal.requestSignIn({ contact: ONE });
    const { token } = lastSignIn(mailer);
    const s = await portal.signInWithLink({ token });
    expect(s.customer_id).toBe("cust-d-001");
    expect(await portal.session(s.sessionId)).toEqual({ customer_id: "cust-d-001" });
    await rejects(portal.signInWithLink({ token }), "link_invalid");
  });

  it("expires after the configured minutes", async () => {
    const { portal, mailer, now } = makePortal({ effectiveConfig: { limits: { portal_link_ttl_minutes: 10 } } });
    await portal.requestSignIn({ contact: ONE });
    const { token } = lastSignIn(mailer);
    now.advance(10 * MIN + 1);
    await rejects(portal.signInWithLink({ token }), "link_invalid");
  });

  it("still works just before expiry", async () => {
    const { portal, mailer, now } = makePortal();
    await portal.requestSignIn({ contact: ONE });
    const { token } = lastSignIn(mailer);
    now.advance(15 * MIN - 1000);
    expect((await portal.signInWithLink({ token })).customer_id).toBe("cust-d-001");
  });

  it("a forged or empty token is refused", async () => {
    const { portal } = makePortal();
    await rejects(portal.signInWithLink({ token: "x".repeat(43) }), "link_invalid");
    await rejects(portal.signInWithLink({ token: "" }), "link_invalid");
  });

  it("using the link also spends the code from the same email", async () => {
    const { portal, mailer } = makePortal();
    await portal.requestSignIn({ contact: ONE });
    const { token, code } = lastSignIn(mailer);
    await portal.signInWithLink({ token });
    await rejects(portal.signInWithCode({ contact: ONE, code }), "code_invalid");
  });
});

describe("one-time code", () => {
  it("signs in once with the right code", async () => {
    const { portal, mailer } = makePortal();
    await portal.requestSignIn({ contact: ONE });
    const { code, token } = lastSignIn(mailer);
    const s = await portal.signInWithCode({ contact: "Customer.One@Example.test", code });
    expect(s.customer_id).toBe("cust-d-001");
    await rejects(portal.signInWithCode({ contact: ONE, code }), "code_invalid");
    await rejects(portal.signInWithLink({ token }), "link_invalid");
  });

  it("expires with the link", async () => {
    const { portal, mailer, now } = makePortal();
    await portal.requestSignIn({ contact: ONE });
    const { code } = lastSignIn(mailer);
    now.advance(15 * MIN + 1);
    await rejects(portal.signInWithCode({ contact: ONE, code }), "code_invalid");
  });

  it("burns the challenge after the allowed wrong guesses, even for the right code after", async () => {
    const { portal, mailer } = makePortal({ effectiveConfig: { limits: { portal_code_max_attempts: 3 } } });
    await portal.requestSignIn({ contact: ONE });
    const { code, token } = lastSignIn(mailer);
    const wrong = code === "000000" ? "111111" : "000000";
    for (let i = 0; i < 3; i += 1) await rejects(portal.signInWithCode({ contact: ONE, code: wrong }), "code_invalid");
    await rejects(portal.signInWithCode({ contact: ONE, code }), "code_invalid");
    await rejects(portal.signInWithLink({ token }), "link_invalid");
  });

  it("a code for one address does not open another's account", async () => {
    const { portal, mailer } = makePortal();
    await portal.requestSignIn({ contact: ONE });
    const { code } = lastSignIn(mailer);
    await rejects(portal.signInWithCode({ contact: "customer.two@example.test", code }), "code_invalid");
  });
});

describe("requesting a sign-in", () => {
  it("answers an unknown address exactly like a known one, and emails nobody", async () => {
    const { portal, mailer } = makePortal();
    const known = await portal.requestSignIn({ contact: ONE });
    const unknown = await portal.requestSignIn({ contact: "nobody@example.test" });
    expect(unknown).toEqual(known);
    expect(mailer.outbox.map((m) => m.to)).toEqual([ONE]);
  });

  it("refuses something that is not an email address", async () => {
    const { portal } = makePortal();
    await rejects(portal.requestSignIn({ contact: "not-an-address" }), "invalid_contact");
  });

  it("rate-limits sign-in emails per address, with a retry-after", async () => {
    const { portal, mailer, now } = makePortal({ effectiveConfig: { limits: { portal_sign_in_per_contact_per_15min: 2 } } });
    await portal.requestSignIn({ contact: ONE, ip: "192.0.2.1" });
    await portal.requestSignIn({ contact: ONE, ip: "192.0.2.2" });
    const err = await rejects(portal.requestSignIn({ contact: ONE, ip: "192.0.2.3" }), "rate_limited");
    expect(err.status).toBe(429);
    expect(err.retryAfter).toBeGreaterThan(0);
    expect(mailer.outbox).toHaveLength(2);
    now.advance(15 * MIN);
    await portal.requestSignIn({ contact: ONE, ip: "192.0.2.3" });
    expect(mailer.outbox).toHaveLength(3);
  });

  it("rate-limits per network address across many contacts (the same limit for unknown ones)", async () => {
    const { portal } = makePortal({ effectiveConfig: { limits: { portal_sign_in_per_ip_per_15min: 5 } } });
    for (let i = 0; i < 5; i += 1) await portal.requestSignIn({ contact: `probe${i}@example.test`, ip: "192.0.2.9" });
    await rejects(portal.requestSignIn({ contact: "probe9@example.test", ip: "192.0.2.9" }), "rate_limited");
  });
});

describe("sessions", () => {
  async function signedIn(effectiveConfig) {
    const ctx = makePortal({ effectiveConfig });
    await ctx.portal.requestSignIn({ contact: ONE });
    const s = await ctx.portal.signInWithLink({ token: lastSignIn(ctx.mailer).token });
    return { ...ctx, sid: s.sessionId };
  }

  it("end after the idle time, and slide while used", async () => {
    const { portal, now, sid } = await signedIn({ limits: { portal_session_idle_minutes: 30 } });
    now.advance(20 * MIN);
    expect(await portal.session(sid)).not.toBeNull();
    now.advance(20 * MIN);
    expect(await portal.session(sid)).not.toBeNull();
    now.advance(30 * MIN + 1);
    expect(await portal.session(sid)).toBeNull();
  });

  it("end at the absolute limit however busy", async () => {
    const { portal, now, sid } = await signedIn({ limits: { portal_session_max_hours: 1 } });
    for (let i = 0; i < 3; i += 1) { now.advance(19 * MIN); expect(await portal.session(sid)).not.toBeNull(); }
    now.advance(3 * MIN);
    expect(await portal.session(sid)).toBeNull();
  });

  it("end at sign-out", async () => {
    const { portal, sid } = await signedIn();
    await portal.signOut(sid);
    expect(await portal.session(sid)).toBeNull();
  });

  it("an overlay cannot switch a protection off: limits are clamped", async () => {
    const { portal } = makePortal({ effectiveConfig: { limits: {
      portal_link_ttl_minutes: 100000, portal_code_max_attempts: 0, portal_session_max_hours: 9999 } } });
    expect(portal.config.linkTtlMs).toBe(60 * MIN);
    expect(portal.config.codeMaxAttempts).toBe(1);
    expect(portal.config.sessionMaxMs).toBe(72 * 60 * MIN);
  });
});

describe("secrets", () => {
  it("stores only hashes of the link, the code and the session, and never audits them", async () => {
    const { portal, mailer, store } = makePortal();
    await portal.requestSignIn({ contact: ONE });
    const { token, code } = lastSignIn(mailer);
    const s = await portal.signInWithLink({ token });
    const stored = JSON.stringify([await store.peekChallenges(), await store.peekSessions(), await store.listAudit()]);
    expect(stored).not.toContain(token);
    expect(stored).not.toContain(s.sessionId);
    expect(stored).not.toMatch(new RegExp(`"${code}"`));
    expect(stored).not.toContain(ONE);
  });

  it("refuses to start without a real secret", async () => {
    const { createPortal } = await import("../server/portal.mjs");
    const { createMemoryStore } = await import("../server/store.mjs");
    const { createDisputesStub } = await import("../server/providers/disputes-stub.mjs");
    expect(() => createPortal({ provider: createDisputesStub(), store: createMemoryStore(), secret: "short",
      baseUrl: "https://portal.example.test" })).toThrow(/secret/);
  });
});
