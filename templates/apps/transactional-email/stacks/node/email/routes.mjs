// The transactional-email connector for an Express app:
//
//   const email = createEmail(loadEmailConfig(), { findUserByEmail, setPassword, canInvite, onInviteAccepted });
//   app.use(email.router);
//   await email.notify("ada@example.com", { title: "Your report is ready", body: "...", url: "/reports/7" });
//
// Routes (the contract the connector's own tests check over HTTP):
//   GET    /api/email/status                    which way mail goes; never a credential
//   POST   /api/email/password-reset            {email} -> 202, the same answer whether or not the address has an account
//   POST   /api/email/password-reset/confirm    {token, password} -> 204 | 400 invalid_token | 400 weak_password
//   POST   /api/email/invites                   {email, role?} -> 201 | 403 forbidden (canInvite) | 502 email_not_sent
//   POST   /api/email/invites/accept            {token} -> 200 {email, role} | 400 invalid_token
//   GET    /dev/mail                            the mail catcher's inbox (HTML); says it is off when it is
//   GET    /dev/mail/messages                   the caught messages (JSON)
//   GET    /dev/mail/messages/:id               one caught message, with its text and HTML
//   DELETE /dev/mail/messages                   empty the catcher
import express from "express";
import { ipKeyGenerator, rateLimit } from "express-rate-limit";
import crypto from "node:crypto";

import { escapeHtml, oneLine, render, validateTemplates, DEFAULT_TEMPLATES, DEFAULT_THEME, EmailInputError } from "./templates.mjs";
import { MemoryEmailStore, hashToken, newToken } from "./store.mjs";
import { TransportError, transportFor } from "./transports.mjs";

