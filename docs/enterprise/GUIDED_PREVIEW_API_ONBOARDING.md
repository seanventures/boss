# Guided Preview Plan & Operator Onboarding Guide — Northgate API Gateway

**Program:** Guided Preview for 10–20 Developers  
**Reference Gateway:** **Northgate API Gateway** (neutral reference gateway; no customer-specific branding in product code, packs, or UI)  
**Related Specs:** [PREVIEW_PLAN.md](../preview/PREVIEW_PLAN.md) · [PILOT_CHECKLIST.md](../preview/PILOT_CHECKLIST.md) · [API_GATEWAY_ONBOARDING.md](../design/API_GATEWAY_ONBOARDING.md) · [ONBOARDING.md](../preview/ONBOARDING.md)

> **What runs today.** Partner onboarding runs as the **Onboard a config file** workflow. It reads
> the checker, ruleset and contract tests from the gateway repository's own `.boss/` files. To set
> it up on your own gateway, follow
> [Onboard partner configs on your own API gateway](../community/ONBOARD_PARTNER_CONFIGS.md).
> The `packages/specpack/packs/api_gateway_onboarding/` directory below is reference material:
> BOSS's pack loader does not load it, and the workflow does not use it or
> `services/api_gateway_onboarding.py`.

---

## 1. Scope & Reference Material

This guided preview equips a 10–20 developer platform cohort to automate partner tenant onboarding for the **Northgate API Gateway** through BOSS's governed workflow engine.

What the **Onboard a config file** workflow uses:

| What | Path | Role |
|---|---|---|
| Workflow | `engine/boss_engine/services/workflow_catalogue.py` (`onboard_config_file`) | Fix, review, checks, merge, staging, contract tests, Acceptance, production |
| Checker declaration | `.boss/validators.yaml` in the gateway repository | Which checker runs on which files |
| Ruleset | `.boss/rulesets/<name>.yaml` in the gateway repository | Severity and who may fix each finding |
| Contract tests | `.boss/contract_tests.yaml` in the gateway repository | What staging must answer |
| Northgate sample | `tests/e2e/fixtures/northgate-gateway/` | The three files filled in, with partner files |

An older workflow spec, `packages/specpack/workflows/api_gateway_onboarding.yaml` (**Northgate API Gateway Onboarding**), is retired (`retired: true`). A new project does not get it. In a project that has it, BOSS takes it out of **Workflows** and renames its key `api_gateway_onboarding__retired`; its past runs are kept and still open. Use **Onboard a config file**. The Library's **API gateway onboarding** template, an editable copy of **Onboard a config file**, takes over the freed key `api_gateway_onboarding`.

Reference material, **not loaded by BOSS's pack loader** (`specpack.list_available_packs` reads only `packs/*.yaml`) and not used by the workflow:

| Artifact | Path | Role |
|---|---|---|
| Pack manifest | `packages/specpack/packs/api_gateway_onboarding/pack.yaml` | Declares pack metadata and governance invariants |
| 20-rule API guideline book | `packages/specpack/packs/api_gateway_onboarding/rules/api-guidelines.yaml` | Non-engineer-readable security, format, API-design, and governance rules (`NG-001`–`NG-020`) |
| Strict tenant JSON Schema | `packages/specpack/packs/api_gateway_onboarding/schemas/tenant-config.schema.json` | Draft 2020-12 strict schema (`additionalProperties: false`) for `tenants/<tenant>.yaml` |
| Onboarding & readiness engine | `engine/boss_engine/services/api_gateway_onboarding.py` | Validator, idempotent auto-fixer, staging/prod pipeline, and readiness evaluator |
| Demo partner fixtures | `examples/api-gateway-onboarding/` | Neutral Northgate + Lumen Pay sample repository and reset script |

**In scope:** tenant YAML validation (`NG-001`–`NG-020`), minimal idempotent fix PRs, governed staging `config_dir` deployment, contract + JWKS fail-closed + PII redaction verification, automatic staging rollback on check failure, two-person production promotion with `bundle_sha256` byte identity, and canonical deduplicated receipts.

**Out of scope:** production customer traffic before readiness sign-off, unreviewed plaintext secrets, microVM execution claims (`BOSS_MICROVM_CLAIMS_FROZEN=true`), and air-gapped installs.

---

## 2. Prerequisites (Operator Setup)

Complete once before inviting the 10–20 developer cohort:

1. **Identity & Access (Okta SSO + SCIM)**
   - Provision preview developers via Okta group mapping ([OKTA_GROUPS_TO_ROLES.md](../operations/OKTA_GROUPS_TO_ROLES.md)).
   - Ensure production approvers hold `decision:approve` on a human session — agents and API keys are always refused for production promotion.
