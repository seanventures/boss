package lint

import "testing"

// Regression test for the finding: shipped tenant configs only declared a
// rate limit per-route, with no tenant-level backstop, so a tenant with
// many cheap routes could still exhaust shared gateway capacity in
// aggregate. gwlint must flag a tenant with no top-level rate_limit.

func mustLoadDocFromString(t *testing.T, yaml string) *Doc {
	t.Helper()
	data, err := parseYAMLBytes([]byte(yaml))
	if err != nil {
		t.Fatalf("parse yaml: %v", err)
	}
	return &Doc{Path: "test.yaml", Raw: []byte(yaml), Data: data}
}

func TestTenantRateLimitRequired_MissingFlagged(t *testing.T) {
	doc := mustLoadDocFromString(t, `tenant: acme
owner: Team Acme
contact: acme@example.com
tier: standard
routes:
  - path: /v1/widgets
    methods: [GET]
    upstream: acme-core
    public: true
    public_reason: "test"
upstreams:
  acme-core:
    url: https://acme-core.internal.example
`)
	violations := ValidateDoc(doc)
	found := false
	for _, v := range violations {
		if v.RuleID == "tenant-rate-limit-required" {
			found = true
		}
	}
	if !found {
		t.Fatalf("expected tenant-rate-limit-required violation for a tenant with no top-level rate_limit, got: %+v", violations)
	}
}

func TestTenantRateLimitRequired_PresentPasses(t *testing.T) {
	doc := mustLoadDocFromString(t, `tenant: acme
owner: Team Acme
contact: acme@example.com
tier: standard
rate_limit:
  rps: 50
  burst: 50
routes:
  - path: /v1/widgets
    methods: [GET]
    upstream: acme-core
    public: true
    public_reason: "test"
upstreams:
  acme-core:
    url: https://acme-core.internal.example
`)
	violations := ValidateDoc(doc)
	for _, v := range violations {
		if v.RuleID == "tenant-rate-limit-required" {
			t.Fatalf("expected no tenant-rate-limit-required violation when rate_limit is declared, got: %+v", violations)
		}
	}
}
