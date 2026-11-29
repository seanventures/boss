---
name: agency-strategy-phase-4-hardening
description: "Phase 4 quality and hardening playbook enforcing Reality Checker's default NEEDS WORK posture across visual, API, 10x load, security, compliance, and spec-reality audits."
---

# Phase 4 Playbook — Quality & Hardening

> **Duration**: 3-7 days | **Agents**: 8 | **Sole Gate Keeper**: Reality Checker

Final production-readiness gauntlet. `Reality Checker` defaults to **NEEDS WORK** and requires overwhelming end-to-end evidence to issue **READY** (2-3 revision cycles are normal and expected).

## Pre-Conditions

- Phase 3 Quality Gate passed and full implementation/QA evidence handed off

## Hardening Sequence

### Step 1: Parallel Evidence Collection (Days 1-2)
1. **Evidence Collector**: Full screenshot suite (Desktop 1920x1080, Tablet 768x1024, Mobile 375x667) across every view, navigation/form/modal interactions, light/dark/system themes, and 404/validation/network/empty error states.
2. **API Tester**: Complete endpoint regression (GET/POST/PUT/DELETE), authn/authz, input validation, error payloads, cross-service/DB integration, rate limiting, concurrency, malformed payloads.
3. **Performance Benchmarker**: 10x traffic load test (P50/P95/P99, throughput, error rate, CPU/mem), Core Web Vitals (`LCP < 2.5s`, `FID/INP` targets, `CLS < 0.1`), DB query/pool/index profiling, breaking point & recovery stress test.
4. **Legal Compliance Checker**: Privacy policy & consent verification, encryption at rest/transit, OWASP Top 10 security check, GDPR/CCPA/industry checks, WCAG 2.1 AA accessibility verification.

### Step 2: Analysis & Production Readiness (Days 3-4, Parallel)
5. **Test Results Analyzer**: Aggregate Quality Metrics Dashboard, severity-prioritized fix list (Critical/High/Medium/Low), readiness probability.
6. **Workflow Optimizer**: Dev-QA loop efficiency, bottlenecks, Phase 6 operational optimizations.
7. **Infrastructure Maintainer**: Production service health, autoscaling, load balancing, SSL/TLS, monitoring/alerts, tested backup/failover/DR, firewall/secrets/vulnerability cleanliness.

### Step 3: Final Judgment (Days 5-7, Sequential)
8. **Reality Checker** executes four mandatory verification steps:
   - Reality-check filesystem/build commands to verify actual implementation
   - Cross-validate all Step 1 & Step 2 QA/security/performance evidence
   - End-to-end complete user journeys across all viewports
   - Point-by-point specification compliance comparison quoting exact spec text

## Gate Verdicts & Handoffs

- **READY** -> Phase 5 Launch (carries Reality Checker, Performance, Compliance, and Infra certifications).
- **NEEDS WORK** -> Return to Phase 3 Dev-QA fix loop with itemized evidence-backed fix list; re-verify upon completion.
- **NOT READY** -> Return to Phase 1/2 (`Studio Producer` decision) for fundamental architectural rework.

## BOSS Governance & Integration

- Require explicit operator **approval** and documented risk acceptance before any release promotion or `NEEDS WORK` disposition.
- All hardening scans, load tests, and remediation PRs run under **BudgetReservations**, **ChangeSets**, and **Receipts**.
