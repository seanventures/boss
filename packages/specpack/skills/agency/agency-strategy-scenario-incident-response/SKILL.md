---
name: agency-strategy-scenario-incident-response
description: "NEXUS-Micro production incident response runbook covering P0-P3 severity classification, response teams, 5-step detect-to-postmortem sequence, comms templates, and escalation SLAs."
---

# Runbook: Incident Response

> **Mode**: NEXUS-Micro | **Duration**: Minutes to hours | **Agents**: 3-8

Structured production incident handling from detection and triage through mitigation, verification, and blameless 48-hour post-mortem.

## Severity Classification & Response Teams

| Level | Definition | Response SLA | Team |
|---|---|---|---|
| **P0 — Critical** | Service down, data loss, security breach | Immediate (all hands) | `Infrastructure Maintainer` (IC), `DevOps Automator`, `Backend Architect`, `Frontend Developer`, `Support Responder`, `Executive Summary Generator` |
| **P1 — High** | Major feature broken, 50%+ errors, 10x latency | `< 1 hour` | `Infrastructure Maintainer` (IC), `DevOps Automator`, Developer, `Support Responder` |
| **P2 — Medium** | Minor feature broken, workaround exists | `< 4 hours` | Developer + `Evidence Collector` |
| **P3 — Low** | Cosmetic / minor UI glitch | Next sprint | `Sprint Prioritizer` backlog |

## Five-Step Response Sequence

1. **Detection & Triage (0-5 min)**: `Infrastructure Maintainer` acknowledges alert, scopes affected users/services/data risk, classifies `P0-P3`, activates response team, opens incident thread.
2. **Parallel Investigation (5-30 min)**: `Infrastructure Maintainer` (CPU/mem/disk/logs/recent deploys/dependencies), `Backend Architect` (DB health, API error rates, service comms — P0/P1), `DevOps Automator` (deploy history, CI/CD, rollback readiness).
3. **Mitigation Decision Tree (15-60 min)**:
   - *Recent deploy*: `DevOps Automator` executes rollback -> Infra + `Evidence Collector` confirm recovery.
   - *Infra failure*: `Infrastructure Maintainer` scales/restarts/fails over with DevOps support.
   - *Code bug*: Developer crafts hotfix -> `Evidence Collector` verifies -> `DevOps Automator` deploys -> Infra monitors.
   - *External dependency*: Activate fallback/cache -> `Support Responder` notifies users.
   - *Continuous comms*: `Support Responder` updates status page every 15 minutes; `Executive Summary Generator` briefs leadership on P0.
4. **Resolution Verification**: `Evidence Collector` captures working-state proof; `API Tester` runs affected endpoint regression; `Infrastructure Maintainer` monitors metrics for 30 minutes post-fix before declaring resolved.
5. **Post-Mortem (Within 48 hours)**: `Workflow Optimizer` leads timeline reconstruction, 5-Whys root cause analysis, user/revenue/data impact, monitoring/test/process prevention measures, and owner/deadline tasks fed to `Sprint Prioritizer`.

## Communication Templates & Escalation Matrix

- **Status Page**: `[TIMESTAMP] — [SERVICE] | Status: Investigating/Identified/Monitoring/Resolved | Impact | Current action | Next update`.
- **P0 Executive Brief**: `SITUATION | CAUSE | ACTION + ETA | IMPACT | NEXT UPDATE`.
- **Escalations**: P0 > 30m -> `Studio Producer`; P1 > 2h -> `Project Shepherd`; Suspected data breach / user data impact -> `Legal Compliance Checker` (GDPR/CCPA assessment) + `Executive Summary Generator`; Revenue impact -> `Finance Tracker` + `Studio Producer`.

## BOSS Governance & Integration

- Production rollbacks, hotfix deployments, status-page publications, and regulatory breach notifications require BOSS **ChangeSets**, emergency/operator **approval workflows**, and deduplicated **Receipts**.
- Preserve immutable incident timelines, logs, and root-cause evidence for auditability.
