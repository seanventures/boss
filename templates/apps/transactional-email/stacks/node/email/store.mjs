// The outbox and the one-use tokens behind reset and invite links.
//
// This reference keeps them in memory so it runs anywhere; ADAPT it to the app's database with
// the tables in schema.sql. What must survive the adaptation:
//   * email_messages.dedupe_key is UNIQUE: a message with a key that was already sent (or caught)
//     is never sent again, so a retried request or a double click sends one email;
//   * a message's status only moves along TRANSITIONS below, and a failure keeps its error code
//     and attempt count where a person can see them (never dropped);
//   * a token is stored ONLY as its SHA-256 hash; the raw token exists in the email alone. A token
//     is used at most once (mark it used in the same statement that checks it is unused).
import { createHash, randomBytes, randomUUID } from "node:crypto";

export const TRANSITIONS = {
  queued: ["sending", "suppressed", "skipped_no_consent"],
  sending: ["sent", "caught", "retrying", "failed"],
  retrying: ["sending"],
  sent: [],
  caught: [],
  suppressed: [],
  skipped_no_consent: [], // marketing mail with no affirmative opt-in (no isMarketingOptedIn hook wired)
  failed: ["sending", "suppressed", "skipped_no_consent"], // a person (or the app) may send a failed message again,
  // or it may turn out the address unsubscribed (or lost consent) since the failure (marketing mail only)
};

export class TransitionError extends Error {}

export function hashToken(token) {
  return createHash("sha256").update(String(token)).digest("hex");
}

export function newToken() {
  return randomBytes(32).toString("base64url");
}

export class MemoryEmailStore {
  constructor({ now = () => Date.now() } = {}) {
    this.now = now;
    this.messages = new Map(); // id -> message
    this.byDedupe = new Map(); // dedupe_key -> id
    this.tokens = new Map(); // token_hash -> token row
    this.suppressions = new Map(); // email -> suppression row
  }

  // ---- marketing suppression --------------------------------------------------------------
  isSuppressed(email) {
    return this.suppressions.has(email);
  }

  suppress(email, { reason = "unsubscribed" } = {}) {
    const row = { email, reason, created_at: new Date(this.now()).toISOString() };
    this.suppressions.set(email, row);
    return row;
  }

  // ---- outbox ---------------------------------------------------------------------------------
  findByDedupe(key) {
    const id = key ? this.byDedupe.get(key) : null;
    return id ? this.messages.get(id) : null;
  }

  createMessage({ dedupeKey, template, to, subject, provider }) {
    if (dedupeKey && this.byDedupe.has(dedupeKey)) return this.messages.get(this.byDedupe.get(dedupeKey));
    const row = {
      id: randomUUID(), dedupe_key: dedupeKey || null, template, to_address: to, subject, provider,
      status: "queued", attempts: 0, last_error: null, provider_message_id: null,
      created_at: new Date(this.now()).toISOString(), sent_at: null,
    };
    this.messages.set(row.id, row);
    if (dedupeKey) this.byDedupe.set(dedupeKey, row.id);
    return row;
  }

  transition(id, to, fields = {}) {
    const row = this.messages.get(id);
    if (!row) throw new TransitionError(`no message ${id}`);
    if (!(TRANSITIONS[row.status] || []).includes(to)) throw new TransitionError(`${row.status} -> ${to} is not allowed`);
    Object.assign(row, fields, { status: to });
    return row;
  }

  counts() {
    const out = { queued: 0, sending: 0, retrying: 0, sent: 0, caught: 0, suppressed: 0, skipped_no_consent: 0, failed: 0 };
    for (const m of this.messages.values()) out[m.status] += 1;
    return out;
  }

  failed() {
    return [...this.messages.values()].filter((m) => m.status === "failed");
  }

  // ---- one-use tokens -------------------------------------------------------------------------
  // kind: "password_reset" | "invite". Returns the RAW token once; only its hash is kept.
  issueToken({ kind, email, userId = null, role = null, invitedBy = null, ttlMs }) {
    if (kind === "password_reset" && userId) {
      // A new reset link replaces every earlier unused one for that person.
      for (const t of this.tokens.values()) {
        if (t.kind === kind && t.user_id === userId && !t.used_at) t.used_at = new Date(this.now()).toISOString();
      }
    }
    const token = newToken();
    const row = {
      id: randomUUID(), kind, token_hash: hashToken(token), email, user_id: userId, role, invited_by: invitedBy,
      expires_at: this.now() + ttlMs, used_at: null, created_at: new Date(this.now()).toISOString(),
    };
    this.tokens.set(row.token_hash, row);
    return { token, row };
  }

  // Check and use in one step: the row when the token is of this kind, unexpired and unused.
  useToken(kind, token) {
    if (typeof token !== "string" || token.length < 20 || token.length > 200) return null;
    const row = this.tokens.get(hashToken(token));
    if (!row || row.kind !== kind || row.used_at || row.expires_at <= this.now()) return null;
    row.used_at = new Date(this.now()).toISOString();
    return row;
  }

  recentTokenCount(kind, email, windowMs) {
    const since = this.now() - windowMs;
    let n = 0;
    for (const t of this.tokens.values()) {
      if (t.kind === kind && t.email === email && Date.parse(t.created_at) > since) n += 1;
    }
    return n;
  }

  // ---- PII retention ----------------------------------------------------------------------
  // A rendered message's recipient address and subject are PII; keep them only for
  // `maxAgeMs` after the message was created, then null them and keep the rest (status,
  // template, timestamps, attempts) as metadata. The host app's operator schedules this
  // (EMAIL_PII_RETENTION_DAYS); the connector itself never schedules a timer.
  purgeExpiredPii(maxAgeMs) {
    const cutoff = this.now() - maxAgeMs;
    let purged = 0;
    for (const row of this.messages.values()) {
      if (row.pii_purged_at || Date.parse(row.created_at) > cutoff) continue;
      row.to_address = null;
      row.subject = null;
      row.pii_purged_at = new Date(this.now()).toISOString();
      purged += 1;
    }
    return purged;
  }

  // ---- a general per-bucket request counter, the same in-memory, per-process shape as the
  // token rate limit above (recentTokenCount): used where there is no token to count, such as
  // the unsubscribe routes. `hit` records one request now and returns the count still inside
  // the window (including this one); the caller compares it to its own limit.
  hit(bucket, key, windowMs) {
    if (!this.hits) this.hits = new Map();
    const mapKey = `${bucket}:${key}`;
    const since = this.now() - windowMs;
    let times = this.hits.get(mapKey);
    if (!times) { times = []; this.hits.set(mapKey, times); }
    while (times.length && times[0] <= since) times.shift();
    times.push(this.now());
    const count = times.length;
    if (times.length === 0) this.hits.delete(mapKey);
    // An unauthenticated caller can mint unbounded distinct keys (ip:token); without a ceiling on
    // the number of tracked buckets that is itself a memory-exhaustion path, so once the map gets
    // large, sweep every bucket that has gone idle past its own window.
    if (this.hits.size > 10_000) {
      for (const [k, v] of this.hits) {
        while (v.length && v[0] <= since) v.shift();
        if (v.length === 0) this.hits.delete(k);
      }
    }
    return count;
  }
}
