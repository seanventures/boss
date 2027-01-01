// The store contract: what both stores must do, as plain cases over node:assert, so the same
// cases run under vitest (store.test.mjs, the memory store) and over a real Postgres through
// the bridge (pg-bridge.mjs, driven by engine/tests/packs/test_customer_portal_pg_store.py).
import assert from "node:assert/strict";

const T0 = new Date("2026-12-10T10:00:00Z");
const at = (ms) => new Date(T0.getTime() + ms);
const iso = (ms) => at(ms).toISOString();
const expect = (actual) => ({
  toBe: (v) => assert.equal(actual, v),
  toEqual: (v) => assert.deepEqual(actual, v),
  toBeNull: () => assert.equal(actual, null),
  toBeTruthy: () => assert.ok(actual),
  not: { toBeNull: () => assert.notEqual(actual, null) },
});

export const STORE_CASES = [
  ["counts hits per bucket per fixed window", async (s) => {
    expect(await s.hit("b", 60_000, at(0))).toBe(1);
    expect(await s.hit("b", 60_000, at(1000))).toBe(2);
    expect(await s.hit("other", 60_000, at(1000))).toBe(1);
    expect(await s.hit("b", 60_000, at(60_000))).toBe(1);
  }],
  ["consumes a challenge by link once, and not after expiry", async (s) => {
    await s.createChallenge({ id: "c1", customer_id: "u", contact_hash: "h", link_hash: "L1", code_mac: "aa",
      created_at: iso(0), expires_at: iso(1000) });
    await s.createChallenge({ id: "c2", customer_id: "u", contact_hash: "h", link_hash: "L2", code_mac: "aa",
      created_at: iso(0), expires_at: iso(1000) });
    expect((await s.consumeChallengeByLink("L1", at(10))).id).toBe("c1");
    expect(await s.consumeChallengeByLink("L1", at(20))).toBeNull();
    expect(await s.consumeChallengeByLink("L2", at(1000))).toBeNull();
  }],
  ["finds the newest open challenge for a contact, counts misses and consumes by id once", async (s) => {
    await s.createChallenge({ id: "old", customer_id: "u", contact_hash: "h", link_hash: "La", code_mac: "aa",
      created_at: iso(0), expires_at: iso(60_000) });
    await s.createChallenge({ id: "new", customer_id: "u", contact_hash: "h", link_hash: "Lb", code_mac: "bb",
      created_at: iso(10), expires_at: iso(60_000) });
    expect((await s.openChallengeForContact("h", at(20))).id).toBe("new");
    expect(await s.recordCodeFailure("new")).toBe(1);
    expect(await s.recordCodeFailure("new")).toBe(2);
    expect(await s.consumeChallenge("new", at(30))).toBe(true);
    expect(await s.consumeChallenge("new", at(40))).toBe(false);
    expect((await s.openChallengeForContact("h", at(50))).id).toBe("old");
    expect(await s.openChallengeForContact("h", at(60_000))).toBeNull();
  }],
  ["keeps a session until its idle or absolute expiry, slides idle, deletes on sign-out", async (s) => {
    await s.createSession({ id_hash: "S", customer_id: "u", created_at: iso(0),
      idle_expires_at: iso(100), absolute_expires_at: iso(1000) });
    expect((await s.getSession("S", at(50))).customer_id).toBe("u");
    await s.touchSession("S", iso(2000));
    expect(await s.getSession("S", at(500))).not.toBeNull();
    expect(await s.getSession("S", at(1000))).toBeNull();
    await s.createSession({ id_hash: "T", customer_id: "u", created_at: iso(0),
      idle_expires_at: iso(100), absolute_expires_at: iso(1000) });
    await s.deleteSession("T");
    expect(await s.getSession("T", at(1))).toBeNull();
  }],
  ["keeps notifications per customer and marks only the owner's read", async (s) => {
    await s.addNotification({ id: "n1", customer_id: "a", item_ref: "R", event: "status_changed",
      title: "t", body: "b", created_at: iso(0), email_status: "pending" });
    await s.setNotificationEmailStatus("n1", "sent");
    expect(await s.listNotifications("b")).toEqual([]);
    expect(await s.markNotificationRead("b", "n1", at(1))).toBe(false);
    expect(await s.markNotificationRead("a", "n1", at(1))).toBe(true);
    const [n] = await s.listNotifications("a");
    expect(n.email_status).toBe("sent");
    expect(n.read_at).toBeTruthy();
  }],
  ["claims an email once per dedupe key and counts an item's recent emails", async (s) => {
    const row = { dedupe_key: "k1", customer_id: "a", item_ref: "R", template: "t", sent_at: iso(0) };
    expect(await s.claimEmail(row)).toBe(true);
    expect(await s.claimEmail(row)).toBe(false);
    await s.claimEmail({ ...row, dedupe_key: "k2", sent_at: iso(5000) });
    expect(await s.countEmails("a", "R", at(-1))).toBe(2);
    expect(await s.countEmails("a", "R", at(1))).toBe(1);
    expect(await s.countEmails("a", "OTHER", at(-1))).toBe(0);
  }],
  ["appends audit events in order", async (s) => {
    await s.appendAudit({ at: iso(0), event: "e1", customer_id: "a", item_ref: null, payload: { x: 1 } });
    await s.appendAudit({ at: iso(1), event: "e2", customer_id: null, item_ref: "R", payload: {} });
    expect((await s.listAudit()).map((e) => e.event)).toEqual(["e1", "e2"]);
  }],
];
