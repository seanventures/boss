# Card Disputes and Chargebacks: handbook

The banking variant of the customer-operations pack. A cardholder (or a service rep for them)
disputes a card payment; an analyst collects evidence and files a chargeback with the card
network; the merchant may answer with a representment; the network decides. Provisional
credit, refunds and reversals move only after a person approves them, within their role's
limit, through the payments connector. All data here is synthetic.

## Quick start

```sh
cd packs/customer-ops-disputes/app
DATABASE_URL=postgresql://... PORT=8000 sh boss.preview.command   # no DATABASE_URL: refuses to start
```

Open `http://127.0.0.1:8000/`. In the sandbox (the built-in mock connectors) the top bar has a
sign-in switcher with one user per role and a list of synthetic cardholders, and the app seeds
twelve disputes across every stage. The business clock starts on 2025-04-07 (the synthetic
world's date); the admin moves it forward to walk deadlines and SLA breaches.

## Screens

| Screen | Who | What |
| --- | --- | --- |
| Queue | staff | Open work sorted by SLA (breached, at risk, on track), filters by state, SLA and "mine"; tiles for open, at risk, breached and waiting for approval |
| Dispute workspace | staff, the cardholder (own only) | The payment, reason, evidence (hashed), notes, the next step, every SLA clock, and the money: provisional credit and each approval |
| Representment | staff | The network's status and deadline, the merchant's representment, the network decision |
| Approvals | approvers | Pending payments with the required role; Approve and Reject are enabled only when you may decide, and say why not otherwise |
| New dispute | reps, cardholders | Pick the cardholder and the card payment (too-old and already-disputed payments are marked), the reason code, a description, the overlay's extra fields |
| Audit | staff | Every event, and whether the hash chain verifies |

## The rules

- **States:** `submitted → in_review → chargeback_filed → represented → closed_won | closed_lost`,
  plus `rejected` and `withdrawn`. A move that is not allowed answers 409 with the allowed moves.
- **Decisions are people's.** Filing, rejecting, the network decision, proposing and approving
  payments are refused for an agent identity (the AI assistant reads and writes notes only).
- **Deadlines** come from the card network connector: the chargeback window per reason code
  (intake past it is refused), and the merchant's representment deadline from the filing.
- **Money.** Intake proposes a provisional credit (if `rules.offer_provisional_credit` and the
  amount is under `limits.max_provisional_credit_usd`). A closed dispute proposes what follows:
  won, the credit becomes final (or a refund is proposed if none was paid); lost, rejected or
  withdrawn, the credit's reversal is proposed. Every proposal waits for a checker.
- **Approval limits** are the overlay's `limits.approval_limit_<role>_usd`, in USD through
  `limits.fx_to_usd`. The required role is the lowest whose limit covers the amount; the maker
  never approves their own; an amount above every limit is refused.
- **SLA clocks:** acknowledge, provisional credit (business days), file by the network
  window, the merchant's window, resolution. Each is met, on track, at risk, breached or n/a.
- **Audit:** every write is one append-only, hash-chained event (`GET /api/v1/audit/verify`).

## Customizing (through the onboarding agent only)

Everything a bank may change is the overlay (`boss-pack.yaml` › `overlay_schema`;
`overlay.example.yaml` is a worked one): role names and SSO group mapping, approval limits,
FX rates, extra intake fields, the reason codes offered to cardholders, SLA hours and days,
branding, and which connectors serve the card network, payments and core banking. The app
refuses to start on an overlay the pack does not allow, naming each bad key.

Anything else is a governed BOSS build. A build that touches `app/disputes_app/payments/`,
`auth/`, `approvals/`, `domain.py` or `app/migrations/` is tier 3 (`boss.risk.yaml`).

## Admin

- **Runtime contract:** one public port (`$PORT`), Postgres from `DATABASE_URL` (migrations
  apply at start), `/healthz` and `/readyz` (checks the database).
- **Sign-in:** with real connectors the app refuses to start unless
  `DISPUTES_TRUSTED_PROXY=1`: the proxy in front of it signs people in and sets
  `X-Disputes-User`. Roles always come from the app's directory, never from the request.
- **Seeding:** `DISPUTES_SEED=0` starts the sandbox empty; `DISPUTES_SEED_COUNT` sets how many
  disputes; `python -m disputes_app.synthetic` seeds on demand.
- **Connectors:** the framework's pack connectors (`docs/packs/CONNECTORS.md`):
  `mock_card_network`, `mock_payments_sandbox`, `mock_core_banking`. A restarted mock is
  replayed from the app's own record, so the sandbox survives restarts.

## The customer status API

`GET /api/v1/status/{reference}` with the header `X-Status-Code: <access code>` answers the
`customer-status/v1` document the shared customer status portal renders
(`docs/packs/CUSTOMER-STATUS.md`). The access code is shown once, at intake.

## Acceptance tests

`engine/tests/packs/customer_ops_disputes/test_disputes_acceptance.py` holds one given/when/then
test per `acceptance_tests` id in the manifest (a guard fails if one is missing).