2. **GitHub / GHES Repository Binding**
   - Connect the tenant repository with a fine-grained token ([CONNECT_GITHUB.md](../community/CONNECT_GITHUB.md)) and configure intake matching `tenants/*.yaml` (or `config/tenants/*.yaml`).
3. **Model Keys & Secrets Vault**
   - Connect team-owned model credentials under **Setup › Models** ([MODEL_CONNECTIONS.md](../community/MODEL_CONNECTIONS.md)).
   - Verify `BOSS_KMS_MASTER_KEY` is configured in `.env` so tenant vault references (`secret://northgate/tenants/<tenant>/...`) remain encrypted at rest and never appear in logs or PR diffs.
4. **Northgate `config_dir` Targets**
   - Configure `BOSS_CONFIG_DEPLOY_ROOTS` (and `BOSS_CONFIG_RELOAD_URLS` / `BOSS_CONFIG_RELOAD_COMMANDS` if non-loopback).
   - Register two `config_dir` targets for `Northgate API Gateway` in **Infra › Fleet › + Add › App target › Config folder**, or with `boss targets add config`:
     - `staging` (environment policy `requires_approval=false` optional once merge is reviewed)
     - `production` (always requires two people who did not request the run; cannot be bypassed by policy or agent)

---

## 3. Readiness Bar (`J1`–`J9` + Bug Trend)

The guided preview opens **only** when `evaluate_guided_preview_readiness(...)` returns `verdict == "ready"`:

1. **5-Consecutive-Day All-Green Streak on Golden Journeys `J1`–`J9`**
   - Every core journey (`J1` Node/React PR, `J2` Go/GHES, `J3` Java/Spring Maven, `J4` multi-repo, `J5` failure/retry/recovery, `J6` approval/staging/promote, `J7` Okta group-to-role, `J8` API gateway onboarding, `J9` alert/runbook remediation) must be green for **5 consecutive calendar days** across all counted hosts using real-engine install runs judged green by BOSS's Acceptance Agent.
   - Any missing, pending, or red journey resets the streak to `0` (`engine/boss_engine/services/golden_journeys/results.py`).
2. **Non-Regressing Bug Trend per Real Run**
   - `evaluate_guided_preview_readiness` compares the earlier half vs. recent half of real-run bug rates. If bugs per real run are trending upward (`direction == "regressing"`), readiness is **blocked** with blocker code `bug_trend_regressing` even if the 5-day streak is met.
3. **Cohort & Security Gates**
   - Target cohort size between **10 and 20 developers**.
   - [Pilot checklist](../preview/PILOT_CHECKLIST.md) verified on the preview install.
   - [Security review pack](../security/SECURITY_REVIEW_PACK.md) approved by security reviewers.
   - Release test gates passing ([TEST_TIERS.md](../operations/TEST_TIERS.md)).

### Running the Readiness Check

```python
from boss_engine.services.api_gateway_onboarding import evaluate_guided_preview_readiness

report = evaluate_guided_preview_readiness(
    journey_rows,          # real-engine J1-J9 rows from golden_journey_results
    bug_runs=bug_runs,     # real run defect counts over the preview soak window
    hosts=["laptop", "boss-1"],
    cohort_size=15,
)
assert report["verdict"] == "ready", report["blockers"]
```

---

## 4. Production Flow

Every tenant onboarding PR follows a deterministic, auditable path with **one** production card, approved by **two different people**, neither of them the requester:

```
GitHub push/PR (tenants/<tenant>.yaml)
   │
   ├─► Event deduplication (repository + target_path + commit_sha)
   │      └─ Duplicate webhook/poll delivery → 0 duplicate deploys
   │
   ├─► Local validation (20 rules NG-001..NG-020 + strict JSON Schema)
   │      └─ Invalid → PR rejection comment (rule, line, why, fix)
   │                 + minimal idempotent autofix PR + canonical Receipt
   │
   └─► Valid config
          ├─► BudgetReservation + Staging ChangeSet (atomic write + reload + /readyz)
          ├─► Staging Verification Suite:
          │      1. Route contract checks (auth 200, unauth 401, rate limits)
          │      2. JWKS fail-closed probe (simulated JWKS outage → 503/401, never 200)
          │      3. PII redaction probe (log_raw_pii=false, declared pii_fields redacted)
          │      └─ Any failure → automatic staging rollback ChangeSet + Receipt
          │
          └─► One Production Approval Card (1 Decision, 1 ChangeSet)
                 └─ Two people approve → byte-identical bundle_sha256 promoted
                                        → canonical Production Receipt (dedupe_key)
                                        → audit event trail complete (0 pending cards)
```

