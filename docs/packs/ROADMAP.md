# Solution Packs: technical roadmap

This is the backlog the build agents work through **in order**. A phase starts once the previous phase's PRs are merged. Each phase ends with its exit check passing in CI on a clean install, using the scripted engine.

**Every phase follows these rules:**
- Synthetic data only, from a generator per pack, with data classes (PII, confidential) tagged.
- Pack changes that touch auth, approvals or payments stay high-risk. Configuration overlays are risk tier 2.
- Every pack ships a scripted (zero-spend) nightly e2e on a clean install, plus a reviewer walk at 375, 768 and 1280 px.
- Pack apps are built **through BOSS** (the pack workflow run by BOSS agents) wherever a BOSS install with a connected model is available. Framework pieces may be written directly.
- Customer customization always goes through the onboarding/customization agent.

## Phase 1: Pack framework and onboarding agent

The streams: pack-format, workflow-io, connectors plus mocks, onboarding-agent, enterprise-basics, cost-estimate. See `PHASE1-SCOPE.md`.

**Exit:** a hello pack installs on a clean BOSS, the onboarding agent customizes it in one conversation, the acceptance tests pass, an upgrade keeps the customization, and CI runs all of this.

## Phase 2: Pack 1, Case Management (AML, fraud, KYC)

- **Alerts:** ingest from file, SFTP or REST, then dedupe and score.
- **Queues:** by type and risk, with assignment, SLA timers and breach alerts.
- **Case workspace:** customer and counterparty profile, transactions timeline, linked-entities graph, notes and attachments, and sanctions/adverse-media screening (mock). An AI investigator assistant drafts a narrative with cited sources; a human always decides.
- **Decisions:** maker-checker, then escalate, close as false positive, or file a SAR/STR from a generated draft. Approval limits by role.
- **Evidence:** every action audited; a case evidence pack (PDF plus JSON); retention rules; a control mapping (monitoring, investigation timeliness, four-eyes, record keeping).
- **Management:** a dashboard (volumes, aging, SLA, outcomes) and QA sampling.
- **Ops:** Vigil tasks for alert-volume anomaly and SLA breach risk.

**Exit:** install the pack, and the onboarding agent configures queues, roles and limits. A synthetic alert then goes to a case, a decision and an evidence pack, and the auditor export is complete.

## Phase 3: Pack 2, Regulatory change to controls

- **Rulebook ingestion** (PDF, HTML) into an obligation register in the knowledge graph.
- **Mapping:** obligations to the control library, and controls to the systems and code that implement them (the code knowledge graph).
- **Gap analysis:** a new or changed rule shows which controls are missing or impacted.
- **Remediation:** each gap becomes a governed BOSS build, with its evidence linked back to the obligation.
- **Attestation:** control owners attest periodically, and overdue attestations escalate.
- **Report:** obligation → control → evidence → attestation, exportable.

**Exit:** a synthetic rule change produces a gap list, one gap is remediated through a BOSS build, and the chain from requirement to code to approval to attestation is shown end to end.

## Phase 4: Pack 3, Customer operations

- **Banking, disputes and chargebacks:** intake, card-network reason codes and deadlines, evidence, representment, provisional credit, approval limits, payments through sandbox connectors.
- **Insurance, claims:** first notice of loss (FNOL) with documents, triage and fraud flags, adjuster assignment, reserve and payout approval limits.
- **Shared:** a customer status portal, notifications, SLA tracking and an audit trail.

**Exit:** both variants install and get customized by the onboarding agent, with an end-to-end journey for each.

## Phase 5: Vigil ops companion for every pack

- Every pack ships SLOs, metrics, dashboards, alert rules and Vigil anomaly tasks.
- **The loop:** detect, then root cause, propose a fix, a governed BOSS build, deploy and verify.

**Exit:** on one pack app, an injected fault is detected, fixed through a BOSS build and verified, automatically.

## Phase 6: Enterprise readiness

- **Security pack:** architecture, data flows, threat model, a SOC 2 / ISO 27001-style control mapping, an SBOM, signed releases for the whole product, and a pen-test checklist.
- **Reference deployments:** single VM, Kubernetes, air-gapped, each with sizing guidance.
- Per pack, an "install to first case in 1 hour" guide.

**Exit:** each reference deployment installs from its docs on a clean machine in CI or the cloud, and passes the pack acceptance tests.
