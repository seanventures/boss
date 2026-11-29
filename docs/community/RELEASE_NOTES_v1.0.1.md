# BOSS Community 1.0.1

BOSS Community `v1.0.1` graduates from `v1.0-rc10.39` and unifies the full Principal Engineer intelligence wave, Acceptance Agent backend, Quick Lane, Kiro Crew parity, MetaTron CLI Waves C & D, Eventing M2.3, Model Routing M5, App Map, security/budget/sandbox hardening, web quarantine clearance, and the complete rebuilt **Agency Agents** core catalog (**283 specialized agents across 18 divisions + 299 governed `SKILL.md` playbooks**).

## Highlights

### Agency Agents Core Catalog (`BOSSAPP-1543`, PR #403)
- **283 governed BOSS Agent Templates** across 18 divisions (`packages/specpack/agents/agency/<division>/<id>.yaml`) rebuilt from MIT-licensed `msitarzewski/agency-agents` (`8ae61646`): Engineering (66), Specialized (59), Marketing (37), Game Development (21), GIS (13), Security (12), Design (10), Sales (9), Testing (9), Paid Media (7), Project Management (7), Academic (6), Product (6), Spatial Computing (6), Support (6), Finance (5), Healthcare (3), Research (1).
- **299 progressive-disclosure `SKILL.md` playbooks** (`packages/specpack/skills/agency/<slug>/SKILL.md`): 283 agent playbooks + 16 strategy/coordination playbooks, all passing BOSS `parse_skill_md`, `lint_instructions`, secret scanning, authority-grant checks, and the 20 KB progressive-disclosure budget.
- **End-to-end Engine, API & Console integration**:
  - `AgentStudioService.list_templates(include_library=True, division=..., source=...)`, `list_agency_divisions()`, `list_agency_skills()`, `get_agency_skill()`, `install_agency_skill()`, and `seed_template()` with idempotent guide playbook attachment (zero spend, zero jobs, receipted).
  - `GET /v1/agent-studio/templates?include_library=true`, `POST /v1/agent-studio/templates/{id}/install`, `GET /v1/agent-studio/agency-skills`, `GET /v1/agent-studio/agency-skills/{slug}`, and `POST /v1/agent-studio/agency-skills/{slug}/install`.
  - Console **From template** division filter & search across all 317 templates (34 Core BOSS + 283 Agency) and **Skills & MCP → Import → Agency library** one-click playbook installer.
  - Full `boss.agent/v1` conversion (`migration.convert_shipped_agency()`) and MIT attribution (`packages/specpack/agents/agency/NOTICE.md`).

### Principal Engineer Intelligence (`BOSSAPP-784`–`792`, PRs #381, #382)
- **Study before change (PE-A)**: `StudyRecord`, red-first reproduction gate, inverted risk tier for existing code, read-only `boss_kg` MCP server tools (`kg_callers`, `kg_blast_radius`, `kg_precedent`, `kg_why`), and PR claim-to-study verification.
- **Learned context & agent setup (PE-B)**: steers, retry notes, PR rejections/comments, and recurring findings write project learnings with evidence, auto-propose scoped standards, and load role instructions, progressive guide skills, standards, and 5 seeded org-editable PE opinions within a token budget.
- **Full-change review & relabel guard (PE-C)**, **Transitive regression protection & replay gate (PE-D)**, **Jev-first decision ladder & safe deadlines (PE-F)**, **Preview honesty (PE-K)**, **Done contracts (PE-L)**, **Clean PR & Planning (PE-Phase 2)**, and **First Mate, skill/standard experiments, MCP output budgeting & objective loops (PE-Phase 3)**.

### Security, Budget, Engine & Sandbox Hardening (`BOSSAPP-1481`–`1490`, `1502`, PRs #378–#380)
- Atomic deployment-gate consumption (`deployment_gate_uses`), rejected onboarding workflow finalization, and hidden approval fields in deploy tool schemas (`BOSSAPP-1481`).
- Atomic `secret_material.owner_scope` claims, injective secret ref keys, GHES slot `api_base` binding, and alias-key refusal (`BOSSAPP-1489`, `1490`).
- Transaction-scoped canonical advisory locks for budget admission counting unexpired reservations (`BOSSAPP-1502`).
- Run fencing + P8 replica epoch alignment, scripted-engine zero-provider-call path, per-grant proxy request/token caps (HTTP 429 `run_budget_exhausted`), and provider-only limit classification (`BOSSAPP-1482`, `1484`, `1485`, `1488`).
- Post-commit subscription-pool login deletion, org-pool relocation preferring model home, `(actor, target_pool)` sign-in isolation, and sticky BOSS-owned group-writable `run_dir` (`01770`) (`BOSSAPP-1483`, `1486`).

### Acceptance Agent, Quick Lane, Kiro Crew & Platform M2–M5 (PRs #350, #359–#366, #370, #372–#376)
- Acceptance Agent backend step/policy, merged Run Report v2, and ticket filing/sync (`BOSSAPP-1222`, `1223`, `1225`).
- Quick Lane dedicated warm queue, full context, independent validation, limits, and entry points (`BOSSAPP-795`–`799`).
- Kiro Crew P1 & P2 parity: compliance-bounded autonomy, goal-owning area agents, GitLab/Azure DevOps `RepoHost`, harness pins, zero-token jobs/monitors, prebuilt install, learned skills, and structured supervisor (`BOSSAPP-935`–`942`).
- Cleared all 13 quarantined web unit test files (`tests/known-failures/web.txt` at **0** quarantined files; `BOSSAPP-1467`).
- MetaTron CLI Waves C & D, Eventing M2.3, Model Routing M5, App Map, Failure Pre-check proposals, One Rules Book, Self-Fix gaps, and PR test evidence.

## Upgrade Notes
- Run `boss upgrade` or `remote.sh update` as usual.
- Database schema changes in `db/schema.sql` are additive and idempotent (`ensure_schema` verified twice on clean Postgres).
- Default `GET /v1/agent-studio/templates` and first-run `seed_catalog` preserve the 34-agent starter set; pass `include_library=true` to browse and install all 317 templates (Core + 283 Agency).