const EMAIL = /^[^\s@<>()",;:\\[\]]{1,64}@[A-Za-z0-9](?:[A-Za-z0-9-]{0,62}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,62}[A-Za-z0-9])?)+$/;
const ROLE = /^[a-z][a-z0-9_-]{0,31}$/;
//: At most this many reset emails per address per window; more requests get the same 202 and no mail.
export const RESET_LIMIT = 3;
export const RESET_WINDOW_MS = 15 * 60_000;
//: Unsubscribe is a public, unauthenticated link (RFC 8058 one-click): this many requests per
//: IP+token per window, then the same no-state-change answer and no further suppress() call
//: (CodeQL js/missing-rate-limiting).
export const UNSUBSCRIBE_LIMIT = 10;
export const UNSUBSCRIBE_WINDOW_MS = 60_000;
const MIN_PASSWORD = 8;
const MAX_PASSWORD = 512;

export { EmailInputError };

export function normalizeEmail(value) {
  const email = String(value ?? "").trim().toLowerCase();
  if (email.length > 254 || !EMAIL.test(email)) return null;
  return email;
}

// An unsubscribe token names an address and proves it was signed by this app: base64url(email) +
// "." + hex(HMAC-SHA256(secret, email)). Verified with a constant-time compare; an invalid token
// never reveals whether the address it names exists.
export function signUnsubscribeToken(secret, email) {
  const payload = Buffer.from(email, "utf8").toString("base64url");
  const mac = crypto.createHmac("sha256", secret).update(email).digest("hex");
  return `${payload}.${mac}`;
}

export function verifyUnsubscribeToken(secret, token) {
  if (typeof token !== "string" || !token.includes(".")) return null;
  const [payload, mac] = token.split(".");
  let email;
  try { email = Buffer.from(payload, "base64url").toString("utf8"); } catch { return null; }
  const expected = crypto.createHmac("sha256", secret).update(email).digest("hex");
  const a = Buffer.from(mac || "", "hex");
  const b = Buffer.from(expected, "hex");
  if (a.length !== b.length || !crypto.timingSafeEqual(a, b)) return null;
  return email;
}

export function createEmail(config, options = {}) {
  if (typeof options.markUserVerified !== "function") {
    throw new Error("createEmail needs a markUserVerified(userId) hook to confirm a verify-email token");
  }
  // Fix the class, not the instance: a host app's own `templates` option must shape up like the
  // built-in registry before anything can be sent with it (AC8), never break at send time.
  if (options.templates) validateTemplates(options.templates);
  const now = options.now || (() => Date.now());
  const sleep = options.sleep || ((ms) => new Promise((r) => setTimeout(r, ms)));
  const log = options.logger || console;
  const store = options.store || new MemoryEmailStore({ now });
  const transport = transportFor(config, { ...options, now });
  const templates = { ...DEFAULT_TEMPLATES, ...(options.templates || {}) };
  const theme = { ...DEFAULT_THEME, ...(options.theme || {}) };
  const findUserByEmail = options.findUserByEmail || (async () => null);
  const setPassword = options.setPassword || (async () => { throw new Error("setPassword is not wired"); });
  const markUserVerified = options.markUserVerified;
  const canInvite = options.canInvite || (() => false); // default: nobody may invite
  const onInviteAccepted = options.onInviteAccepted || (async () => {});
  const inviteRoles = options.inviteRoles || ["member"];
  const onFailure = options.onFailure || (() => {});
  // Marketing (e.g. abandoned_cart) needs affirmative consent, not just the absence of an
  // unsubscribe: a host app that tracks opt-in wires this hook. With no hook wired, every
  // address defaults to NOT opted in, so marketing mail is skipped (recorded as
  // skipped_no_consent) until a host app wires real consent tracking; transactional mail is
  // never affected by this hook.
  const isMarketingOptedIn = options.isMarketingOptedIn || (async () => false);

  function link(path, token) {
    return `${config.baseUrl}${path}?token=${encodeURIComponent(token)}`;
  }

  function unsubscribeLink(token) {
    // RFC 8058 one-click unsubscribe is required to be reachable over https; force the scheme
    // regardless of APP_BASE_URL's own (a dev/preview catcher may run over plain http).
    const httpsBase = config.baseUrl.replace(/^http:/i, "https:");
    return `${httpsBase}/api/email/unsubscribe?token=${encodeURIComponent(token)}`;
  }

  // Equivalent work for the "no such account" branch of the reset/verify-send routes, so a
  // known address never takes measurably longer to answer than an unknown one (issueToken does
  // the same newToken()+hashToken() work; this discards the result instead of storing it).
  function dummyTokenWork() {
    hashToken(newToken());
  }

  function absoluteUrl(url) {
    if (url === undefined || url === null || url === "") return "";
    const s = String(url);
    if (/^\/(?!\/)/.test(s)) return config.baseUrl + s;
    if (/^https?:\/\/[^\s]+$/i.test(s)) return s;
    throw new EmailInputError("a notification's url must be an http(s) address or a path on this app");
  }

  // Send one templated message, at most once per dedupeKey. Resolves to the outbox row; a failure
  // is recorded on the row (status failed, last_error, attempts), logged and passed to onFailure,
  // never thrown away.
  async function send(template, { to, vars = {}, dedupeKey = null }) {
    const address = normalizeEmail(to);
    if (!address) throw new EmailInputError("not an email address");
    const msg = render(templates, template, { appName: config.appName, ...vars }, theme);
    let row = store.createMessage({ dedupeKey, template, to: address, subject: msg.subject, provider: transport.name });
    if (row.status !== "queued" && row.status !== "failed") return { ...row };

    if (msg.class === "marketing" && store.isSuppressed(address)) {
      row = store.transition(row.id, "suppressed", { last_error: null });
      return { ...row };
    }
    if (msg.class === "marketing" && !(await isMarketingOptedIn(address))) {
      row = store.transition(row.id, "skipped_no_consent", { last_error: null });
      return { ...row };
    }

    // The header allow-list: a caller never gets to pass arbitrary headers. X-Entity-Ref-ID
    // always; List-Unsubscribe and its RFC 8058 one-click companion only for marketing mail that
    // was not suppressed.
    const headers = { "X-Entity-Ref-ID": row.id };
    let unsubscribeToken;
    if (msg.class === "marketing") {
      unsubscribeToken = signUnsubscribeToken(config.unsubscribeSecret, address);
      headers["List-Unsubscribe"] = `<mailto:${config.unsubscribeMailto}>, <${unsubscribeLink(unsubscribeToken)}>`;
      headers["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click";
    }
    const message = { ...msg, template, from: config.from, replyTo: config.replyTo, to: address, headers };
    for (;;) {
      row = store.transition(row.id, "sending", { attempts: row.attempts + 1 });
      try {
        const { providerId } = await transport.send(message, { idempotencyKey: dedupeKey || row.id });
        row = store.transition(row.id, transport.name === "catcher" ? "caught" : "sent",
          { provider_message_id: providerId, sent_at: new Date(now()).toISOString(), last_error: null });
        return { ...row, unsubscribe_token: unsubscribeToken };
      } catch (err) {
        const e = err instanceof TransportError ? err : new TransportError("send_failed", { transient: false });
        if (e.transient && row.attempts < config.maxAttempts) {
          row = store.transition(row.id, "retrying", { last_error: e.code });
          await sleep(250 * 2 ** (row.attempts - 1));
          continue;
        }
        row = store.transition(row.id, "failed", { last_error: e.code });
        // The address stays in the outbox, not in the log.
        log.error(`[email] message ${row.id} (${template}) failed after ${row.attempts} attempt(s): ${e.code}`);
        try { onFailure({ ...row }); } catch { /* a failing hook never hides the failure */ }
        return { ...row };
      }
    }
  }

  async function notify(to, { title, body, url, action, dedupeKey = null } = {}) {
    if (!oneLine(title) || !body) throw new EmailInputError("a notification needs a title and a body");
    return send("notification", { to, dedupeKey, vars: { title: oneLine(title), body: String(body), url: absoluteUrl(url), action } });
  }

  const router = express.Router();
  const json = express.json({ limit: "16kb" });
  const bad = (res, status, error) => res.status(status).json({ error });

  router.get("/api/email/status", (req, res) => {
    res.set("Cache-Control", "no-store").json({
      provider: transport.name,
      from: config.from,
      catcher: transport.name === "catcher",
      catcher_url: transport.name === "catcher" ? "/dev/mail" : null,
      templates: Object.keys(templates),
      outbox: store.counts(),
    });
  });

  router.post("/api/email/password-reset", json, async (req, res, next) => {
    try {
      const email = normalizeEmail(req.body && req.body.email);
      // One answer for every address: whether an account exists is never revealed.
      const answer = () => res.status(202).json({ ok: true });
      if (!email) return bad(res, 400, "bad_email");
      if (store.recentTokenCount("password_reset", email, RESET_WINDOW_MS) >= RESET_LIMIT) return answer();
      const user = await findUserByEmail(email);
      if (!user) { dummyTokenWork(); return answer(); }
      const { token, row } = store.issueToken({ kind: "password_reset", email, userId: String(user.id), ttlMs: config.resetTtlMs });
      // The link is built from APP_BASE_URL, NEVER from the request's Host header (reset poisoning).
      // Not awaited: a known address must answer exactly as fast as an unknown one, or the
      // response time alone reveals whether the account exists.
      send("password_reset", { to: email, dedupeKey: `password_reset:${row.id}`,
        vars: { url: link(config.resetPath, token), minutes: Math.round(config.resetTtlMs / 60_000) } }).catch(() => {});
      return answer();
    } catch (err) { return next(err); }
  });

  router.post("/api/email/password-reset/confirm", json, async (req, res, next) => {
    try {
      const { token, password } = req.body || {};
      if (typeof password !== "string" || password.length < MIN_PASSWORD || password.length > MAX_PASSWORD) {
        return bad(res, 400, "weak_password");
      }
      const row = store.useToken("password_reset", token);
      if (!row) return bad(res, 400, "invalid_token");
      await setPassword(row.user_id, password);
      return res.status(204).end();
    } catch (err) { return next(err); }
  });

  router.post("/api/email/verify/send", json, async (req, res, next) => {
    try {
      const email = normalizeEmail(req.body && req.body.email);
      // One answer for every address: whether an account exists is never revealed.
      const answer = () => res.status(202).json({ ok: true });
      if (!email) return bad(res, 400, "bad_email");
      if (store.recentTokenCount("verify_email", email, RESET_WINDOW_MS) >= RESET_LIMIT) return answer();
      const user = await findUserByEmail(email);
      if (!user) { dummyTokenWork(); return answer(); }
      const { token, row } = store.issueToken({ kind: "verify_email", email, userId: String(user.id), ttlMs: config.verifyTtlMs });
      // Not awaited, for the same reason as password-reset above: a known address must not take
      // measurably longer to answer than an unknown one.
      send("verify_email", { to: email, dedupeKey: `verify_email:${row.id}`, vars: { url: link(config.verifyPath, token) } }).catch(() => {});
      return answer();
    } catch (err) { return next(err); }
  });

  router.post("/api/email/verify/confirm", json, async (req, res, next) => {
    try {
      const row = store.useToken("verify_email", req.body && req.body.token);
      if (!row) return bad(res, 400, "invalid_token");
      await markUserVerified(row.user_id);
      return res.status(204).end();
    } catch (err) { return next(err); }
  });

  router.post("/api/email/invites", json, async (req, res, next) => {
    try {
      const inviter = await canInvite(req);
      if (!inviter) return bad(res, 403, "forbidden");
      const email = normalizeEmail(req.body && req.body.email);
      if (!email) return bad(res, 400, "bad_email");
      const role = req.body && req.body.role !== undefined ? String(req.body.role) : inviteRoles[0];
      if (!ROLE.test(role) || !inviteRoles.includes(role)) return bad(res, 400, "bad_role");
      const invitedBy = typeof inviter === "object" ? String(inviter.id ?? "") || null : null;
      const inviterName = typeof inviter === "object" ? oneLine(inviter.name || inviter.email || "") : "";
      const { token, row } = store.issueToken({ kind: "invite", email, role, invitedBy, ttlMs: config.inviteTtlMs });
      const sent = await send("invite", { to: email, dedupeKey: `invite:${row.id}`,
        vars: { url: link(config.invitePath, token), inviter: inviterName, role, hours: Math.round(config.inviteTtlMs / 3_600_000) } });
      if (sent.status === "failed") {
        return res.status(502).json({ error: "email_not_sent", code: sent.last_error, invite_id: row.id, message_id: sent.id });
      }
      return res.status(201).json({ invite_id: row.id, message_id: sent.id, status: sent.status });
    } catch (err) { return next(err); }
  });

  router.post("/api/email/invites/accept", json, async (req, res, next) => {
    try {
      const row = store.useToken("invite", req.body && req.body.token);
      if (!row) return bad(res, 400, "invalid_token");
      await onInviteAccepted({ email: row.email, role: row.role, invitedBy: row.invited_by }, req);
      return res.json({ email: row.email, role: row.role });
    } catch (err) { return next(err); }
  });

  // Rate limit a public, unauthenticated route by IP + the token it was called with (so one
  // address's link cannot be used to exhaust another's budget). Over the limit, the caller gets
  // the same answer and nothing changes. A CodeQL-modelled limiter (express-rate-limit), not a
  // hand-rolled counter, so js/missing-rate-limiting recognises these routes as guarded.
  function unsubscribeKey(req) {
    const ip = ipKeyGenerator((req.ip || req.socket?.remoteAddress || "unknown").toString());
    const token = String((req.query && req.query.token) || (req.body && req.body.token) || "");
    return `${ip}:${token.slice(0, 64)}`;
  }
  const unsubscribeLimiter = rateLimit({
    windowMs: UNSUBSCRIBE_WINDOW_MS,
    limit: UNSUBSCRIBE_LIMIT,
    standardHeaders: false,
    legacyHeaders: false,
    keyGenerator: unsubscribeKey,
    handler: (req, res) => res.status(429).json({ error: "too_many_requests" }),
  });

  // Defense in depth against a flood of distinct, freshly-minted tokens from one IP (the
  // per-token limiter above can't catch that, since each token is its own bucket): a second,
  // much looser, IP-only ceiling. Sized well above what the per-token tests ever send from a
  // single IP, so it never fires in normal use or in the connector's own tests.
  const unsubscribeIpLimiter = rateLimit({
    windowMs: UNSUBSCRIBE_WINDOW_MS,
    limit: UNSUBSCRIBE_LIMIT * 20,
    standardHeaders: false,
    legacyHeaders: false,
    keyGenerator: (req) => ipKeyGenerator((req.ip || req.socket?.remoteAddress || "unknown").toString()),
    handler: (req, res) => res.status(429).json({ error: "too_many_requests" }),
  });

  const urlencoded = express.urlencoded({ extended: false, limit: "16kb" });

  // One-click unsubscribe (RFC 8058): GET is the mailbox-client-click link, but GET must never
  // change state (mail-link scanners and preview-fetchers prefetch GET links, which would
  // unsubscribe an address nobody asked to unsubscribe). GET only confirms the token is valid
  // and tells the caller to POST; POST is the one-click resubmission real mail clients perform
  // (and what a confirm-then-POST page built on this token would call) and is the only verb that
  // calls suppress(). POST accepts the token from the query string (where a real RFC 8058
  // client's `List-Unsubscribe=One-Click` body puts nothing but that marker: the token stays in
  // the URL copied from the List-Unsubscribe header) or from a JSON/urlencoded body (a same-page
  // form).
  router.get("/api/email/unsubscribe", unsubscribeIpLimiter, unsubscribeLimiter, async (req, res, next) => {
    try {
      const email = verifyUnsubscribeToken(config.unsubscribeSecret, req.query && req.query.token);
      if (!email) return res.status(200).json({ ok: false, error: "invalid_token" });
      return res.status(200).json({
        ok: true,
        unsubscribed: false,
        message: "This link has not unsubscribed you yet. Submit the form below (or your mail " +
          "client's one-click unsubscribe) to confirm.",
        form: { method: "POST", action: req.originalUrl },
      });
    } catch (err) { return next(err); }
  });

  router.post("/api/email/unsubscribe", urlencoded, json, unsubscribeIpLimiter, unsubscribeLimiter, async (req, res, next) => {
    try {
      const token = (req.query && req.query.token) || (req.body && req.body.token);
      const email = verifyUnsubscribeToken(config.unsubscribeSecret, token);
      if (!email) return res.status(200).json({ ok: false, error: "invalid_token" });
      store.suppress(email);
      return res.status(200).json({ ok: true, unsubscribed: true });
    } catch (err) { return next(err); }
  });

  // ---- the mail catcher (builds, previews, development; never production) -----------------------
  const caught = () => (transport.name === "catcher" ? transport.messages : null);
  const devHeaders = (res) => res.set({ "Cache-Control": "no-store", "X-Robots-Tag": "noindex", "Referrer-Policy": "no-referrer" });

  router.get("/dev/mail", (req, res) => {
    devHeaders(res).set("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'");
    res.type("html").send(inboxPage(caught(), transport.name, config.appName));
  });

  router.get("/dev/mail/messages", (req, res) => {
    const messages = caught();
    devHeaders(res).json({
      enabled: Boolean(messages), provider: transport.name,
      messages: (messages || []).map(({ id, at, to, subject, template }) => ({ id, at, to, subject, template })),
    });
  });

  router.get("/dev/mail/messages/:id", (req, res) => {
    const found = (caught() || []).find((m) => m.id === req.params.id);
    if (!found) return bad(devHeaders(res), 404, "not_found");
    return devHeaders(res).json(found);
  });

  router.delete("/dev/mail/messages", (req, res) => {
    if (!caught()) return bad(devHeaders(res), 404, "catcher_off");
    transport.clear();
    return devHeaders(res).status(204).end();
  });

  // Errors are fixed codes: never a stack trace, a provider's answer or an address.
  router.use((err, req, res, next) => {
    if (res.headersSent) return next(err);
    if (err instanceof EmailInputError) return bad(res, 400, "bad_request");
    if (err && err.type === "entity.parse.failed") return bad(res, 400, "bad_json");
    if (err && err.type === "entity.too.large") return bad(res, 413, "too_large");
    log.error(`[email] ${req.method} ${req.path} failed: ${err && err.name}`);
    return bad(res, 500, "email_error");
  });

  // The operator's PII-retention setting (EMAIL_PII_RETENTION_DAYS). A host app can still call
  // this itself (a cron, a worker tick) and/or disable the built-in timer below with
  // `options.autoPurgePii = false`; by default the connector now self-schedules so retention is
  // enforced even when nothing else remembers to call it.
  function purgePii() {
    return store.purgeExpiredPii(config.piiRetentionDays * 24 * 60 * 60_000);
  }

  if (options.autoPurgePii !== false) {
    const purgeIntervalMs = options.piiPurgeIntervalMs || 24 * 60 * 60_000;
    const timer = setInterval(purgePii, purgeIntervalMs);
    timer.unref?.();
  }

  return { router, send, notify, store, transport, config, purgePii };
}

function linkify(escaped) {
  return escaped.replace(/(https?:\/\/[^\s<"]+)/g, '<a href="$1" rel="noreferrer">$1</a>');
}

export function inboxPage(messages, provider, appName) {
  const head = `<!doctype html><html><head><meta charset="utf-8"><title>Mail catcher · ${escapeHtml(appName)}</title>` +
    "<style>body{font-family:system-ui,sans-serif;margin:24px;max-width:860px;color:#1f2328}" +
    "details{border:1px solid #d0d7de;border-radius:6px;margin:8px 0;padding:8px 12px}" +
    "summary{cursor:pointer}pre{white-space:pre-wrap;background:#f6f8fa;padding:12px;border-radius:6px}" +
    ".dim{color:#6e7781}</style></head><body>";
  if (!messages) {
    return `${head}<h1>Mail catcher</h1><p>The mail catcher is off: this app sends email through ` +
      `<b>${escapeHtml(provider)}</b>${provider === "off" ? " (no provider is set, so nothing is sent)" : ""}.</p></body></html>`;
  }
  const items = messages.map((m) => `<details><summary><b>${escapeHtml(m.subject)}</b> ` +
    `<span class="dim">to ${escapeHtml(m.to)} · ${escapeHtml(m.at)} · ${escapeHtml(m.template)}</span></summary>` +
    `<pre>${linkify(escapeHtml(m.text))}</pre></details>`).join("");
  return `${head}<h1>Mail catcher</h1><p class="dim">Every email this app sends is kept here instead of being ` +
    "delivered (no provider is set). It holds the newest 200; restarting the app empties it.</p>" +
    (items || "<p>No mail yet.</p>") + "</body></html>";
}
