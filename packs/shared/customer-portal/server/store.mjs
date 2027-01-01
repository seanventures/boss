// Where the portal keeps its state. The API is stateless (N workers): sign-in challenges,
// sessions, rate-limit counters, notifications, the email log and the audit trail all live in
// the store, never in process memory. `createPgStore` is the production store over the pack
// app's own Postgres (schema.sql); `createMemoryStore` is the same contract for tests and the
// stubs. Both are exercised by one contract suite (tests/store-contract.mjs).
//
// Secrets never reach the store: link tokens and session ids are stored as SHA-256 hashes, codes
// as an HMAC keyed by the portal's secret, and a contact as its hash.

function ms(date) {
  if (date instanceof Date) return date.getTime();
  return typeof date === "string" ? Date.parse(date) : Number(date);
}

export function createMemoryStore() {
  const counters = new Map();
  const challenges = new Map();
  const sessions = new Map();
  const notifications = [];
  const emails = [];
  const audit = [];

  return {
    kind: "memory",

    async hit(bucket, windowMs, now) {
      const window = Math.floor(ms(now) / windowMs);
      const key = `${bucket}|${window}`;
      const count = (counters.get(key) || 0) + 1;
      counters.set(key, count);
      return count;
    },

    async createChallenge(row) {
      challenges.set(row.id, { ...row, attempts: 0, consumed_at: null });
    },
    async consumeChallengeByLink(linkHash, now) {
      for (const c of challenges.values()) {
        if (c.link_hash === linkHash && !c.consumed_at && ms(c.expires_at) > ms(now)) {
          c.consumed_at = new Date(ms(now)).toISOString();
          return { ...c };
        }
      }
      return null;
    },
    async openChallengeForContact(contactHash, now) {
      const open = [...challenges.values()]
        .filter((c) => c.contact_hash === contactHash && !c.consumed_at && ms(c.expires_at) > ms(now))
        .sort((a, b) => ms(b.created_at) - ms(a.created_at));
      return open[0] ? { ...open[0] } : null;
    },
    async recordCodeFailure(id) {
      const c = challenges.get(id);
      if (!c) return 0;
      c.attempts += 1;
      return c.attempts;
    },
    async consumeChallenge(id, now) {
      const c = challenges.get(id);
      if (!c || c.consumed_at || ms(c.expires_at) <= ms(now)) return false;
      c.consumed_at = new Date(ms(now)).toISOString();
      return true;
    },
    async peekChallenges() {
      return [...challenges.values()].map((c) => ({ ...c }));
    },

    async createSession(row) {
      sessions.set(row.id_hash, { ...row });
    },
    async getSession(idHash, now) {
      const s = sessions.get(idHash);
      if (!s) return null;
      if (ms(s.idle_expires_at) <= ms(now) || ms(s.absolute_expires_at) <= ms(now)) {
        sessions.delete(idHash);
        return null;
      }
      return { ...s };
    },
    async touchSession(idHash, idleExpiresAt) {
      const s = sessions.get(idHash);
      if (s) s.idle_expires_at = idleExpiresAt;
    },
    async deleteSession(idHash) {
      sessions.delete(idHash);
    },
    async peekSessions() {
      return [...sessions.values()].map((s) => ({ ...s }));
    },

    async addNotification(row) {
      notifications.push({ ...row, read_at: null });
      return { ...row, read_at: null };
    },
    async listNotifications(customerId, limit = 50) {
      return notifications.filter((n) => n.customer_id === customerId)
        .sort((a, b) => ms(b.created_at) - ms(a.created_at)).slice(0, limit).map((n) => ({ ...n }));
    },
    async markNotificationRead(customerId, id, now) {
      const n = notifications.find((x) => x.id === id && x.customer_id === customerId);
      if (!n) return false;
      n.read_at = n.read_at || new Date(ms(now)).toISOString();
      return true;
    },
    async setNotificationEmailStatus(id, status) {
      const n = notifications.find((x) => x.id === id);
      if (n) n.email_status = status;
    },

    async claimEmail(row) {
      // One row per dedupe key: a second claim of the same key sends nothing.
      if (emails.some((e) => e.dedupe_key === row.dedupe_key)) return false;
      emails.push({ ...row });
      return true;
    },
    async countEmails(customerId, itemRef, since) {
      return emails.filter((e) => e.customer_id === customerId && e.item_ref === itemRef
        && ms(e.sent_at) > ms(since)).length;
    },

    async appendAudit(event) {
      audit.push({ ...event });
    },
    async listAudit() {
      return audit.map((e) => ({ ...e }));
    },
  };
}

/**
 * The Postgres store. `query(sql, params)` is the pack app's own pool (node-postgres's
 * `pool.query` fits as is) and resolves to `{ rows }`. Apply schema.sql first.
 */
