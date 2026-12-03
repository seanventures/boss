.PHONY: test run-staging run-staging-mtls run-prod run-prod-mtls vet build docs promote contract-test contract-test-local contract-test-staging

build:
	go build ./...

docs:
	go run ./cmd/gwlintdocs README.md

vet:
	go vet ./...

test: vet
	go test ./...
	go test -race ./internal/config/...
	# cmd/gwlint/schema_alltenants_test.go (frozen) only fails the build on
	# exit code 2 (schema-invalid); it never asserts exit code 0, so a
	# shipped tenant file with a lint violation (exit code 1 -- schema-valid
	# but failing a security/style rule) would pass `go test` silently.
	# Run the real gwlint CLI here against every shipped tenant config so a
	# lint violation (not just a schema error) actually fails `make test`.
	go run ./cmd/gwlint validate config/tenants

# contract-test executes AC-31's "contract-tested" pipeline step for real.
#
# Step 1 is a hermetic Go-level contract test: it boots the actual
# northgate-gateway binary against the shipped config/ directory (with only
# the staging-network-only jwks_url/upstream fields substituted for local
# test doubles, the same substitution `promote` performs) and drives real
# HTTP requests through it, asserting the documented auth -> rate-limit ->
# upstream chain end-to-end (unauthenticated rejected, scoped JWT reaches
# upstream, wrong scope rejected, rate limit trips a 429). This runs with no
# external dependencies and is safe in CI.
#
# Step 2 additionally hits the actual *running* staging instance (the one
# `make run-staging` boots from docker-compose), not just a freshly-booted
# local temp copy -- a config that passes step 1's in-process test can still
# fail once actually deployed (wrong env var, cert not mounted, etc.), so
# this is the real "deployed to staging, contract-tested" gate AC-31
# describes. Defaults to the local docker-compose staging service; override
# STAGING_URL to point at a real staging deployment.
# gateway-staging in docker-compose.yml listens plain-http (no
# MTLS_CERT_FILE set), matching its healthcheck's http://localhost:8080.
STAGING_URL ?= http://localhost:8080
# mock-upstream-staging is lumen-pay's dedicated demo token issuer (see
# docker-compose.yml); its /demo/token endpoint mints a JWT that
# gateway-staging's lumen-pay route (GET /v1/payments) actually accepts,
# so the real contract test below can drive a valid-JWT request all the
# way through to the upstream, not just check the 401 unauthenticated path.
STAGING_TOKEN_URL ?= https://localhost:9001/demo/token

contract-test: contract-test-local contract-test-staging

contract-test-local:
	go test ./cmd/northgate-gateway/... -run TestContract -v -count=1

