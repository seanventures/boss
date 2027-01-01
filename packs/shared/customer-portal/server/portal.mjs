// The shared customer status portal: passwordless sign-in (a magic link or a one-time code, one
// email carries both), sessions, per-customer access control, document upload, messages and
// notifications (in-app always, email through the G13 email set, rate-limited). Transport-free:
// http.mjs maps it onto routes, and a pack can call it in-process (notify() from its workflow).
//
// Identity is the pack's own: a customer is whoever the pack's status provider says owns the
// contact address. The portal stores no passwords at all.

import crypto from "node:crypto";

import { portalConfig } from "./config.mjs";
import { assertStatusProvider, projectDocument, projectItem, projectSummary, statusOf } from "./provider.mjs";
import { portalTemplates, statusTemplateName } from "./templates.mjs";

export class PortalError extends Error {
  constructor(code, status, message, extra = {}) {
    super(message);
    this.code = code;
    this.status = status;
    Object.assign(this, extra);
  }
}

const WINDOW_15_MIN = 15 * 60_000;
const HOUR = 3_600_000;

export const UPLOAD_TYPES = {
  "application/pdf": (b) => b.subarray(0, 5).toString("latin1") === "%PDF-",
  "image/png": (b) => b.subarray(0, 8).equals(Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a])),
  "image/jpeg": (b) => b[0] === 0xff && b[1] === 0xd8 && b[2] === 0xff,
  "image/heic": (b) => b.subarray(4, 8).toString("latin1") === "ftyp",
  "image/webp": (b) => b.subarray(0, 4).toString("latin1") === "RIFF" && b.subarray(8, 12).toString("latin1") === "WEBP",
};

export function normalizeContact(value) {
  const v = String(value ?? "").trim().toLowerCase();
  return /^[^\s@<>"]{1,64}@[^\s@<>"]{1,190}\.[a-z0-9-]{2,63}$/.test(v) ? v : "";
}

function sha256(value) {
  return crypto.createHash("sha256").update(String(value)).digest("hex");
}

function token() {
  return crypto.randomBytes(32).toString("base64url");
}

