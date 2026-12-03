package lint

import "testing"

// Regression test for the finding: no-sensitive-paths-exposed used
// strings.Contains, so a path like /v1/administrator was flagged even though
// "administrator" is not an /admin, /internal or /debug path segment. The
// check must match whole path segments, not substrings.

func TestNoSensitivePathsExposed_SegmentMatchNotSubstring(t *testing.T) {
	doc := mustLoadDocFromString(t, `tenant: acme
owner: Team Acme
contact: acme@example.com
tier: standard
rate_limit:
  rps: 50
  burst: 50
routes:
  - path: /v1/administrator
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
		if v.RuleID == "no-sensitive-paths-exposed" {
			t.Fatalf("expected /v1/administrator not to be flagged as a sensitive admin path, got: %+v", violations)
		}
	}
}

func TestNoSensitivePathsExposed_ExactSegmentFlagged(t *testing.T) {
	doc := mustLoadDocFromString(t, `tenant: acme
owner: Team Acme
contact: acme@example.com
tier: standard
rate_limit:
  rps: 50
  burst: 50
routes:
  - path: /v1/admin/accounts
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
		if v.RuleID == "no-sensitive-paths-exposed" {
			found = true
		}
	}
	if !found {
		t.Fatalf("expected /v1/admin/accounts to be flagged as a sensitive admin path, got: %+v", violations)
	}
}
