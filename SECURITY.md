# Security policy

BOSS governs agents that can spend money, change code and act on infrastructure, so we take security reports seriously and appreciate responsible disclosure.

## Reporting a vulnerability

Report it privately through GitHub:

1. Open the repository's **Security** tab and choose **Report a vulnerability**, or go straight to
   <https://github.com/seanventures/boss/security/advisories/new>.
2. Fill in the form. Only you and the maintainers can see the draft advisory.

Please do not open a public GitHub issue, discussion or pull request for a suspected vulnerability.

A useful report includes:

- the affected version or commit;
- the impact, and who could exploit it;
- reproduction steps that do not touch anyone else's systems;
- any mitigation you have already tried;
- whether it involves tenant boundaries, approvals, receipts, budgets, secrets or provider actions.

Leave credentials, customer data and production access details out of the report.

## Supported versions

| Version | Supported |
|---|---|
| Latest release (`v1.5.x` today) | Yes |
| `main` | Yes. Fixes land here first. |
| Older minor releases (`v1.4.x` and earlier) | No. Upgrade to the latest release. |
| Release candidates (`v1.0-rc*`) | No |

A security fix ships as a patch release on the latest minor version.

## Response targets

These are targets, not contractual guarantees. Business days are Monday to Friday, UTC.

| Step | Target |
|---|---|
| Acknowledge the report | 3 business days |
| First assessment and severity (CVSS v3.1 or v4.0) | 10 business days |
| Fix released, critical or high severity | 30 days from the assessment |
| Fix released, medium or low severity | 90 days from the assessment |
| Public advisory | When the fix is released, coordinated with the reporter |

Reports that affect spend controls, approvals or secrets are prioritized. We keep you updated on the private advisory as work proceeds. There is no bug bounty.

## Enterprise security evidence

The security review pack is in [docs/security/](docs/security/README.md): architecture, data flows, threat model, SOC 2 / ISO 27001 control mapping, pen-test checklist, secrets handling, SBOMs and signed releases (with how to verify them), and the known gaps. Architecture and data flows, the threat model, a SOC 2 / ISO 27001 controls map, questionnaire answers, the SBOM script and the full disclosure policy are in [docs/enterprise/](docs/enterprise/README.md). BOSS holds no security certification.

## Not a vulnerability?

For ordinary bugs, use the issue forms described in the [feedback process](docs/community/FEEDBACK_LOOP.md).
