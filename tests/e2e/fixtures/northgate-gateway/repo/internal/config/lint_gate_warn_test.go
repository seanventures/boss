package config

import (
	"os"
	"path/filepath"
	"testing"

	"northgate/internal/metrics"
)

// Regression test for the finding: hot reload's accept/reject threshold
// must match gwlint's own exit-code semantics -- `gwlint validate` exits 0
// (pass) for a file with only warn-severity violations, so a hot-reloaded
// edit that trips only a warn-severity rule (description-present here) must
// be accepted too, not held to a stricter bar than CI's own gate.
func TestReloadOnce_WarnOnlyViolation_Accepted(t *testing.T) {
	dir := writeValidConfigDir(t)
	store := &Store{}
	state := &ReloadState{}
	reg := metrics.NewRegistry()

	if err := ReloadOnce(dir, store, state, reg); err != nil {
		t.Fatalf("seed reload should succeed: %v", err)
	}

	// Otherwise-valid tenant edit, except the route's description is
	// dropped -- description-present is a warn-severity rule, not error.
	tenantMissingDescription := `tenant: acme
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
    public_reason: "Product catalog is intentionally unauthenticated."
    rate_limit:
      rps: 10
      burst: 10
    max_body_bytes: 65536
upstreams:
  acme-core:
    url: https://acme-core.internal.example
    timeout_ms: 1000
`
	if err := os.WriteFile(filepath.Join(dir, "tenants", "acme.yaml"), []byte(tenantMissingDescription), 0644); err != nil {
		t.Fatal(err)
	}

	if err := ReloadOnce(dir, store, state, reg); err != nil {
		t.Fatalf("expected a warn-only edit (missing description) to be accepted by hot reload, got: %v", err)
	}

	snap := store.Current()
	tc, ok := snap.Tenants["acme"]
	if !ok {
		t.Fatalf("expected tenant acme to be present after the accepted reload")
	}
	if len(tc.Routes) != 1 {
		t.Fatalf("expected the edited config to actually be the one applied, got %d routes", len(tc.Routes))
	}
}
