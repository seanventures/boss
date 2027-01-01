# The customer status contract (`customer-status/v1`)

Customer-operations packs (card disputes, insurance claims) answer a cardholder's or
policyholder's "where is my case?" through one shared document, so the shared customer status
portal renders every pack the same way. A pack serves it; the portal reads it. It is a
**projection** for the customer: no staff names, internal notes, evidence content, approval
internals or network/provider ids.

## The request

```
GET /api/v1/status/{reference}
X-Status-Code: <the access code given to the customer at intake>
```

- The access code is shown once, at intake. The pack stores only its hash and compares it in
  constant time.
- A wrong code, a missing code and an unknown reference all answer the same
  `404 {"error": "not_found"}`, so the endpoint is no oracle for valid references.
- The code travels in a header, never the URL, so it stays out of access logs.
- The answer carries `Cache-Control: no-store`.

## The document

```json
{
  "format": "customer-status/v1",
  "pack": "customer-ops-disputes",
  "kind": "card_dispute",
  "reference": "DSP-2025-00001",
  "title": "Card payment to Ember Trading Example Ltd",
  "opened_at": "2025-04-07T09:00:00Z",
  "updated_at": "2025-04-07T09:00:00Z",
  "status": {"code": "chargeback_filed", "label": "With the card network",
             "message": "We have raised your dispute with the card network. ...",
             "closed": false},
  "outcome": null,
  "steps": [
    {"key": "received", "label": "Received", "state": "done", "at": "2025-04-07T09:00:00Z"},
    {"key": "review", "label": "Under review", "state": "done", "at": "..."},
    {"key": "network", "label": "With the card network", "state": "current", "at": "..."},
    {"key": "merchant_response", "label": "Merchant response", "state": "upcoming", "at": null},
    {"key": "resolved", "label": "Resolved", "state": "upcoming", "at": null}
  ],
  "expected_by": "2025-05-22T09:00:00Z",
  "amounts": {"disputed": {"minor": 200464, "currency": "USD"},
              "provisional_credit": {"minor": 200464, "currency": "USD", "status": "credited"}},
  "next_step": "Nothing to do now. We will tell you when the card network decides."
}
```

| Field | Rule |
| --- | --- |
| `format` | always `customer-status/v1`; a breaking change is a new version |
| `pack`, `kind` | which pack answered, and what the case is (`card_dispute`, `insurance_claim`, ...) |
| `status.code` | the pack's own state key; `label` and `message` are the customer-facing words |
| `status.closed`, `outcome` | `outcome` is set once closed: `in_your_favour`, `not_in_your_favour`, `not_eligible`, `withdrawn` |
| `steps` | ordered; `state` is `done`, `current` or `upcoming`; `at` is null for upcoming steps |
| `expected_by` | when the pack has promised a resolution (an SLA due time), or null |
| `amounts` | minor units plus ISO currency; a pack names its own amount keys (`disputed`, `provisional_credit`; a claims pack `claimed`, `paid`) |
| `next_step` | what the customer can do now, or null |

Tests: `engine/tests/packs/customer_ops_disputes/test_disputes_acceptance.py`
(`test_customer_status_shows_progress_without_internals`).
