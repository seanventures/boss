# Northgate API Gateway + gwlint

Northgate is a reverse-proxy API gateway for multi-tenant APIs, plus `gwlint`,
a CLI that validates tenant onboarding YAML against a security/style
rulebook before it ever reaches the gateway. Both are static Go binaries
built from this one module.

> Note: there is an unrelated OSS project also named `gwlint` (sdOps/gwlint)
> that lints Kubernetes Gateway API / Envoy Gateway manifests. This `gwlint`
> is a different tool: it validates *this repo's* tenant onboarding YAML
> schema, not Kubernetes manifests.

## 5-minute quick start

Requires Go 1.23+ and Docker (for the compose demo; the gateway and gwlint
themselves have no external dependencies).

```sh
# 1. Run the unit + integration tests
make test

# 2. Start staging: the gateway, plus a mock upstream that also acts as a
#    demo JWT issuer (JWKS + a convenience token endpoint).
make run-staging
```

In another terminal, once `docker compose up` reports both services healthy:

```sh
# Fetch a demo JWT signed by the mock upstream's own key
TOKEN=$(curl -sk https://localhost:9001/demo/token | python3 -c 'import sys,json;print(json.load(sys.stdin)["token"])')

# Without a token: 401
curl -i http://localhost:8080/v1/payments

# With a valid token: 200, proxied to the mock upstream
curl -i -H "Authorization: Bearer $TOKEN" http://localhost:8080/v1/payments

# The 11th request within a second to the same route: 429
for i in $(seq 1 11); do
  curl -s -o /dev/null -w "%{http_code}\n" -H "Authorization: Bearer $TOKEN" http://localhost:8080/v1/payments
done

# /v1/payments/refunds requires the "payments.write" scope (not "payments.read",
# which $TOKEN above carries) -- fetch a token scoped for it:
WRITE_TOKEN=$(curl -sk "https://localhost:9001/demo/token?scope=payments.write" | python3 -c 'import sys,json;print(json.load(sys.stdin)["token"])')

# /v1/payments/refunds has a request_schema requiring payment_id + amount:
# a body missing either is rejected with 400 before it ever reaches the upstream.
curl -i -X POST -H "Authorization: Bearer $WRITE_TOKEN" -H "Content-Type: application/json" \
  -d '{"payment_id": "pay_123"}' http://localhost:8080/v1/payments/refunds   # 400: missing "amount"
curl -i -X POST -H "Authorization: Bearer $WRITE_TOKEN" -H "Content-Type: application/json" \
  -d '{"payment_id": "pay_123", "amount": 42.5}' http://localhost:8080/v1/payments/refunds   # 200
```

Edit `config/tenants/harbor-health.yaml` (e.g. widen `rate_limit.rps`) while
the gateway is running — it is picked up within a second, with no restart.
Break the YAML on purpose and the gateway logs the rejection and keeps
serving the last good config; check `curl http://localhost:8080/readyz`,
which stays `200` throughout.

Validate the bundled demo tenant configs with `gwlint`:

```sh
go run ./cmd/gwlint validate examples/lumen-pay.bad.yaml   # exits 1, lists violations
go run ./cmd/gwlint validate examples/lumen-pay.good.yaml  # exits 0
go run ./cmd/gwlint --fix examples/lumen-pay.bad.yaml       # writes a corrected file
```

Stop staging with `Ctrl-C`; `make run-prod` starts the second, independent
environment on port 8081.

## Onboarding a new tenant

