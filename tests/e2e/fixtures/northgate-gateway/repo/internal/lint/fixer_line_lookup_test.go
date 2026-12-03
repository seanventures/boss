package lint

import "testing"

// Regression test for the finding: --fix quotes a bare path value (e.g. to
// add the /v1 version prefix), but no-sensitive-paths-exposed's remaining
// violation is relocated by re-running Doc.LineOf against the unquoted
// path string. Since the fixed line now reads `path: "/admin"` instead of
// `path: /admin`, the plain Contains lookup missed it and silently fell
// back to reporting line 1 instead of the route's real line.
func TestFix_SensitivePathViolation_ReportsCorrectLineAfterQuoting(t *testing.T) {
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
  - path: /admin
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
    url: https://acme-core.internal.example
`)

	_, remaining := Fix(doc)

	var found *Violation
	for i := range remaining {
		if remaining[i].RuleID == "no-sensitive-paths-exposed" {
			found = &remaining[i]
		}
	}
	if found == nil {
		t.Fatalf("expected no-sensitive-paths-exposed to still be reported as needing a human")
	}
	if found.Line == 1 {
		t.Fatalf("expected the /admin route's own line, got the line-1 fallback (LineOf failed to match the quoted path)")
	}
}
