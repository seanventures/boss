package config

import (
	"os"
	"path/filepath"
	"strings"
	"testing"

	"northgate/internal/metrics"
)

// TestReloadOnce_RejectsHTTPUpstream_EvenThoughNotInOldSecurityGateSubset is
// the regression test for the "HTTP upstream allowed through hot reload"
// finding: lintTenantFile previously gated hot reload on only a hand-picked
// subset of gwlint's error-severity rules, and deliberately excluded
// upstream-https-required as "operational hygiene" rather than a security
// rule. That let a tenant edit introduce a plaintext http:// upstream and
// have it hot-loaded, leaking Authorization headers on the wire. The gate
// must now reject ANY error-severity gwlint violation, including this one.
func TestReloadOnce_RejectsHTTPUpstream_EvenThoughNotInOldSecurityGateSubset(t *testing.T) {
	dir := writeValidConfigDir(t)
	store := &Store{}
	state := &ReloadState{}
	reg := metrics.NewRegistry()

	if err := ReloadOnce(dir, store, state, reg); err != nil {
		t.Fatalf("seed reload should succeed: %v", err)
	}
	goodSnap := store.Current()

	// Otherwise-valid tenant edit, except the upstream is now plaintext
	// http:// -- exactly the scenario the finding describes.
	tenantWithHTTPUpstream := `tenant: acme
owner: Team Acme
contact: acme@example.com
tier: standard
rate_limit:
  rps: 10
  burst: 10
routes:
  - path: /v1/widgets
    methods: [GET]
    description: "Product catalog listing"
    upstream: acme-core
    public: true
    public_reason: "Product catalog is intentionally unauthenticated."
    rate_limit:
      rps: 10
      burst: 10
    max_body_bytes: 65536
upstreams:
  acme-core:
    url: http://acme-core.internal.example
    timeout_ms: 1000
`
	if err := os.WriteFile(filepath.Join(dir, "tenants", "acme.yaml"), []byte(tenantWithHTTPUpstream), 0644); err != nil {
		t.Fatal(err)
	}

	err := ReloadOnce(dir, store, state, reg)
	if err == nil {
		t.Fatalf("expected a plaintext http:// upstream to be rejected at hot-reload time")
	}
	if !strings.Contains(err.Error(), "upstream-https-required") {
		t.Fatalf("expected rejection reason to name upstream-https-required, got: %v", err)
	}
	if store.Current() != goodSnap {
		t.Fatalf("expected the store to keep serving the last good snapshot after the rejected reload")
	}
}
