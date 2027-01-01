# Enterprise security evidence pack

> **Newer pack:** [docs/security/](../security/README.md) is the current security review pack,
> re-checked against the code, with SBOMs and signed releases in CI. Where the two differ, it wins.

For security, risk and procurement teams assessing a self-hosted BOSS install. Every claim cites
the code, test or route it rests on (`file:line`, checked on `v1.0-rc10.39`), and anything BOSS
does not do is said plainly. **BOSS holds no security certification** (no SOC 2, no ISO 27001).

| Document | Use it for |
|---|---|
| [ARCHITECTURE_AND_DATA_FLOWS.md](ARCHITECTURE_AND_DATA_FLOWS.md) | Components, trust boundaries, where data lives, what leaves your network and how |
| [THREAT_MODEL.md](THREAT_MODEL.md) | STRIDE over sign-in, agent build, approval, deploy, self-fix and MCP; **residual risks** |
| [CONTROLS.md](CONTROLS.md) | Controls mapped to SOC 2 TSC and ISO 27001:2022 Annex A, with evidence and customer responsibilities |
| [QUESTIONNAIRE_CAIQ_V4.md](QUESTIONNAIRE_CAIQ_V4.md) | Pre-filled answers in CAIQ v4 domain structure, each with a reference or "Not provided" |
| [SBOM_AND_RELEASE_INTEGRITY.md](SBOM_AND_RELEASE_INTEGRITY.md) | Pinning, signing, provenance today; `scripts/sbom.sh` |
| [VULNERABILITY_DISCLOSURE.md](VULNERABILITY_DISCLOSURE.md) | How to report a vulnerability; root pointer is [SECURITY.md](../../SECURITY.md) |
| [SUPPORT_AND_SLA.md](SUPPORT_AND_SLA.md) | **Draft** support model with the decisions still open |
| [SSO.md](SSO.md) | Single sign-on (OIDC + SAML): group → role mapping, JIT provisioning and deprovisioning, the Owner break-glass |
| [AUDIT-EXPORT.md](AUDIT-EXPORT.md) | The audit trail as JSON/CSV, the signed evidence bundle and its offline verifier, the org data-residency tag |
| [AIR-GAPPED-INSTALL.md](AIR-GAPPED-INSTALL.md) | Running BOSS with no outbound internet: mirrors or an image bundle (`deploy/airgap/`), local models, what breaks |
| [Reference deployments](../deploy/README.md) | Single VM, Kubernetes (Helm chart) and air-gapped, with 8/16/32 GB sizing and what each has been validated on |

To run partner config onboarding on your own API gateway, follow
[Onboard partner configs on your own API gateway](../community/ONBOARD_PARTNER_CONFIGS.md).

The shorter pack for a guided preview is
[docs/security/SECURITY_REVIEW_PACK.md](../security/SECURITY_REVIEW_PACK.md); where the two differ,
this pack is the newer check of the code.

Keeping it true: when a change alters a control listed here, update the row and its reference in
the same pull request.
