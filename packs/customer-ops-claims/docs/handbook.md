# Insurance Claims Desk: handbook

The claims pack is the insurance variant of the Phase 4 customer-operations pack. It takes a
claim from first notice of loss (FNOL) to payout, declines or withdrawal. Every rule is
enforced by the app's service layer (`app/claims_app/service.py`), so a screen, an agent or a
script gets the same answer.

## The journey

1. **FNOL** (intake agent, adjuster, or the customer through the portal). The policy comes from
   the policy-admin connector, and the coverage sheet says whether the policy was in force on
   the loss date and whether the product covers the cause. Documents are checked from their own
   bytes: accepted types (`rules.allowed_document_types`), up to `rules.max_document_mb` each,
   at most `rules.max_documents_per_claim` per claim. A renamed file is refused.
2. **Triage** runs at once: the fraud rules, a severity, a queue, and two SLA timers.
3. **Assignment**: a senior adjuster or above assigns. The desk suggests the adjuster with
   enough payout authority for the amount and the lightest open workload. With
   `rules.auto_assign` on, the suggestion is applied automatically.
4. **Investigation**: contact (which stops the first-contact timer), document requests (the
   customer sees them in the portal), notes, a disposition for every fraud flag, and a reserve.
5. **Payout**: requested by one person, approved by another whose payout authority covers the
   amount, then sent through the payments connector. The rail's settlement closes the claim
   when the payout is final.
6. **Or a decision not to pay**: decline with a reason code and an explanation (senior adjuster
   or above), or withdraw on the customer's request.

## Queues and SLA timers

| Queue | When | First contact | Decision |
| --- | --- | --- | --- |
| fast_track | clean cover, no flags, amount up to `limits.fast_track_max` | 4 h | 2 days |
| standard | everything else | 24 h | 10 days |
| complex | injury, or above a senior adjuster's payout authority | 24 h | 30 days |
| siu_review | fraud rule score at or above `rules.siu_score_threshold` | 48 h | 45 days |
| coverage_review | not in force, or the cause is not covered | 24 h | 7 days |

A timer is at risk once `rules.sla_at_risk_ratio` of its window has gone, and breached after
its due time. `POST /api/sla/sweep` (the `sla-sweep` workflow, every 15 minutes) audits each
change once and returns the claims to chase.

## Fraud flags

| Rule | Weight | Fires when |
| --- | --- | --- |
| FR-EARLY-LOSS | 25 | the loss is within `rules.early_loss_days` of the policy start |
| FR-LATE-REPORT | 15 | the report is more than `rules.late_report_days` after the loss |
| FR-NEAR-LIMIT | 20 | the amount is at least `rules.near_limit_ratio` of the sum insured |
| FR-RECENT-INCREASE | 20 | the sum insured rose within `rules.endorsement_window_days` before the loss |
| FR-FREQUENCY | 15 | `rules.frequency_min_prior` other claims within `rules.frequency_window_days` |
| FR-ROUND-AMOUNT | 5 | the amount is an exact multiple of 1,000 |
| FR-DUPLICATE-DOCUMENT | 35 | an uploaded file is byte-for-byte a file on another claim |

Each flag says why in a sentence and lists the evidence it used. A flag is never a decision:
a person clears or confirms each one, and an open or confirmed flag blocks payment.

The **optional AI assessment** (`rules.ai_assessment_enabled`, plus `CLAIMS_AI_MODE`) reads the
claim's evidence as data and answers in sentences that cite it. The server keeps only
citations that resolve in the claim's evidence set, marks uncited sentences unsupported, and
stores the model and prompt hash. It is labelled "AI assessment, not a decision". Any model
behind an OpenAI-compatible endpoint works; tests use the scripted assessor.

## Authority

| Role | Reserve up to | Payout up to |
| --- | --- | --- |
| adjuster | 25,000 | 10,000 |
| senior_adjuster | 100,000 | 50,000 |
| claims_manager | 500,000 | 250,000 |
| claims_director | 5,000,000 | 2,000,000 |

Amounts are in the policy currency (`rules.currency`) and set by `limits.*`. The ladder must not
decrease upwards; the app refuses an overlay that breaks it. A reserve within your limit
applies at once; above it, it waits for a higher role. Every payout needs a second person, never
the requester. The AI's service identity holds no decision at all: every decision call from an
agent answers 403 and is audited as `auth.denied`.

## Customizing

Only through the overlay (the onboarding/customization agent writes it): roles, limits,
fields (extra FNOL questions), forms, rules, branding and integrations. See
`overlay.example.yaml`. Changes to the app's code are governed builds and high risk
(`boss.risk.yaml`).

## Running it

`app/boss.preview.command` starts the app on `$PORT`. With `DATABASE_URL` it migrates
(`app/db/*.sql`) and seeds synthetic staff and claims through the real service; without one it
runs in memory. The sandbox runs on the synthetic book's business date (shown in the header).
In the sandbox, sign-in is a staff picker; elsewhere it belongs to the SSO in front of the app
(`CLAIMS_SESSION_SECRET` signs sessions, `CLAIMS_DEMO_LOGIN=0`).