1. Fork or branch this repo.
2. Add `config/tenants/<your-tenant-id>.yaml` following the
   [YAML reference](#yaml-reference) below.
3. Run `gwlint validate config/tenants/<your-tenant-id>.yaml` locally and fix
   anything it reports (`gwlint --fix` handles the mechanical ones).
4. Open a PR. BOSS runs `gwlint validate` against your file as part of the
   build; a failing exit code blocks the merge with the same report you saw
   locally.
5. Once merged, `gateway-staging` picks up the new tenant file on its next
   hot-reload poll from `config/tenants/` — no deploy or restart needed.
   Production does **not** auto-pick it up: a human reviews the diff and
   runs `make promote TENANT=<your-tenant-id>` (see **What's built, and
   what isn't** below) before `gateway-production`'s hot reload sees it.

## YAML reference

```yaml
tenant: lumen-pay            # must match the file name (lumen-pay.yaml)
owner: "Lumen Pay Platform Team"
contact: "platform@lumenpay.example"
tier: standard                # standard | partner-sensitive
data_classification: pii      # none | pii | pci | phi | pii-minors
routes:
  - path: /v1/payments        # versioned, kebab-case
    description: "List recent payments for the authenticated merchant."
    methods: ["GET"]
    upstream: lumen-pay-core  # must name a key under upstreams:
    public: false             # true requires public_reason
    auth:
      type: jwt                # jwt | api_key | mtls
      issuer: "https://issuer.lumenpay.example"
      audience: "northgate"
      scopes: ["payments.read"]
      jwks_url: "https://issuer.lumenpay.example/.well-known/jwks.json"
    rate_limit:
      rps: 10
      burst: 10
    cors:
      allow_origins: ["https://app.lumenpay.example"]
      allow_credentials: false
upstreams:
  lumen-pay-core:
    url: "https://lumen-pay-core.internal.example"  # https:// required
    timeout_ms: 2000
```

The full machine-checkable shape is `schema/tenant.schema.json`.

## Rulebook (`rules/api-guidelines.yaml`)

Each rule below is enforced by `gwlint`; the YAML file is the human-readable
source of truth non-engineers can read without touching Go. Run
`go run ./cmd/gwlint validate --json <file>` for a machine-readable version
of the same report.

<!-- RULEBOOK:START (generated by `make docs`; do not hand-edit between these markers) -->
| id | severity | title |
|---|---|---|
| auth-required | error | Every route must require auth, or be explicitly public |
| public-route-no-auth-block | error | A public route must not also declare an auth block |
| cors-no-wildcard-with-credentials | error | CORS must not combine a wildcard origin with credentials |
| upstream-https-required | error | Upstream URLs must use https:// |
| no-inlined-secrets | error | No API keys, tokens or passwords inlined in plaintext |
| rate-limit-required | error | Every route must declare a rate limit within bounds |
| tenant-rate-limit-required | error | Every tenant must declare a tenant-level rate limit within bounds |
| no-sensitive-paths-exposed | error | Routes must not expose /admin, /internal or /debug paths |
| jwt-audience-required | error | JWT auth must declare an audience |
| jwks-https-required | error | JWKS URLs must use https:// |
| mtls-required-partner-sensitive | error | partner-sensitive tenants must require mTLS |
| jwt-scopes-required | warn | JWT routes should declare required scopes |
| no-wildcard-methods | error | Routes must not allow all methods with a wildcard |
| versioned-base-path | error | Route paths must start with a version prefix (/v1/...) |
| kebab-case-path | error | Path segments must be kebab-case |
| allowed-methods-only | error | Routes may only use standard HTTP methods |
| timeout-within-bounds | error | Upstream timeouts must be between 100ms and 30000ms |
| owner-present | error | Tenant must declare an owner |
| contact-well-formed | error | Tenant contact must be a well-formed email address |
| description-present | warn | Routes should carry a human-readable description |
| deprecation-sunset-date | error | A deprecated route must carry a sunset date |
| tenant-id-matches-filename | error | The tenant id must match its file name |
| cors-origins-not-empty | error | A CORS block must list at least one explicit origin |
| data-classification-tier-match | error | Sensitive data classifications require partner-sensitive tier |
| request-size-capped | error | Every route must declare a request body size cap |
| pii-fields-declared | warn | Tenants handling PII should declare which fields to redact |
<!-- RULEBOOK:END -->

For any rule's full `why`/`fix` text, see `rules/api-guidelines.yaml` or run
`gwlint validate` against a file that triggers it. Run `make docs` after
editing `rules/api-guidelines.yaml` to regenerate this table; `make test`
fails (via `internal/lint/docs_test.go`) if the table and the YAML drift
apart.

## Running gwlint in CI / BOSS

`gwlint` is a plain CLI with no network calls and sub-second runtime, so it
is safe to run on every PR that touches `config/tenants/**`:

```sh
go run ./cmd/gwlint validate config/tenants/<tenant>.yaml --json
```

Exit codes: `0` no violations, or warning-severity violations only; `1` one
or more error-severity rule violations; `2` invalid YAML or schema. BOSS (or
any CI) should fail the build on a non-zero exit and show
the human report (omit `--json`) as the failure reason. `gwlint --fix` can
be run locally to clear the mechanically-fixable violations before opening
a PR; it never touches rules marked `fixable: never` (anything
security-sensitive), and lists those for a human to resolve by hand.

## Operational notes

- Rate-limit state is in-memory, per gateway instance. Running more than one
  instance of the same environment multiplies the effective per-tenant
  limit; there is no metric that currently catches this, so don't scale
  `gateway-staging`/`gateway-production` horizontally without addressing it
  first.
- Rollback: a bad binary means redeploying the previous image tag; a bad
  tenant config means `git revert` and letting hot-reload pick it up — no
  restart required either way.
- A secret that `gwlint` flags (`no-inlined-secrets`) must be rotated at the
  source, not just deleted from the file: it is already in git history and
  any fork/clone.
- First diagnostic step for "the gateway looks unhealthy": `curl
  .../readyz`, then check the `gateway_config_reload_total{result}` metric
  on `/metrics` for a recent `rejected` result.

## What's built, and what isn't (scope)

This ticket builds the onboardable system: the gateway and `gwlint`, plus
the validate -> staging -> contract-test -> approve -> promote workflow
(AC-31) for moving a tenant config from staging to production:

1. **validate** — `gwlint validate config/tenants/<tenant>.yaml` (or
   `make test`, which runs it transitively) checks the tenant's onboarding
   YAML against the schema, security and API-guideline rules.
2. **staging** — the tenant config lives under `config/tenants/` and is
   picked up by `gateway-staging` via hot reload; exercise it against
   `mock-upstream-staging` (see the quick start above).
3. **contract-test** — hit the staging routes (auth, rate limits, request
   schema, CORS) and confirm the responses match what's documented for the
   tenant.
4. **approve** — a human reviews the diff to `config/tenants/<tenant>.yaml`
   (e.g. via a PR) before promotion.
5. **promote** — `make promote TENANT=<tenant>` re-runs `gwlint validate`
   against the staging config and, only if it passes, copies it into
   `config-prod/tenants/<tenant>.yaml`, where `gateway-production`'s hot
   reload (or `make run-prod`) picks it up without a restart.
