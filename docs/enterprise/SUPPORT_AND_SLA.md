# Support and SLA — DRAFT

> **DRAFT. Nothing on this page is a commitment.** It is the shape of an enterprise support
> offer for the operator to decide. Every `<OPERATOR DECISION: …>` must be filled in, or the row
> removed, before this page is shown to a buyer. Today BOSS has community support only and no SLA
> (docs/community/FEATURES.md:188 lists "Premium support SLAs" as "✦ Enterprise"; no Enterprise offer is published).

## What exists today

| Item | Today | Evidence |
|---|---|---|
| Support channel | Public issues and the feedback process | [FEEDBACK_LOOP.md](../community/FEEDBACK_LOOP.md) |
| Security reports | Email, no guaranteed response time | [SECURITY.md](../../SECURITY.md) |
| Uptime SLA | None. BOSS is self-hosted: the customer runs and operates the host | [ARCHITECTURE_AND_DATA_FLOWS.md](ARCHITECTURE_AND_DATA_FLOWS.md) |
| Release cadence | Release candidates `v1.0-rc*`, notes per release | `docs/community/RELEASE_NOTES_v1.0-rc*.md` |
| Supported versions | `main` and the latest release | SECURITY.md |

## Why an uptime SLA is shaped differently here

BOSS runs on the customer's machine. The vendor does not operate the service, so a classic
"99.9 % availability" SLA does not apply unless the vendor also manages the host. A self-hosted
offer usually commits to **response and fix times**, **release support windows** and **upgrade
help**, not uptime. Availability is also bounded by the single-host design today (see
[THREAT_MODEL.md](THREAT_MODEL.md), residual risk R2; HA design is BOSSAPP-1524).

## Proposed tiers (operator to decide)

| | Community | `<OPERATOR DECISION: tier name, e.g. Standard>` | `<OPERATOR DECISION: tier name, e.g. Premium>` |
|---|---|---|---|
| Price | Free | `<OPERATOR DECISION>` | `<OPERATOR DECISION>` |
| Channel | Public issues | `<OPERATOR DECISION: email / portal / shared channel>` | `<OPERATOR DECISION>` |
| Hours | Best effort | `<OPERATOR DECISION: business hours + time zone>` | `<OPERATOR DECISION: 24x7 for Severity 1?>` |
| Named contact | No | `<OPERATOR DECISION>` | `<OPERATOR DECISION>` |
| Upgrade assistance | Docs only | `<OPERATOR DECISION>` | `<OPERATOR DECISION>` |
| Back-ported security fixes on a pinned release | No | `<OPERATOR DECISION: window, e.g. N months>` | `<OPERATOR DECISION>` |
| Security questionnaire help | This pack | `<OPERATOR DECISION>` | `<OPERATOR DECISION>` |

## Severity definitions (proposed wording, operator to confirm)

| Severity | Meaning |
|---|---|
| 1 — Critical | BOSS is down or unusable for all users, or a security control (approval, spend cap, sandbox, egress fence) is bypassed, with no workaround. |
| 2 — High | A major function (builds, approvals, deploys) is impaired for many users; a workaround exists or the impact is partial. |
| 3 — Normal | A function misbehaves with limited impact. |
| 4 — Low | Questions, documentation, cosmetic issues, feature requests. |

## Response and resolution targets

| Severity | First response | Update cadence | Target fix or workaround |
|---|---|---|---|
| 1 | `<OPERATOR DECISION>` | `<OPERATOR DECISION>` | `<OPERATOR DECISION>` |
| 2 | `<OPERATOR DECISION>` | `<OPERATOR DECISION>` | `<OPERATOR DECISION>` |
| 3 | `<OPERATOR DECISION>` | `<OPERATOR DECISION>` | `<OPERATOR DECISION>` |
| 4 | `<OPERATOR DECISION>` | — | Best effort |

Service credits: `<OPERATOR DECISION: none, or a credit schedule>`.

## What the customer provides

- A supported host (Linux VM with Docker; sizing in [SECURITY_REVIEW_PACK.md](../security/SECURITY_REVIEW_PACK.md) §9).
- Backups of the database and of `.env` / the master key file, kept apart (see CONTROLS.md, A.8.13).
- Diagnostics on request, with secrets left out (`boss doctor`, scripts/install/boss.sh:35).
- Access is never assumed: the vendor has no remote access to a customer install unless the
  customer grants it. `<OPERATOR DECISION: remote-session policy, if any>`

## Other decisions the operator must make

- `<OPERATOR DECISION: end-of-life policy once v1.0 ships (how many minor releases are supported)>`
- `<OPERATOR DECISION: whether a managed (vendor-hosted) offer exists; if so it needs its own SLA, data processing terms and sub-processor list>`
- `<OPERATOR DECISION: a data processing addendum for support cases where the customer shares logs>`
- `<OPERATOR DECISION: a penetration test — who performs it, how often, and whether a summary letter is shared (none has been performed; see QUESTIONNAIRE_CAIQ_V4.md, TVM)>`
- `<OPERATOR DECISION: whether to pursue a SOC 2 Type II or ISO 27001 certification for the vendor organisation (none held today)>`
