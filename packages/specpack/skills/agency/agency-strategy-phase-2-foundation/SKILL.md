---
name: agency-strategy-phase-2-foundation
description: "Phase 2 foundation and scaffolding playbook running parallel Infrastructure and Application tracks to deliver CI/CD, DB migrations, API scaffold, design tokens, and monitoring."
---

# Phase 2 Playbook — Foundation & Scaffolding

> **Duration**: 3-5 days | **Agents**: 6 | **Gate Keepers**: DevOps Automator + Evidence Collector (dual sign-off)

Stand up the technical and operational skeleton—CI/CD, cloud monitoring, git/process templates, frontend shell, DB schema, API auth scaffold, and theme tokens—before feature sprints start.

## Pre-Conditions

- Phase 1 Quality Gate passed (Architecture Package approved)
- All Phase 1 architecture and design specs finalized

## Parallel Workstreams

### Workstream A: Infrastructure (Days 1-3)
1. **DevOps Automator (3 days)**: CI/CD pipeline (security scan, automated tests, build/containerization, blue-green/canary deploy, automated rollback), IaC templates (dev/staging/prod), secrets & env parity.
2. **Infrastructure Maintainer (3 days)**: Cloud compute/storage/network provisioning, autoscaling, load balancing, metrics/dashboards (Prometheus/Grafana or DataDog), centralized logging & critical alerts, firewall/TLS/access hardening.
3. **Studio Operations (2 days)**: Git branch/PR/merge policy, team communication routing, PR/issue/decision-log templates, project board and sprint tracking setup.

### Workstream B: Application Foundation (Days 1-4)
4. **Frontend Developer (3 days)**: Framework/TypeScript/build/test scaffolding, base component library (`Button`, `Input`, `Card`, `Layout`), theme integration, routing, app shell, error boundaries, loading states.
5. **Backend Architect (4 days)**: Database migrations/indexes/dev seed data/connection pooling, API framework & middleware stack (auth, validation, error standardization, CORS, health checks), JWT/session & RBAC scaffold, OpenAPI spec.
6. **UX Architect (2 days)**: CSS custom properties, semantic palette, responsive grid/flexbox utilities, light/dark/system theme toggle implementation.

## Verification Checkpoint (Days 4-5)

`Evidence Collector` verifies with concrete artifacts:
1. CI/CD pipeline execution logs
2. Desktop & mobile app skeleton screenshots
3. Light/dark theme toggle before/after screenshots
4. Live `/health` curl response
5. Database migration status
6. Active monitoring dashboard screenshots
7. Base component library demo render

## Gate Decision & Handoff to Phase 3

Dual sign-off (`PASS` / `FAIL`) transfers dev/staging URLs, CI/CD, design tokens, API/DB scaffold, and the Sprint Prioritizer backlog to Feature Build developers and Agents Orchestrator.

## BOSS Governance & Integration

- Infrastructure provisioning, CI/CD workflows, and database migrations must execute via governed **ChangeSets**, **BudgetReservations** (for cloud resources), operator **approval**, and deduplicated **ResourceReceipts**.
- Never declare Phase 2 complete without attached logs, curl outputs, and viewport screenshots.
