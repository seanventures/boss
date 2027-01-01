// The disputes pack's status provider, stubbed over synthetic rows until feat/p4-disputes lands
// its API. Replace `createDisputesStub()` with a provider over that API; the statuses below are
// the customer-facing words for the dispute lifecycle and move with it.

import { createMemoryProvider } from "./memory-provider.mjs";

export const DISPUTE_STATUSES = [
  { key: "received", label: "Received",
    customer_text: "We have your dispute and will review it shortly." },
  { key: "under_review", label: "Under review",
    customer_text: "A specialist is reviewing your dispute." },
  { key: "documents_requested", label: "We need documents",
    customer_text: "Please upload the documents listed below so we can continue." },
  { key: "provisional_credit", label: "Temporary credit issued",
    customer_text: "We have put a temporary credit on your account while we investigate." },
  { key: "with_card_network", label: "With the card network",
    customer_text: "We have sent your dispute to the card network and are waiting for the merchant's answer." },
  { key: "resolved_in_favour", label: "Resolved in your favour", terminal: true,
    customer_text: "Your dispute is resolved in your favour. Any temporary credit is now final." },
  { key: "resolved_not_in_favour", label: "Resolved", terminal: true,
    customer_text: "Your dispute is resolved. We have sent you a letter explaining the outcome." },
  { key: "withdrawn", label: "Withdrawn", terminal: true,
    customer_text: "This dispute was withdrawn." },
];

// Synthetic only: example.test addresses, no real people, institutions or card numbers.
const CUSTOMERS = [
  { customer_id: "cust-d-001", email: "customer.one@example.test" },
  { customer_id: "cust-d-002", email: "customer.two@example.test" },
];

const ITEMS = [
  {
    ref: "DSP-1001", customer_id: "cust-d-001", title: "Card payment to Merchant 0142",
    status: "documents_requested", opened_at: "2026-12-01T09:00:00Z", updated_at: "2026-12-03T10:00:00Z",
    timeline: [
      { at: "2026-12-01T09:00:00Z", status: "received" },
      { at: "2026-12-02T11:00:00Z", status: "under_review" },
      { at: "2026-12-03T10:00:00Z", status: "documents_requested" },
    ],
    requested_documents: [
      { id: "doc-d-1", label: "Receipt or order confirmation", status: "requested", due_at: "2026-12-17T00:00:00Z" },
    ],
    messages: [{ id: "msg-d-1", at: "2026-12-03T10:00:00Z", from: "team",
      body: "Could you upload the order confirmation for this payment?" }],
    // Staff-only fields a real dispute carries; the portal must never show them.
    network_reason_code: "13.1", representment_deadline: "2026-12-20", internal_notes: "merchant has prior disputes",
  },
  {
    ref: "DSP-1002", customer_id: "cust-d-002", title: "Card payment to Merchant 0977",
    status: "under_review", opened_at: "2026-12-05T09:00:00Z", updated_at: "2026-12-05T12:00:00Z",
    timeline: [
      { at: "2026-12-05T09:00:00Z", status: "received" },
      { at: "2026-12-05T12:00:00Z", status: "under_review" },
    ],
    requested_documents: [], messages: [],
    network_reason_code: "10.4",
  },
];

export function createDisputesStub(options = {}) {
  return createMemoryProvider({
    kind: "dispute",
    labels: { item: "dispute", items: "disputes" },
    statuses: DISPUTE_STATUSES,
    customers: CUSTOMERS,
    items: ITEMS,
    ...options,
  });
}