# contract-test-staging hits the already-running staging instance (make
# run-staging) directly over the network -- no in-process gateway, no test
# doubles -- and exercises the full documented auth -> rate-limit ->
# upstream chain against it:
#   1. /healthz and /readyz respond.
#   2. an unauthenticated GET /v1/payments is rejected with 401.
#   3. a real JWT minted by the staging mock upstream's /demo/token is
#      accepted and the request reaches the upstream (2xx).
#   4. the 11th rapid request within a second to the same route trips the
#      configured rate limit and gets 429.
contract-test-staging:
	@echo "contract-test: checking deployed staging instance at $(STAGING_URL)..."
	@curl -fsS "$(STAGING_URL)/healthz" > /dev/null || { \
		echo "contract-test: staging $(STAGING_URL)/healthz did not respond; is 'make run-staging' running?" >&2; \
		exit 1; \
	}
	@curl -fsS "$(STAGING_URL)/readyz" > /dev/null || { \
		echo "contract-test: staging $(STAGING_URL)/readyz reported not-ready" >&2; \
		exit 1; \
	}
	@status="$$(curl -s -o /dev/null -w '%{http_code}' "$(STAGING_URL)/v1/payments")"; \
	if [ "$$status" != "401" ]; then \
		echo "contract-test: expected an unauthenticated GET $(STAGING_URL)/v1/payments to be rejected with 401, got $$status" >&2; \
		exit 1; \
	fi
	@token="$$(curl -fsSk "$(STAGING_TOKEN_URL)" | python3 -c 'import sys,json;print(json.load(sys.stdin)["token"])')"; \
	if [ -z "$$token" ]; then \
		echo "contract-test: failed to fetch a demo JWT from $(STAGING_TOKEN_URL); is the staging mock upstream running?" >&2; \
		exit 1; \
	fi; \
	status="$$(curl -s -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $$token" "$(STAGING_URL)/v1/payments")"; \
	case "$$status" in \
		2??) ;; \
		*) echo "contract-test: expected an authenticated GET $(STAGING_URL)/v1/payments with a valid JWT to reach the upstream (2xx), got $$status" >&2; exit 1 ;; \
	esac; \
	last_status="$$status"; \
	for i in 1 2 3 4 5 6 7 8 9 10 11; do \
		last_status="$$(curl -s -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $$token" "$(STAGING_URL)/v1/payments")"; \
	done; \
	if [ "$$last_status" != "429" ]; then \
		echo "contract-test: expected the 11th rapid authenticated request within a second to $(STAGING_URL)/v1/payments to trip the rate limit (429), got $$last_status" >&2; \
		exit 1; \
	fi
	@echo "contract-test: staging instance at $(STAGING_URL) is healthy, ready, enforces auth, lets a valid JWT reach the upstream, and rate-limits a burst with 429"

run-staging:
	docker compose up gateway-staging mock-upstream-staging

# run-staging-mtls additionally brings up gateway-staging-mtls, a
# TLS/mTLS-enabled staging listener (port 8443) so harbor-health's
# auth.type: mtls routes can actually be exercised in the demo (see
# docker-compose.yml). Generates the throwaway demo CA/server/client
# certs under ./certs-harbor-mtls first if they don't already exist.
run-staging-mtls: certs-harbor-mtls
	docker compose up gateway-staging gateway-staging-mtls mock-upstream-staging mock-upstream-staging-orbit

certs-harbor-mtls:
	./scripts/gen-harbor-mtls-certs.sh ./certs-harbor-mtls

run-prod:
	docker compose up gateway-production mock-upstream-production

# run-prod-mtls mirrors run-staging-mtls: additionally brings up
# gateway-production-mtls, a TLS/mTLS-enabled production listener (port
# 8444), so a promoted harbor-health auth.type: mtls route can be exercised
# end to end in production, not just staging. Reuses the same throwaway
# demo CA/server/client certs as staging.
run-prod-mtls: certs-harbor-mtls
	docker compose up gateway-production gateway-production-mtls mock-upstream-production mock-upstream-production-orbit

# promote validates a staging tenant config against gwlint's full rulebook
# (schema + security + API guideline checks, AC-31) and, only if it passes,
# copies it into the production config directory so the next hot-reload (or
# `make run-prod`) picks it up. Usage: make promote TENANT=lumen-pay
#
# Staging -> production host:port substitution map (see docker-compose.yml).
# Each tenant has its own dedicated mock upstream/JWKS service (so each
# mock can issue tokens with that tenant's own issuer/audience -- see
# mocks/echo-upstream/main.go's DEMO_JWT_ISSUER/DEMO_JWT_AUDIENCE), so each
# needs its own substitution pair:
#   lumen-pay:     mock-upstream-staging:9001       -> mock-upstream-production:9002
#   orbit-travel:  mock-upstream-staging-orbit:9003 -> mock-upstream-production-orbit:9004
# A shipped tenant file's upstream.url AND auth.jwks_url both point at the
# tenant's staging mock host:port (the echo-upstream mock serves both the
# API and its JWKS endpoint on the same host:port) -- if promote copied the
# file unchanged, production would both forward requests to staging's
# upstream AND verify JWTs against staging's signing keys, meaning a token
# minted by staging's mock issuer would be accepted in production and
# production traffic would silently depend on staging's uptime. The sed
# substitution below is applied to the whole file (not just the
# upstreams: block) specifically so it rewrites jwks_url too, since both
# fields share the exact same "host:port" substring. To onboard a new
# tenant with its own mock upstream, add its staging->prod pair here (or
# override STAGING_UPSTREAM/PROD_UPSTREAM per-invocation) and add the
# corresponding compose services.
STAGING_UPSTREAM ?= mock-upstream-staging:9001
PROD_UPSTREAM ?= mock-upstream-production:9002
ORBIT_STAGING_UPSTREAM ?= mock-upstream-staging-orbit:9003
ORBIT_PROD_UPSTREAM ?= mock-upstream-production-orbit:9004

promote:
	@if [ -z "$(TENANT)" ]; then \
		echo "usage: make promote TENANT=<tenant-name>" >&2; \
		exit 2; \
	fi
	@src="config/tenants/$(TENANT).yaml"; \
	dst="config-prod/tenants/$(TENANT).yaml"; \
	if [ ! -f "$$src" ]; then \
		echo "promote: $$src not found" >&2; \
		exit 2; \
	fi; \
	echo "promote: validating $$src with gwlint..."; \
	go run ./cmd/gwlint validate "$$src" || exit 1; \
	mkdir -p config-prod/tenants; \
	tmpdir="$$(mktemp -d)"; \
	tmp="$$tmpdir/$(TENANT).yaml"; \
	sed -e 's#$(STAGING_UPSTREAM)#$(PROD_UPSTREAM)#g' \
	    -e 's#$(ORBIT_STAGING_UPSTREAM)#$(ORBIT_PROD_UPSTREAM)#g' \
	    "$$src" > "$$tmp"; \
	echo "promote: validating rewritten config for production..."; \
	go run ./cmd/gwlint validate "$$tmp" || { \
		echo "promote: rewritten config failed validation" >&2; \
		rm -rf "$$tmpdir"; \
		exit 1; \
	}; \
	python3 scripts/check_promoted_urls.py "$$tmp" staging || { \
		rm -rf "$$tmpdir"; \
		exit 1; \
	}; \
	mv "$$tmp" "$$dst"; \
	rm -rf "$$tmpdir"; \
	echo "promote: $$src validated, rewritten for production, and promoted to $$dst"
