// An in-memory status provider over synthetic rows: the base both stubs build on, until the
// disputes and claims packs' own APIs land. It also carries the test hooks a stub needs
// (`setStatus`, `requestDocument`, `addTeamMessage`), which a real provider does not.

import { DOCUMENT_STATUSES, assertStatusProvider } from "../provider.mjs";

let counter = 0;
function nextId(prefix) {
  counter += 1;
  return `${prefix}-${String(counter).padStart(4, "0")}`;
}

function clone(value) {
  return structuredClone(value);
}

export function createMemoryProvider({ kind, labels, statuses, customers, items, now = () => new Date() }) {
  const byCustomer = new Map(customers.map((c) => [c.customer_id, clone(c)]));
  const byRef = new Map(items.map((i) => [i.ref, clone(i)]));

  function must(ref) {
    const item = byRef.get(ref);
    if (!item) throw new Error(`no ${kind} ${ref}`);
    return item;
  }

  const provider = {
    kind,
    labels,
    statuses,

    async findCustomerByContact(contact) {
      for (const c of byCustomer.values()) {
        if (c.email.toLowerCase() === String(contact).toLowerCase()) {
          return { customer_id: c.customer_id, email: c.email };
        }
      }
      return null;
    },

    async getCustomer(customerId) {
      const c = byCustomer.get(customerId);
      return c ? { customer_id: c.customer_id, email: c.email } : null;
    },

    async listItems(customerId) {
      return [...byRef.values()]
        .filter((i) => i.customer_id === customerId)
        .map((i) => ({ ref: i.ref, title: i.title, status: i.status, updated_at: i.updated_at }));
    },

    async getItem(ref) {
      const item = byRef.get(ref);
      return item ? clone(item) : null;
    },

    async attachDocument(ref, documentId, file) {
      const item = must(ref);
      const doc = (item.requested_documents || []).find((d) => d.id === documentId);
      if (!doc) throw new Error(`no requested document ${documentId}`);
      doc.status = "received";
      doc.filename = file.filename;
      doc.sha256 = file.sha256;
      doc.size = file.size;
      item.updated_at = now().toISOString();
      return clone(doc);
    },

    async postMessage(ref, { body }) {
      const item = must(ref);
      const message = { id: nextId("msg"), at: now().toISOString(), from: "customer", body };
      item.messages = [...(item.messages || []), message];
      item.updated_at = message.at;
      return clone(message);
    },

    // --- stub-only hooks: what the pack's own workflow does in the real thing ---------------

    /** Move an item to `status`; returns the event to hand to portal.notify(). */
    setStatus(ref, status, note = null) {
      if (!statuses.some((s) => s.key === status)) throw new Error(`unknown status ${status}`);
      const item = must(ref);
      const from = item.status;
      const at = now().toISOString();
      item.status = status;
      item.updated_at = at;
      item.timeline = [...(item.timeline || []), { at, status, note }];
      return { ref, event: "status_changed", from, to: status, at };
    },

    requestDocument(ref, { label, description = null, due_at = null }) {
      const item = must(ref);
      const doc = { id: nextId("doc"), label, description, due_at, status: DOCUMENT_STATUSES[0] };
      item.requested_documents = [...(item.requested_documents || []), doc];
      item.updated_at = now().toISOString();
      return { ref, event: "document_requested", document_id: doc.id, at: item.updated_at };
    },

    addTeamMessage(ref, body) {
      const item = must(ref);
      const message = { id: nextId("msg"), at: now().toISOString(), from: "team", body };
      item.messages = [...(item.messages || []), message];
      item.updated_at = message.at;
      return { ref, event: "message_received", message_id: message.id, at: message.at };
    },
  };
  return assertStatusProvider(provider);
}