### Non-Negotiable Governance Invariants

- **Never double-ask:** Production creates exactly one `ChangeSet` and one pending approval card. Once two different people approve that card, the exact staging `bundle_sha256` is promoted without a second card.
- **Idempotent receipts:** Every rejection, staging deploy, staging rollback, and production promotion records a canonical `Receipt` keyed by a deterministic `dedupe_key`. Replaying the same GitHub event or approval produces **0 duplicate deploys**.
- **Human-only production authority:** Agents (`agent:*`), bots, and non-human API keys are rejected when attempting to approve production promotions.
- **Human-reserved security rules:** Plaintext secrets (`NG-006`) and sensitive paths like `/admin` or `/internal` (`NG-008`) are never silently fabricated or deleted by auto-fix — they remain explicitly open for human remediation.

---

## 5. Day-1 Operator & Developer Runbook

1. **Validate a tenant file locally before opening a PR:** run the repository's own checker, the one `.boss/validators.yaml` names (for Northgate, `go run ./cmd/gwlint validate <file> --json`). The snippet below runs the reference rules only; the workflow does not use it.
   ```python
   from pathlib import Path
   from boss_engine.services.api_gateway_onboarding import validate_tenant_config, autofix_tenant_config

   yaml_text = Path("tenants/lumen-pay.yaml").read_text()
   result = validate_tenant_config(yaml_text, path="tenants/lumen-pay.yaml")
   if not result["valid"]:
       print(result["report_markdown"])
       fix = autofix_tenant_config(yaml_text, path="tenants/lumen-pay.yaml")
       print(fix["diff"])
   ```
2. **Open a PR touching `tenants/<tenant>.yaml`:** BOSS validates the file automatically. If mechanical issues exist (missing auth, HTTP upstream, JWKS fail-open, raw PII logging, missing rate limit), review and merge BOSS's minimal fix PR.
3. **Monitor staging & checks:** Once merged, verify staging deployment and the three verification suites (contract, JWKS fail-closed, PII redaction) show green on the run page.
4. **Approve production:** Open **Approvals**, verify the `bundle_sha256` matches staging, and approve the production card. A second person approves it too; the requester cannot. Confirm the production receipt and audit event appear under **Receipts** and **Activity**.

---

## 6. Troubleshooting

| Symptom | Rule / Blocker | Resolution |
|---|---|---|
| Config rejected for missing auth | `auth-policy-required` (`NG-001`) | Add `auth` (`jwt`, `oauth2`, `mtls`, or `api_key_ref`) or accept BOSS's autofix PR and set your team's real issuer/JWKS URL. |
| Config rejected for plaintext upstream | `upstream-https-required` (`NG-002`) | Switch upstream `url` from `http://` to `https://` and ensure `tls.min_version` is `"1.2"` or `"1.3"` (`NG-009`). |
| JWKS fail-open detected | `jwks-fail-closed-required` (`NG-003`) | Set `auth.jwks_fail_mode: closed` and use an `https://` `jwks_url` and `issuer`. |
| Raw PII logging flagged | `pii-redaction-required` (`NG-004`) | Set `logging.log_raw_pii: false`, `logging.redact_pii: true`, and list sensitive fields under `pii_fields`. |
| Missing rate limits or body cap | `route-rate-limit-required` (`NG-005`), `tenant-rate-limit-required` (`NG-010`), `request-size-capped` (`NG-011`) | Declare bounded `rate_limit.rps`/`burst` at both tenant and route levels and set `max_body_bytes` (e.g. `1048576`). |
| Plaintext secret or `/admin` route stays open after autofix | `no-inlined-secrets` (`NG-006`), `no-sensitive-paths-exposed` (`NG-008`) | Rotate any committed secret immediately, replace with `api_key_ref: secret://...`, and remove operational `/admin`/`/internal`/`/debug`/`/actuator` routes by hand. |
| Staging rolled back automatically | `staging_contract_checks` failed | Inspect the failing contract, JWKS outage, or PII probe case in the run report; staging already serves the previous known-good version. |
| Production approval refused | `PermissionError` / non-human actor | Sign in as a human operator holding `decision:approve`; agents and API keys cannot approve production. |
| Readiness verdict `blocked` | `golden_journey_streak_short` or `bug_trend_regressing` | Check which `J1`–`J9` journey went red in `golden_journeys.per_journey` or investigate the rising defect rate in `bug_trend.series` before inviting the cohort. |
