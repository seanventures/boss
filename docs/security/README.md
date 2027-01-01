# Security review pack

For an enterprise security team reviewing a self-hosted BOSS install. Every page is based on the
code at version 1.5.5 and links the files and tests each claim rests on. Where a control is
partial or missing, the page says so, and [GAPS.md](GAPS.md) collects all of them. BOSS holds no
security certification.

| Page | Use it for |
|---|---|
| [ARCHITECTURE.md](ARCHITECTURE.md) | Components, networks, trust boundaries, identity and where state lives |
| [DATA_FLOWS.md](DATA_FLOWS.md) | What data goes where: console and API traffic, source code, model calls, secrets, egress, backups, audit export |
| [THREAT_MODEL.md](THREAT_MODEL.md) | STRIDE per component, mitigations linked to code and tests, residual risks |
| [CONTROL_MAPPING.md](CONTROL_MAPPING.md) | SOC 2 TSC and ISO/IEC 27001:2022 Annex A: control, BOSS feature, evidence, customer responsibility, status |
| [SECRETS_HANDLING.md](SECRETS_HANDLING.md) | The secrets statement: vault references, backends, resolution, redaction, and where values still exist |
| [PENTEST_CHECKLIST.md](PENTEST_CHECKLIST.md) | What to test, how, and the expected result, against BOSS's real routes and boundaries |
| [SUPPLY_CHAIN.md](SUPPLY_CHAIN.md) | SBOMs for every image and package, signed releases, and how to verify them |
| [VULNERABILITY_DISCLOSURE.md](VULNERABILITY_DISCLOSURE.md) | How to report a vulnerability and what happens next |
| [GAPS.md](GAPS.md) | Every known gap, with evidence and a compensating control |

Older material: [docs/enterprise/](../enterprise/README.md) (questionnaire answers, the generated
compliance evidence pack, support model) and [SECURITY_REVIEW_PACK.md](SECURITY_REVIEW_PACK.md)
(the earlier preview pack). Where they differ from this folder, this folder is the newer check.

Keeping it true: a change that alters a control described here updates the page, and GAPS.md,
in the same pull request.
