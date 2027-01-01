# Solution Packs: Phase 1 scope

A **Solution Pack** is one installable, versioned bundle. It holds:
- an app starter built to the app runtime contract;
- a domain model plus synthetic seed data;
- a BOSS workflow;
- role agents plus skills and MCP grants;
- guardrails;
- integrations (connectors plus mocks);
- an ops pack;
- evidence;
- docs plus acceptance tests.

Customers customize through a **configuration overlay** (roles, limits, fields, forms, rules, branding, integrations) plus governed builds. They never fork, so upgrades keep their customizations.

The streams, one branch each, `feat/p1-<stream>`:

1. **pack-format (G1):** the manifest schema, checksum and signature, `/v1/packs` install, upgrade with a 3-way overlay merge (conflicts reported), uninstall, status, audit, authZ, and a hello-pack fixture.
2. **workflow-io (G2):** `boss-workflow.v1.json` export and import. Roles by role key, secrets by vault ref only, with a checksum.
3. **connectors (G12):**
   - the connector contract and registry, credentials by vault ref only;
   - mocks for file/SFTP, REST, core banking, sanctions/PEP, card network and insurance policy admin;
   - a seeded synthetic data generator.
4. **onboarding-agent:**
   - a role agent plus skill on the single agent-turn path;
   - guided setup that writes the overlay and runs the acceptance tests;
   - customization requests, each one either an overlay diff (preview, then confirm) or a governed build at the right risk tier.
5. **enterprise-basics:**
   - SSO (OIDC plus SAML), group→role mapping, JIT and deprovisioning;
   - audit export plus a signed evidence bundle and verifier;
   - data residency;
   - air-gapped install docs.
6. **cost-estimate (G10):**
   - low/expected/high per stage from the ledger, with a pricing fallback;
   - budget warnings and refusals;
   - a start-card display;
   - estimate-vs-actual tracking.
