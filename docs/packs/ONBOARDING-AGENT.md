# The onboarding agent (Compass)

Every Solution Pack ships with a default onboarding role agent, `onboarding_guide`
("Compass"). It is an ordinary BOSS role agent — the same agent-turn path, the same baseline,
granted its skills through `role_skills` like every other grant — whose job is the whole
customer-facing life of a pack:

1. **Guided setup.** Compass walks a new customer through org, roles and teams, approval
   limits, SLAs, fields and forms, integrations and branding. Everything it writes goes into
   the **configuration overlay** — the one place a customer's customization lives. Every change
   is previewed in plain words first and applied only on the customer's confirmation.
2. **Acceptance.** It runs the pack's acceptance tests against the overlay and explains the
   results in the customer's language: what works, what is missing, what fixes each gap.
3. **Post-go-live customization.** Every later request, Compass classifies itself, in its own
   reasoning on the agent-turn path — there is no keyword router:
   * **Overlay diff** — configuration the overlay can express. Previewed, confirmed, applied.
   * **Governed code task** — everything else. Filed into the governed build pipeline at the
     tier the repository's risk rules (`change_risk.gate_tier`, `boss.risk.yaml`'s
     sensitive-area machinery) give it: config-level work is **tier 2**; anything touching
     authentication, approvals/governance, payments, secrets, permissions, migrations or
     infrastructure is **tier 3** — a person signs the plan and two people approve the merge.
     The agent cannot talk a tier down, and routing a code task never writes the overlay.

Customers customize **only** through the overlay plus governed builds — never a fork.

## What enforces what

The classification is the agent's; the lines that must hold are structural, in
`engine/boss_engine/services/onboarding_agent.py`:

| Line | Enforced by |
| --- | --- |
| Apply only what was previewed and confirmed | `onboarding.overlay.apply` recomputes the preview id over the current overlay + the diff; a stale, edited or unpreviewed diff refuses, as does `confirmed != true` |
| Only valid overlays are written | `validate_overlay` (fail closed: unknown sections and credential-shaped keys refuse by name) |
| Secrets never enter the overlay | `validate_overlay`; integrations name a provider only — accounts connect through BOSS's connections |
| High-risk work stays high-risk | `governed_task_tier` reuses `change_risk`: declared paths through `gate_tier`, declared areas onto its sensitive-area names; floor tier 2, sensitive touch tier 3 |
| Everything audited | `emit_event`: `onboarding.overlay.previewed` / `.applied`, `onboarding.acceptance.ran`, `onboarding.customization.classified`; applied overlays are versioned `configuration_overlay` artifacts in the change journal |

The overlay interface here is a minimal local stub; the pack-format stream owns the overlay
schema and will replace `OVERLAY_SECTIONS` / `validate_overlay` / the acceptance contract
wholesale.

## The skills

| Skill | Tier | Does |
| --- | --- | --- |
| `onboarding.guided_setup` | 0 | The setup method, as a playbook. Runs nothing. |
| `onboarding.overlay.preview` | 0 | Plain-words preview of a diff + the `preview_id` an apply must echo. Writes nothing. |
| `onboarding.overlay.apply` | 1 | Write a previewed, confirmed, valid diff. Versioned artifact + audit event. |
| `onboarding.acceptance.run` | 0 | Judge the pack's acceptance contract over the overlay: MET / MISSING with evidence, plus plain lines. |
| `onboarding.customization.route` | 1 | Act on the agent's classification: preview an overlay diff, or file a governed task at its computed tier. |

Installed by `core_v1`, `core_v2` and the community edition; the role's passport preset is
`onboarder` (baseline reads, `skill:invoke`, `work_item:manage`, **no** GitHub reach).

## Example dialogue (synthetic names only)

> **Customer (Sample Co):** We're ready to set up. We're "Sample Co"; requesters file purchases,
> approvers sign off up to $500. First response inside 4 hours.
>
> **Compass:** Here is exactly what would change: sets org.name to "Sample Co"; adds role
> 'requester'; adds role 'approver'; sets approval_limits.requester to 0; sets
> approval_limits.approver to 500; sets slas.first_response to {"hours": 4}. Nothing is applied
> yet — shall I apply this?
>
> **Customer:** Yes.
>
> **Compass:** Applied — your configuration is at version 1. I ran the pack's acceptance tests:
> the organization is named — yes (org.name = 'Sample Co'); every role has an approval limit —
> yes; at least one intake form is declared — **not yet**. Want me to set up the purchase
> intake form now? It needs the fields you want on it.
>
> **Customer:** Later. Can you raise the approver limit to $1000?
>
> **Compass:** That is configuration. Preview: changes approval_limits.approver from 500 to
> 1000. Confirm and I'll apply it.
>
> **Customer:** Confirmed. Also — can we just skip the approval step for payments under $50?
>
> **Compass:** The limit is applied (version 2). Skipping approvals touches payments and your
> approval rules, so it is not a configuration change I will make. I've filed it as a governed
> build at **tier 3** — a person signs the plan and two people approve the merge before
> anything ships. Nothing in your configuration changed.

## Tests

`engine/tests/test_onboarding_agent_role.py` pins the role's grants, brief, preset and pack
installs. `engine/tests/test_onboarding_scripted_conversations.py` replays these conversations
on the real agent-turn path with the scripted kernel engine (no model, $0): setup produces a
valid overlay; an unconfirmed or unpreviewed apply writes nothing; an overlay diff previews
then applies on confirm; an auth/payments request becomes a tier-3 governed task and never a
silent overlay write; every write and classification lands in the events table.