function safeFilename(name) {
  const base = String(name ?? "").split(/[\\/]/).pop() || "";
  const clean = base.replace(/[\x00-\x1f\x7f"<>:|?*]+/g, "").trim().slice(0, 120);
  return clean || "document";
}

export function createPortal({
  provider, store, mailer = null, secret, baseUrl, portalPath = "/portal",
  effectiveConfig = {}, now = () => new Date(), onAudit = null, logger = console,
}) {
  assertStatusProvider(provider);
  if (!store) throw new Error("createPortal needs a store (createPgStore in production)");
  if (typeof secret !== "string" || secret.length < 32) {
    throw new Error("createPortal needs a secret of at least 32 characters (PORTAL_SECRET)");
  }
  let base = String(baseUrl || "");
  while (base.endsWith("/")) base = base.slice(0, -1); // no regex: a run of slashes stays linear
  if (!/^https?:\/\/[^\s]+$/i.test(base)) throw new Error("createPortal needs an http(s) baseUrl");
  const cfg = portalConfig(effectiveConfig);
  const templates = portalTemplates(provider);
  const contactHash = (contact) => crypto.createHmac("sha256", secret).update(`contact:${contact}`).digest("hex");
  const codeMac = (challengeId, code) =>
    crypto.createHmac("sha256", secret).update(`code:${challengeId}:${code}`).digest("hex");

  async function audit(event, fields = {}) {
    const row = { at: now().toISOString(), event, customer_id: fields.customer_id || null,
      item_ref: fields.item_ref || null, payload: fields.payload || {} };
    await store.appendAudit(row);
    if (onAudit) {
      try { await onAudit(row); } catch (err) { logger.warn?.(`portal audit hook failed: ${err.message}`); }
    }
  }

  async function limit(bucket, max, windowMs) {
    const count = await store.hit(bucket, windowMs, now());
    if (count > max) {
      const retryAfter = Math.ceil((windowMs - (now().getTime() % windowMs)) / 1000);
      throw new PortalError("rate_limited", 429, "Too many requests. Please wait and try again.",
        { retryAfter });
    }
  }

  function itemUrl(ref) {
    return `${base}${portalPath}/items/${encodeURIComponent(ref)}`;
  }

  async function sendEmail(template, { to, vars, dedupeKey }) {
    if (!mailer) return "no_mailer";
    try {
      const out = await mailer.send(template, { to, dedupeKey, vars: { appName: cfg.branding.orgName, ...vars } });
      return out && out.status === "failed" ? "failed" : "sent";
    } catch (err) {
      logger.warn?.(`portal email ${template} failed: ${err.message}`);
      return "failed";
    }
  }

  // --- sign-in ------------------------------------------------------------------------------

  /**
   * Ask for a sign-in email. The answer is the same whether or not the address belongs to a
   * customer, so the portal never tells anyone who has a case.
   */
  async function requestSignIn({ contact, ip = "unknown" }) {
    const address = normalizeContact(contact);
    if (!address) throw new PortalError("invalid_contact", 400, "Enter a valid email address.");
    const ch = contactHash(address);
    await limit(`sign_in:ip:${sha256(ip)}`, cfg.signInPerIp, WINDOW_15_MIN);
    await limit(`sign_in:contact:${ch}`, cfg.signInPerContact, WINDOW_15_MIN);
    const customer = await provider.findCustomerByContact(address);
    if (!customer) {
      codeMac("dummy", "000000"); // the same work either way
      await audit("portal.sign_in.requested", { payload: { known: false, contact_hash: ch } });
      return { status: "sent" };
    }
    const id = `chl_${crypto.randomBytes(12).toString("hex")}`;
    const link = token();
    const code = String(crypto.randomInt(0, 1_000_000)).padStart(6, "0");
    const created = now();
    await store.createChallenge({
      id, customer_id: customer.customer_id, contact_hash: ch, link_hash: sha256(link),
      code_mac: codeMac(id, code), created_at: created.toISOString(),
      expires_at: new Date(created.getTime() + cfg.linkTtlMs).toISOString(),
    });
    const url = `${base}${portalPath}/sign-in?token=${encodeURIComponent(link)}`;
    const email = await sendEmail("portal_sign_in", {
      to: customer.email, dedupeKey: `portal_sign_in:${id}`,
      vars: { url, code, minutes: Math.round(cfg.linkTtlMs / 60_000) },
    });
    await audit("portal.sign_in.requested", { customer_id: customer.customer_id,
      payload: { known: true, challenge_id: id, email } });
    return { status: "sent" };
  }

  async function openSession(customerId, method, challengeId) {
    const id = token();
    const t = now().getTime();
    await store.createSession({
      id_hash: sha256(id), customer_id: customerId, created_at: new Date(t).toISOString(),
      idle_expires_at: new Date(t + cfg.sessionIdleMs).toISOString(),
      absolute_expires_at: new Date(t + cfg.sessionMaxMs).toISOString(),
    });
    await audit("portal.sign_in.succeeded", { customer_id: customerId,
      payload: { method, challenge_id: challengeId } });
    return { sessionId: id, customer_id: customerId, maxAgeSeconds: Math.floor(cfg.sessionMaxMs / 1000) };
  }

  /** Sign in with the link's token. Works once, before it expires; the code dies with it. */
  async function signInWithLink({ token: linkToken, ip = "unknown" }) {
    await limit(`verify:ip:${sha256(ip)}`, cfg.signInPerIp * 2, WINDOW_15_MIN);
    const row = linkToken ? await store.consumeChallengeByLink(sha256(String(linkToken)), now()) : null;
    if (!row) {
      await audit("portal.sign_in.failed", { payload: { method: "link", reason: "invalid_or_used" } });
      throw new PortalError("link_invalid", 401,
        "This sign-in link has expired or was already used. Ask for a new one.");
    }
    return openSession(row.customer_id, "link", row.id);
  }

  /** Sign in with the emailed code. Wrong codes count; the last allowed miss burns the challenge. */
  async function signInWithCode({ contact, code, ip = "unknown" }) {
    await limit(`verify:ip:${sha256(ip)}`, cfg.signInPerIp * 2, WINDOW_15_MIN);
    const address = normalizeContact(contact);
    const fail = async (reason) => {
      await audit("portal.sign_in.failed", { payload: { method: "code", reason } });
      return new PortalError("code_invalid", 401, "That code is not right, or it has expired. Check it or ask for a new one.");
    };
    if (!address || !/^\d{6}$/.test(String(code || ""))) throw await fail("malformed");
    const row = await store.openChallengeForContact(contactHash(address), now());
    if (!row) throw await fail("no_open_challenge");
    const expected = Buffer.from(row.code_mac, "hex");
    const given = Buffer.from(codeMac(row.id, String(code)), "hex");
    if (!crypto.timingSafeEqual(expected, given)) {
      const attempts = await store.recordCodeFailure(row.id);
      if (attempts >= cfg.codeMaxAttempts) await store.consumeChallenge(row.id, now());
      throw await fail(attempts >= cfg.codeMaxAttempts ? "too_many_attempts" : "wrong_code");
    }
    if (!(await store.consumeChallenge(row.id, now()))) throw await fail("already_used");
    return openSession(row.customer_id, "code", row.id);
  }

  /** The session behind a cookie value, sliding its idle expiry; null when there is none. */
  async function session(sessionId) {
    if (!sessionId) return null;
    const idHash = sha256(String(sessionId));
    const s = await store.getSession(idHash, now());
    if (!s) return null;
    await store.touchSession(idHash, new Date(now().getTime() + cfg.sessionIdleMs).toISOString());
    return { customer_id: s.customer_id };
  }

  async function signOut(sessionId) {
    if (!sessionId) return;
    const idHash = sha256(String(sessionId));
    const s = await store.getSession(idHash, now());
    await store.deleteSession(idHash);
    if (s) await audit("portal.session.ended", { customer_id: s.customer_id });
  }

  // --- the customer's own items ---------------------------------------------------------------

  /**
   * The item, only when this customer owns it. Anyone else gets the same not-found a missing
   * ref gets, so the portal never confirms that somebody else's case exists.
   */
  async function ownItem(who, ref) {
    const item = ref ? await provider.getItem(String(ref)) : null;
    if (!item || item.customer_id !== who.customer_id) {
      await audit("portal.access.denied", { customer_id: who.customer_id, item_ref: String(ref || "").slice(0, 64) });
      throw new PortalError("not_found", 404, `No such ${provider.labels.item}.`);
    }
    return item;
  }

  async function listItems(who) {
    const rows = await provider.listItems(who.customer_id);
    return rows.map((r) => projectSummary(provider, r));
  }

  async function getItem(who, ref) {
    const item = await ownItem(who, ref);
    await audit("portal.item.viewed", { customer_id: who.customer_id, item_ref: item.ref });
    return projectItem(provider, item);
  }

  async function uploadDocument(who, ref, documentId, { filename, content_type, data }) {
    const item = await ownItem(who, ref);
    const doc = (item.requested_documents || []).find((d) => d.id === documentId);
    if (!doc) throw new PortalError("not_found", 404, "No such requested document.");
    if (!["requested", "rejected"].includes(doc.status)) {
      throw new PortalError("not_requested", 409, "We already have this document.");
    }
    const check = UPLOAD_TYPES[String(content_type || "").toLowerCase()];
    if (!check) throw new PortalError("unsupported_type", 415, "Upload a PDF, JPEG, PNG, HEIC or WebP file.");
    const bytes = Buffer.isBuffer(data) ? data : Buffer.from(String(data || ""), "base64");
    if (bytes.length === 0) throw new PortalError("empty_file", 400, "The file is empty.");
    if (bytes.length > cfg.uploadMaxBytes) {
      throw new PortalError("too_large", 413,
        `The file is larger than ${Math.round(cfg.uploadMaxBytes / 1048576)} MB.`);
    }
    if (!check(bytes)) throw new PortalError("type_mismatch", 415, "The file's contents do not match its type.");
    const file = {
      filename: safeFilename(filename), content_type: String(content_type).toLowerCase(),
      size: bytes.length, sha256: crypto.createHash("sha256").update(bytes).digest("hex"), bytes,
    };
    const updated = await provider.attachDocument(item.ref, documentId, file);
    await audit("portal.document.uploaded", { customer_id: who.customer_id, item_ref: item.ref,
      payload: { document_id: documentId, size: file.size, sha256: file.sha256, content_type: file.content_type } });
    return projectDocument(updated);
  }

  async function postMessage(who, ref, body) {
    const item = await ownItem(who, ref);
    const text = String(body ?? "").trim();
    if (!text) throw new PortalError("empty_message", 400, "Write a message first.");
    if (text.length > 4000) throw new PortalError("message_too_long", 400, "Keep a message under 4000 characters.");
    await limit(`message:${who.customer_id}`, 20, HOUR);
    const message = await provider.postMessage(item.ref, { body: text });
    await audit("portal.message.posted", { customer_id: who.customer_id, item_ref: item.ref,
      payload: { message_id: message.id, length: text.length } });
    return projectItem(provider, { ...item, messages: [message] }).messages[0];
  }

  async function listNotifications(who) {
    const rows = await store.listNotifications(who.customer_id);
    return rows.map((n) => ({ id: n.id, item_ref: n.item_ref, event: n.event, title: n.title,
      body: n.body, created_at: n.created_at, read: Boolean(n.read_at) }));
  }

  async function markNotificationRead(who, id) {
    if (!(await store.markNotificationRead(who.customer_id, String(id || ""), now()))) {
      throw new PortalError("not_found", 404, "No such notification.");
    }
  }

  // --- notifications --------------------------------------------------------------------------

  /**
   * Tell the customer something changed on their item: the pack calls this from its workflow
   * (status change, a document request, a team message). The in-app notification is always
   * kept; the email goes out unless the item already had `portal_email_per_item_per_hour` emails
   * this hour, in which case it is recorded as rate_limited and the in-app one stands.
   */
  async function notify({ ref, event, to = null, at = null }) {
    const item = await provider.getItem(String(ref));
    if (!item) throw new Error(`notify: no ${provider.kind} ${ref}`);
    const customer = await provider.getCustomer(item.customer_id);
    const noun = provider.labels.item;
    let template;
    let title;
    let body;
    if (event === "status_changed") {
      const status = statusOf(provider, to || item.status);
      if (!status) throw new Error(`notify: unknown status ${to}`);
      template = statusTemplateName(provider, status.key);
      title = `${status.label}`;
      body = status.customer_text;
    } else if (event === "document_requested") {
      template = "portal_document_requested";
      title = "We need a document";
      body = `Upload the requested document to continue your ${noun}.`;
    } else if (event === "message_received") {
      template = "portal_message_received";
      title = "New message";
      body = `You have a new message about your ${noun}.`;
    } else {
      throw new Error(`notify: unknown event ${event}`);
    }
    const stamp = at || now().toISOString();
    const dedupeKey = `portal:${item.ref}:${event}:${to || ""}:${stamp}`;
    const note = await store.addNotification({
      id: `ntf_${crypto.randomBytes(10).toString("hex")}`, customer_id: item.customer_id,
      item_ref: item.ref, event, title, body, created_at: now().toISOString(), email_status: "pending",
    });

    let emailStatus = "disabled";
    if (cfg.emailNotifications && customer && customer.email) {
      const since = new Date(now().getTime() - HOUR);
      const recent = await store.countEmails(item.customer_id, item.ref, since);
      if (recent >= cfg.emailPerItemPerHour) {
        emailStatus = "rate_limited";
      } else if (!(await store.claimEmail({ dedupe_key: dedupeKey, customer_id: item.customer_id,
        item_ref: item.ref, template, sent_at: now().toISOString() }))) {
        emailStatus = "duplicate";
      } else {
        emailStatus = await sendEmail(template, { to: customer.email, dedupeKey,
          vars: { url: itemUrl(item.ref), ref: item.ref, item: noun } });
      }
    }
    await store.setNotificationEmailStatus(note.id, emailStatus);
    await audit(emailStatus === "rate_limited" ? "portal.notification.rate_limited" : "portal.notification.created",
      { customer_id: item.customer_id, item_ref: item.ref, payload: { event, template, email: emailStatus } });
    return { id: note.id, email: emailStatus, template };
  }

  return {
    config: cfg, templates, provider,
    requestSignIn, signInWithLink, signInWithCode, session, signOut,
    listItems, getItem, uploadDocument, postMessage,
    listNotifications, markNotificationRead, notify,
    branding: () => ({ ...cfg.branding, labels: provider.labels }),
  };
}