export function createPgStore({ query }) {
  if (typeof query !== "function") throw new Error("createPgStore needs query(sql, params)");
  const one = async (sql, params) => (await query(sql, params)).rows[0] || null;
  const iso = (v) => (v instanceof Date ? v.toISOString() : v);
  const row = (r) => (r ? Object.fromEntries(Object.entries(r).map(([k, v]) => [k, iso(v)])) : null);

  return {
    kind: "postgres",

    async hit(bucket, windowMs, now) {
      const window = Math.floor(ms(now) / windowMs);
      const r = await one(
        `INSERT INTO portal_rate_counters (bucket, window_start, count, expires_at)
         VALUES ($1, $2, 1, to_timestamp($3 / 1000.0))
         ON CONFLICT (bucket, window_start) DO UPDATE SET count = portal_rate_counters.count + 1
         RETURNING count`,
        [bucket, window, (window + 2) * windowMs]);
      return Number(r.count);
    },

    async createChallenge(c) {
      await query(
        `INSERT INTO portal_sign_in_challenges
           (id, customer_id, contact_hash, link_hash, code_mac, created_at, expires_at)
         VALUES ($1, $2, $3, $4, $5, $6, $7)`,
        [c.id, c.customer_id, c.contact_hash, c.link_hash, c.code_mac, c.created_at, c.expires_at]);
    },
    async consumeChallengeByLink(linkHash, now) {
      return row(await one(
        `UPDATE portal_sign_in_challenges SET consumed_at = $2
          WHERE link_hash = $1 AND consumed_at IS NULL AND expires_at > $2
         RETURNING *`, [linkHash, new Date(ms(now)).toISOString()]));
    },
    async openChallengeForContact(contactHash, now) {
      return row(await one(
        `SELECT * FROM portal_sign_in_challenges
          WHERE contact_hash = $1 AND consumed_at IS NULL AND expires_at > $2
          ORDER BY created_at DESC LIMIT 1`, [contactHash, new Date(ms(now)).toISOString()]));
    },
    async recordCodeFailure(id) {
      const r = await one(
        `UPDATE portal_sign_in_challenges SET attempts = attempts + 1 WHERE id = $1 RETURNING attempts`, [id]);
      return r ? Number(r.attempts) : 0;
    },
    async consumeChallenge(id, now) {
      const r = await one(
        `UPDATE portal_sign_in_challenges SET consumed_at = $2
          WHERE id = $1 AND consumed_at IS NULL AND expires_at > $2 RETURNING id`,
        [id, new Date(ms(now)).toISOString()]);
      return Boolean(r);
    },

    async createSession(s) {
      await query(
        `INSERT INTO portal_sessions (id_hash, customer_id, created_at, idle_expires_at, absolute_expires_at)
         VALUES ($1, $2, $3, $4, $5)`,
        [s.id_hash, s.customer_id, s.created_at, s.idle_expires_at, s.absolute_expires_at]);
    },
    async getSession(idHash, now) {
      return row(await one(
        `SELECT * FROM portal_sessions
          WHERE id_hash = $1 AND idle_expires_at > $2 AND absolute_expires_at > $2`,
        [idHash, new Date(ms(now)).toISOString()]));
    },
    async touchSession(idHash, idleExpiresAt) {
      await query(`UPDATE portal_sessions SET idle_expires_at = $2 WHERE id_hash = $1`, [idHash, idleExpiresAt]);
    },
    async deleteSession(idHash) {
      await query(`DELETE FROM portal_sessions WHERE id_hash = $1`, [idHash]);
    },

    async addNotification(n) {
      return row(await one(
        `INSERT INTO portal_notifications (id, customer_id, item_ref, event, title, body, created_at, email_status)
         VALUES ($1, $2, $3, $4, $5, $6, $7, $8) RETURNING *`,
        [n.id, n.customer_id, n.item_ref, n.event, n.title, n.body, n.created_at, n.email_status || null]));
    },
    async listNotifications(customerId, limit = 50) {
      return (await query(
        `SELECT * FROM portal_notifications WHERE customer_id = $1 ORDER BY created_at DESC LIMIT $2`,
        [customerId, limit])).rows.map(row);
    },
    async markNotificationRead(customerId, id, now) {
      const r = await one(
        `UPDATE portal_notifications SET read_at = COALESCE(read_at, $3)
          WHERE id = $1 AND customer_id = $2 RETURNING id`,
        [id, customerId, new Date(ms(now)).toISOString()]);
      return Boolean(r);
    },
    async setNotificationEmailStatus(id, status) {
      await query(`UPDATE portal_notifications SET email_status = $2 WHERE id = $1`, [id, status]);
    },

    async claimEmail(e) {
      const r = await one(
        `INSERT INTO portal_email_log (dedupe_key, customer_id, item_ref, template, sent_at)
         VALUES ($1, $2, $3, $4, $5) ON CONFLICT (dedupe_key) DO NOTHING RETURNING dedupe_key`,
        [e.dedupe_key, e.customer_id, e.item_ref, e.template, e.sent_at]);
      return Boolean(r);
    },
    async countEmails(customerId, itemRef, since) {
      const r = await one(
        `SELECT count(*)::int AS n FROM portal_email_log
          WHERE customer_id = $1 AND item_ref = $2 AND sent_at > $3`,
        [customerId, itemRef, new Date(ms(since)).toISOString()]);
      return Number(r.n);
    },

    async appendAudit(e) {
      await query(
        `INSERT INTO portal_audit_events (at, event, customer_id, item_ref, payload)
         VALUES ($1, $2, $3, $4, $5)`,
        [e.at, e.event, e.customer_id || null, e.item_ref || null, JSON.stringify(e.payload || {})]);
    },
    async listAudit() {
      return (await query(`SELECT * FROM portal_audit_events ORDER BY id`, [])).rows.map(row);
    },
  };
}
