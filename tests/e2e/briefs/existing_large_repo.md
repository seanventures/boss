---
id: existing-large-repo
title: Existing large repository tiny feature build (BOSSAPP-778)
ticket: BOSSAPP-778
budget_min: 20
profile: balanced
risk_tier: 1
engine: claude_code
auth_mode: subscription_cli
test_commands:
  - pytest -q tests/test_health_summary_banner.py
acceptance_criteria:
  - Adds a pure helper returning a structured release-gate status summary with no side effects
  - Preserves tracked symlinks and existing tests without modifying unrelated modules
  - Opens a pull request targeting the project binding non-main branch (never origin main)
  - Passes all scoped tests within the 20-minute gate budget
---

# Brief: Tiny Feature on an Existing Large Repository

## Context

This release-gate brief exercises BOSS on a **pinned snapshot of an existing large repository**
(for example BOSS's own codebase or an equivalent multi-package repository fixture) whose:

1. Project repository binding sets `default_branch` to a **non-main branch** (e.g., `rel/rc10.10-kg`),
   while the GitHub/origin default branch remains `main`.
2. Build runs inside a **second project** (distinct from the worker's default project), using a
   **Claude subscription CLI login** inside the sandboxed agent.
3. Repository tree tracks at least one **symlink** and exceeds the legacy context scan budget.
4. Second project carries a daily spend cap smaller than the per-fix budget (exercising $0
   subscription self-fix reservation) and an **armed monitor** that evaluates and fires in that
   second project.

## Task

Add a small, self-contained status helper module and unit test to the existing large repository:

- Implement a deterministic helper function `format_gate_banner(service_name: str, version: str, healthy: bool) -> dict`
  that returns `{"service": service_name, "version": version, "status": "ok" | "degraded", "summary": "..."}`.
- Add focused unit tests covering both healthy and degraded states, empty input validation, and
  deterministic JSON serialization.
- Do **not** touch unrelated modules, tracked symlinks, CI workflows, or project configuration.

## Hard Constraints

- Bounded to **<= 20 minutes** wall-clock end-to-end.
- No repository owner, organization name, or credential may appear in this brief.
- Pull request base branch MUST equal the project binding's non-main `default_branch`.
