package lint

import (
	"os"
	"path/filepath"
	"testing"
)

func writeTempDoc(t *testing.T, content string) *Doc {
	t.Helper()
	dir := t.TempDir()
	path := filepath.Join(dir, "tenant.yaml")
	if err := os.WriteFile(path, []byte(content), 0644); err != nil {
		t.Fatalf("write temp file: %v", err)
	}
	doc, err := LoadDoc(path)
	if err != nil {
		t.Fatalf("LoadDoc: %v", err)
	}
	return doc
}

// A folded/flow-style jwks_url naming a staging host that contains none of
// the literal substring "staging" (e.g. a newly onboarded QA issuer) must
// still be rejected by promotion, since the guard is an allowlist of known
// production hosts, not a blocklist of the word "staging".
func TestCheckPromotedHosts_RejectsUnmappedFlowHost(t *testing.T) {
	doc := writeTempDoc(t, `
tenant: example
upstreams:
  core: {url: "https://qa-issuer.example:9999"}
routes:
  - path: /v1/widgets
    upstream: core
    auth: {type: jwt, jwks_url: "https://qa-issuer.example:9999/.well-known/jwks.json"}
`)
	allowed := map[string]bool{"mock-upstream-production:9002": true}
	violations := CheckPromotedHosts(doc, allowed)
	if len(violations) != 2 {
		t.Fatalf("expected 2 violations (url + jwks_url), got %d: %+v", len(violations), violations)
	}
	for _, v := range violations {
		if v.Host != "qa-issuer.example:9999" {
			t.Errorf("unexpected host %q", v.Host)
		}
		if v.Line == 0 {
			t.Errorf("violation missing line number: %+v", v)
		}
	}
}

func TestCheckPromotedHosts_AllowsMappedHost(t *testing.T) {
	doc := writeTempDoc(t, `
tenant: example
upstreams:
  core: {url: "https://mock-upstream-production:9002"}
routes:
  - path: /v1/widgets
    upstream: core
    auth: {type: jwt, jwks_url: "https://mock-upstream-production:9002/.well-known/jwks.json"}
`)
	allowed := map[string]bool{"mock-upstream-production:9002": true}
	if v := CheckPromotedHosts(doc, allowed); len(v) != 0 {
		t.Fatalf("expected no violations, got %+v", v)
	}
}

// auth: {} (no type field) must be flagged by auth-required exactly like a
// missing auth block -- config.Load already rejects such a route, so
// gwlint must not let it pass as "has auth".
func TestRules_AuthRequired_RejectsEmptyAuthBlock(t *testing.T) {
	doc := writeTempDoc(t, `
tenant: example
upstreams:
  core: {url: "https://example.com"}
routes:
  - path: /v1/widgets
    upstream: core
    auth: {}
    rate_limit: {rps: 10, burst: 10}
`)
	violations := ValidateDoc(doc)
	found := false
	for _, v := range violations {
		if v.RuleID == "auth-required" {
			found = true
		}
	}
	if !found {
		t.Fatalf("expected auth-required violation for auth: {}, got %+v", violations)
	}
}

// --fix must clamp an inline flow-map rate_limit ({rps: 0, burst: 99999})
// in place rather than leaving it unfixed and reporting it as needing a
// human.
func TestFix_ClampsInlineRateLimit(t *testing.T) {
	doc := writeTempDoc(t, `
tenant: example
upstreams:
  core: {url: "https://example.com"}
routes:
  - path: /v1/widgets
    upstream: core
    auth: {type: jwt, jwks_url: "https://example.com/.well-known/jwks.json", audience: a, issuer: i}
    rate_limit: {rps: 0, burst: 99999}
`)
	fixed, remaining := Fix(doc)
	for _, v := range remaining {
		if v.RuleID == "rate-limit-required" {
			t.Fatalf("rate-limit-required still remaining after fix: %+v\nfixed:\n%s", v, fixed)
		}
	}
	if !contains(string(fixed), "rps: 10") || !contains(string(fixed), "burst: 10") {
		t.Fatalf("expected inline rate_limit clamped to 10/10, got:\n%s", fixed)
	}
}

func contains(s, substr string) bool {
	return len(s) >= len(substr) && indexOf(s, substr) >= 0
}

func indexOf(s, substr string) int {
	for i := 0; i+len(substr) <= len(s); i++ {
		if s[i:i+len(substr)] == substr {
			return i
		}
	}
	return -1
}
