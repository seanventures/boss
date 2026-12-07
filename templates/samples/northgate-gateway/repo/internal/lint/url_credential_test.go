package lint

import "testing"

// Regression test for the finding: no-inlined-secrets missed credentials
// embedded directly in an upstream URL's userinfo
// (https://user:pass@host/...). The containing key is just "url" (never
// matches secretKeyPattern) and the full value isn't token-shaped, so the
// existing secret-shape checks never fired on it.
func TestNoInlinedSecrets_URLCredentials_Flagged(t *testing.T) {
	doc := mustLoadDocFromString(t, `tenant: acme
owner: Team Acme
contact: acme@example.com
tier: standard
rate_limit:
  rps: 10
  burst: 10
routes:
  - path: /v1/widgets
    methods: [GET]
    upstream: acme-core
    public: true
    public_reason: "test"
    rate_limit:
      rps: 10
      burst: 10
    max_body_bytes: 1048576
upstreams:
  acme-core:
    url: "https://api-user:AbCdEfGh1234567890@acme-core.internal.example"
`)

	violations := ValidateDoc(doc)
	for _, vi := range violations {
		if vi.RuleID == "no-inlined-secrets" {
			return
		}
	}
	t.Fatalf("expected no-inlined-secrets to flag a URL with inlined userinfo credentials, got: %+v", violations)
}

func TestNoInlinedSecrets_PlainURL_NotFlagged(t *testing.T) {
	doc := mustLoadDocFromString(t, `tenant: acme
owner: Team Acme
contact: acme@example.com
tier: standard
rate_limit:
  rps: 10
  burst: 10
routes:
  - path: /v1/widgets
    methods: [GET]
    upstream: acme-core
    public: true
    public_reason: "test"
    rate_limit:
      rps: 10
      burst: 10
    max_body_bytes: 1048576
upstreams:
  acme-core:
    url: "https://acme-core.internal.example"
`)

	for _, vi := range ValidateDoc(doc) {
		if vi.RuleID == "no-inlined-secrets" {
			t.Fatalf("expected a plain URL with no credentials to not be flagged, got: %+v", vi)
		}
	}
}
