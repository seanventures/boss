# Maintainer Guide: Release Gates

This document covers the BOSS release gates that maintainers run before tagging a release, with
focus on the **Large-Repo Release Gate (`BOSSAPP-778`)** and the **Daily Golden Journeys Gate
(`BOSSAPP-1284`)**. For the full test tier matrix, see [TEST_TIERS.md](../operations/TEST_TIERS.md).

## Release Gate Tiers

| Gate command | Purpose | Target runtime |
|---|---|---|
| `scripts/e2e-gate.sh plumbing` | Tier A post-agent plumbing on known-good fixtures (no model) | ≤ 5 min |
| `scripts/e2e-gate.sh engines` | Tier A governed build pipeline on scripted conformance engine | ≤ 10 min |
| `scripts/e2e-gate.sh journeys` | Tier A Golden Journeys runner (`J1–J9` scripted subset) with Acceptance Agent verdict verification | ≤ 5 min |
| `scripts/e2e-gate.sh agent` | Tier B single real model-driven greenfield build | ≤ 25 min |
| `scripts/e2e-gate.sh large-repo` | **BOSSAPP-778**: tiny feature build on an existing large repo (non-main branch, second project, subscription CLI login) | ≤ 20 min |

## The version is the release

`VERSION` at the root is the one source of truth. Before tagging `vX.Y.Z`: `python3 scripts/version_stamps.py set X.Y.Z`, write `docs/community/RELEASE_NOTES_vX.Y.Z.md`, commit, merge, then `scripts/release-tag.sh vX.Y.Z --push`. The script refuses a tag that is not `v` + `VERSION` or a tree with a stale stamp, and `.github/workflows/release-version-guard.yml` fails on such a tag push (Metatron publishes nothing to it). v1.5.0 through v1.5.5 were tagged with every stamp at 1.4.0; see the CHANGELOG.

## Existing Large-Repo Release Gate (`BOSSAPP-778`)

### Why this gate exists

Greenfield scaffold builds missed a class of regressions that only appear on existing large
repositories (such as BOSS's own codebase in a secondary project):

- Project bindings with a **non-main** `default_branch` (while origin's default is `main`) were
  shadowed by `"main"`, causing builds to clone stale commits and open PRs against `main`.
- **Tracked symlinks** and large source trees exceeding the legacy context read budget aborted
  context packing before the agent stage ran.
- Large-repo **design stages** timed out under the 420 s review cap (`code_agent_design_timeout_seconds`
  must be ≥ 1200 s).
- **Self-fix reservations** on subscription engines held the full per-fix dollar budget against a
  smaller project daily cap instead of reserving `$0` for subscription-included capacity.
- **Armed monitors** in a second (non-default) project had to be proven to evaluate and fire
  independently of the worker's default project.
- **Claude subscription CLI login** had to remain valid inside the sandboxed build agent for a
  non-default project.

### Running the gate

```bash
# Deterministic local contract verification (no external paid APIs):
scripts/e2e-gate.sh large-repo --self-check --out /tmp/large-repo-gate.json

# Against a live local install (second project, non-main binding branch, <= 20 min budget):
scripts/e2e-gate.sh large-repo \
  --project boss-platform \
  --default-project boss-dogfood \
  --binding-branch rel/rc10.10-kg \
  --budget-min 20
```

### Brief & Implementation

- **Brief:** `tests/e2e/briefs/existing_large_repo.md` (bounded ≤ 20 min tiny feature, zero
  hardcoded owners or credentials).
- **Runner:** `scripts/e2e_gate_large_repo.py` (invoked by `scripts/e2e-gate.sh large-repo`).
- **Contract tests:** `scripts/tests/test_large_repo_release_gate_778.py`.

### Scripted Assertions (PASS/FAIL Table)

The gate outputs the same `check / bug / result / secs / detail` PASS/FAIL table as
`scripts/e2e-gate.sh` and exits `1` on any failed check:

1. **Non-main binding branch (resolved + PR base):** `binding_branch != origin_default` (`main`),
   `code_task.base_branch_resolved.base_branch == binding_branch`, `source != fallback_main`,
   and PR `baseRefName == binding_branch`.
2. **Second project + Claude subscription CLI login:** `project_id != default_project_id`,
   Claude subscription CLI login state is active/non-expired, and `sandbox_logged_in == true`.
3. **Tracked symlink + over-budget context pack:** repository tracks at least one symlink and
   exceeds the context scan budget; BOSS's `code_agent.build_repo_context` walks the tree without
   refusing the symlink and packs cleanly within `max_bytes`.
4. **Design-stage timeout budget:** `code_agent_design_timeout_seconds >= 1200`, strictly above
   `code_agent_review_timeout_seconds`, and no design-stage timeout occurred.
5. **Self-fix reservation under smaller daily cap:** `daily_cap_usd < per_fix_budget_usd` on a
   subscription engine (`included_in_subscription == true`) reserves `$0` (`status == "reserved"`,
   `amount_usd_micros == 0`).
6. **Armed monitor fires in second project:** at least one enabled monitor exists in the second
   project and fires an alert scoped to that second project.
7. **Bounded ≤ 20 min tiny feature build + PR:** `elapsed_min <= budget_min <= 20`, build
   `status == "completed"`, `pull_request_url` present, and no checks-failing ship event.

## Daily Golden Journeys & Executive Factory Scorecard (`BOSSAPP-1284`)

- **Core registry (J1–J9):** `engine/boss_engine/services/golden_journeys/defs/J1.json`..`J9.json`
  and `definitions.CORE_JOURNEY_IDS` / `definitions.journey_registry()`.
- **Strict Acceptance Agent gating:** a journey is `green` **only** when BOSS's Acceptance Agent
  verdict returns `verdict == "met"` with every acceptance item individually `met`
  (`runner.acceptance_verdict_is_green`).
- **Daily schedule & Plane reporting:** armed via `POST /v1/golden-journeys/schedule` (BOSS's own
  schedule wake, zero model turns); daily summary posts through `PlaneClient` via
  `plane_reporter.report_daily_summary` with deterministic `dedupe_key`.
- **Executive Factory Scorecard:** `GET /v1/golden-journeys/scorecard` (and embedded in
  `GET /v1/golden-journeys`) surfaces first-pass PR merge rate, median time-to-PR, acceptance pass
  rate, J1–J9 streak/pass rate, and real cost per merged PR by model tier and engine.
