# The claim-status API (contract `claim-status/v1`)

What the shared customer portal (stream `feat/p4-portal`) and notifications read from the
claims pack. The JSON Schema is `contracts/claim-status.v1.json`; a test validates every answer
against it.

**Credential.** Every call sends `Authorization: Bearer <CLAIMS_PORTAL_TOKEN>`, the portal's
service credential, resolved into the app's environment by BOSS. The sandbox preview defaults
it to `sandbox-portal-token` (synthetic data only). A staff session is not a portal credential,
and the portal credential opens no staff route.

**Customer verification.** The portal passes the claim number and the policy number the
customer gave it. A wrong pair answers exactly like a missing claim (404), so nothing can be
enumerated.

| Call | Answers |
| --- | --- |
| `GET /api/portal/v1/claims/{claim_number}?policy_number=` | one claim's status |
| `GET /api/portal/v1/policies/{policy_number}/claims` | every claim on a policy |
| `GET /api/portal/v1/events?after=<seq>&limit=` | the notification feed: customer-visible changes in order |
| `GET /api/portal/v1/stages` | every stage with its label and next step |
| `POST /api/portal/v1/fnol` | a customer's FNOL (same body as the staff FNOL); answers the new claim's status |
| `POST /api/portal/v1/claims/{claim_number}/documents` | multipart `policy_number`, `kind`, `file`; answers the status |

**Stages:** `received`, `assigned`, `in_review`, `awaiting_documents`, `payment_on_the_way`,
`paid`, `closed_declined`, `closed_withdrawn`.

**Never in an answer:** fraud flags or scores, a special-investigations referral (shown as
`in_review`), reserves, approvals, internal notes, staff ids, or more than the last four digits
of a payee account.

**Events** (`claim.received`, `claim.assigned`, `claim.in_review`, `claim.documents_requested`,
`claim.documents_received`, `claim.payment_sent`, `claim.payment_settled`, `claim.declined`,
`claim.withdrawn`) carry `seq`, `claim_number`, `policy_id`, `stage`, `stage_label` and a small
`detail`. Poll with the last `seq` you processed.
