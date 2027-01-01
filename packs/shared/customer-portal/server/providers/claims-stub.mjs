// The claims pack's status provider, stubbed over synthetic rows until feat/p4-claims lands its
// API. Replace `createClaimsStub()` with a provider over that API; the statuses below are the
// customer-facing words for the claim lifecycle and move with it.

import { createMemoryProvider } from "./memory-provider.mjs";

export const CLAIM_STATUSES = [
  { key: "reported", label: "Reported",
    customer_text: "We have your claim and have opened a file." },
  { key: "documents_requested", label: "We need documents",
    customer_text: "Please upload the documents listed below so we can assess your claim." },
  { key: "adjuster_assigned", label: "Adjuster assigned",
    customer_text: "An adjuster is looking after your claim and may contact you." },
  { key: "under_assessment", label: "Being assessed",
    customer_text: "We are assessing your claim." },
  { key: "approved", label: "Approved",
    customer_text: "Your claim is approved. Payment is on its way." },
  { key: "paid", label: "Paid", terminal: true,
    customer_text: "We have paid your claim." },
  { key: "declined", label: "Decided", terminal: true,
    customer_text: "We have made a decision on your claim and sent you a letter explaining it." },
  { key: "closed", label: "Closed", terminal: true,
    customer_text: "This claim is closed." },
];

// Synthetic only: example.test addresses, no real people, insurers or policies.
const CUSTOMERS = [
  { customer_id: "cust-c-001", email: "policyholder.one@example.test" },
  { customer_id: "cust-c-002", email: "policyholder.two@example.test" },
];

const ITEMS = [
  {
    ref: "CLM-2001", customer_id: "cust-c-001", title: "Water damage, kitchen",
    status: "documents_requested", opened_at: "2026-12-02T08:00:00Z", updated_at: "2026-12-02T15:00:00Z",
    timeline: [
      { at: "2026-12-02T08:00:00Z", status: "reported" },
      { at: "2026-12-02T15:00:00Z", status: "documents_requested" },
    ],
    requested_documents: [
      { id: "doc-c-1", label: "Photos of the damage", status: "requested" },
      { id: "doc-c-2", label: "Repair estimate", status: "requested", due_at: "2026-12-20T00:00:00Z" },
    ],
    messages: [],
    // Staff-only fields a real claim carries; the portal must never show them.
    fraud_flags: ["late_notification"], reserve_amount: 4200, adjuster_notes: "check prior claims",
  },
  {
    ref: "CLM-2002", customer_id: "cust-c-002", title: "Windscreen, vehicle",
    status: "under_assessment", opened_at: "2026-12-06T08:00:00Z", updated_at: "2026-12-06T09:00:00Z",
    timeline: [
      { at: "2026-12-06T08:00:00Z", status: "reported" },
      { at: "2026-12-06T09:00:00Z", status: "under_assessment" },
    ],
    requested_documents: [], messages: [],
    reserve_amount: 350,
  },
];

export function createClaimsStub(options = {}) {
  return createMemoryProvider({
    kind: "claim",
    labels: { item: "claim", items: "claims" },
    statuses: CLAIM_STATUSES,
    customers: CUSTOMERS,
    items: ITEMS,
    ...options,
  });
}
