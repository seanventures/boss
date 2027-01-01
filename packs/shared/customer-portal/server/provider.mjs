// The status-provider interface: the one seam between the shared customer portal and a pack.
//
// The portal owns sign-in, sessions, access control, notifications and the customer-facing
// pages. A pack (disputes, claims, ...) owns its items and their lifecycle, and implements this
// interface over its own API or tables. The portal never reads a pack's tables directly.
//
//   kind                    "dispute" | "claim" | any lower-case word: names the item type
//   labels                  { item: "dispute", items: "disputes" }: customer-facing nouns
//   statuses                [{ key, label, customer_text, terminal? }]: every status the item can
//                           be in, in the words a customer reads. One email template is built per
//                           status (templates.mjs), so a new status is a new template.
//   findCustomerByContact(contact)  -> { customer_id, email } | null
//                           contact is a normalized email address. null when no customer has it.
//   getCustomer(customer_id)        -> { customer_id, email } | null
//   listItems(customer_id)          -> [{ ref, title, status, updated_at }]
//   getItem(ref)                    -> Item | null, where Item is
//                           { ref, customer_id, title, status, opened_at, updated_at,
//                             timeline: [{ at, status, note? }],
//                             requested_documents: [{ id, label, description?, due_at?, status }],
//                             messages: [{ id, at, from: "customer" | "team", body }] }
//                           A provider may return more fields than these; the portal projects
//                           every item to exactly this shape before a customer sees it
//                           (projectItem), so an internal field (a fraud flag, a reserve, a
//                           network reason code) can never leak through the portal.
//   attachDocument(ref, document_id, file) -> the updated requested document
//                           file = { filename, content_type, size, sha256, bytes }
//   postMessage(ref, { body })      -> the new message
//
// Every method may be async. Document status is one of DOCUMENT_STATUSES.

export const DOCUMENT_STATUSES = ["requested", "received", "accepted", "rejected"];

const REQUIRED_METHODS = [
  "findCustomerByContact", "getCustomer", "listItems", "getItem", "attachDocument", "postMessage",
];

const KIND = /^[a-z][a-z0-9_]{1,31}$/;
const STATUS_KEY = /^[a-z][a-z0-9_]{1,47}$/;

/** Every way `provider` falls short of the interface, as readable findings ([] when it conforms). */
export function providerFindings(provider) {
  const out = [];
  if (!provider || typeof provider !== "object") return ["a status provider must be an object"];
  if (!KIND.test(String(provider.kind || ""))) out.push("kind must be a lower-case word (e.g. \"dispute\")");
  const labels = provider.labels || {};
  if (!labels.item || !labels.items) out.push("labels needs item and items (the customer-facing nouns)");
  for (const m of REQUIRED_METHODS) {
    if (typeof provider[m] !== "function") out.push(`${m} must be a function`);
  }
  const statuses = Array.isArray(provider.statuses) ? provider.statuses : null;
  if (!statuses || statuses.length === 0) {
    out.push("statuses must list every status, in customer words");
  } else {
    const seen = new Set();
    statuses.forEach((s, i) => {
      if (!s || !STATUS_KEY.test(String(s.key || ""))) out.push(`statuses[${i}].key must be a snake_case word`);
      else if (seen.has(s.key)) out.push(`statuses[${i}].key ${s.key} is listed twice`);
      else seen.add(s.key);
      if (!s || !String(s.label || "").trim()) out.push(`statuses[${i}].label is empty`);
      if (!s || !String(s.customer_text || "").trim()) out.push(`statuses[${i}].customer_text is empty`);
    });
    if (!statuses.some((s) => s && s.terminal)) out.push("at least one status must be terminal");
  }
  return out;
}

/** Throws with every finding when `provider` does not implement the interface. */
export function assertStatusProvider(provider) {
  const findings = providerFindings(provider);
  if (findings.length) {
    throw new Error(`not a status provider:\n- ${findings.join("\n- ")}`);
  }
  return provider;
}

export function statusOf(provider, key) {
  return (provider.statuses || []).find((s) => s.key === key) || null;
}

function iso(value) {
  if (value === undefined || value === null || value === "") return null;
  const d = value instanceof Date ? value : new Date(value);
  return Number.isNaN(d.getTime()) ? null : d.toISOString();
}

function text(value, limit) {
  return String(value ?? "").slice(0, limit);
}

/**
 * The customer-facing shape of an item: an allow-list, never a spread. Fields the pack keeps for
 * its own staff (fraud flags, reserves, reason codes, adjuster notes) are dropped here.
 */
export function projectItem(provider, item) {
  const status = statusOf(provider, item.status);
  return {
    ref: text(item.ref, 64),
    kind: provider.kind,
    title: text(item.title, 200),
    status: item.status,
    status_label: status ? status.label : text(item.status, 64),
    status_text: status ? status.customer_text : "",
    terminal: Boolean(status && status.terminal),
    opened_at: iso(item.opened_at),
    updated_at: iso(item.updated_at),
    timeline: (item.timeline || []).map((t) => {
      const s = statusOf(provider, t.status);
      return {
        at: iso(t.at),
        status: t.status,
        label: s ? s.label : text(t.status, 64),
        note: t.note ? text(t.note, 500) : null,
      };
    }),
    requested_documents: (item.requested_documents || []).map(projectDocument),
    messages: (item.messages || []).map((m) => ({
      id: text(m.id, 64),
      at: iso(m.at),
      from: m.from === "customer" ? "customer" : "team",
      body: text(m.body, 4000),
    })),
  };
}

export function projectDocument(d) {
  return {
    id: text(d.id, 64),
    label: text(d.label, 200),
    description: d.description ? text(d.description, 500) : null,
    due_at: iso(d.due_at),
    status: DOCUMENT_STATUSES.includes(d.status) ? d.status : "requested",
    filename: d.filename ? text(d.filename, 200) : null,
  };
}

export function projectSummary(provider, item) {
  const status = statusOf(provider, item.status);
  return {
    ref: text(item.ref, 64),
    kind: provider.kind,
    title: text(item.title, 200),
    status: item.status,
    status_label: status ? status.label : text(item.status, 64),
    updated_at: iso(item.updated_at),
  };
}
