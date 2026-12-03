package config

import (
	"bytes"
	"log"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func writeConfigDirWithTenant(t *testing.T, tenantYAML string) string {
	t.Helper()
	dir := t.TempDir()
	tenantsDir := filepath.Join(dir, "tenants")
	if err := os.MkdirAll(tenantsDir, 0755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "gateway.yaml"), []byte("environment: staging\n"), 0644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(tenantsDir, "acme.yaml"), []byte(tenantYAML), 0644); err != nil {
		t.Fatal(err)
	}
	return dir
}

// P0: a route marked public:true with no public_reason is a configuration
// error -- the gateway must refuse to load it, matching the rule gwlint
// enforces (auth-required).
func TestLoad_PublicRouteWithoutReason_Rejected(t *testing.T) {
	tenant := `tenant: acme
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
    rate_limit:
      rps: 10
      burst: 10
    max_body_bytes: 65536
upstreams:
  acme-core:
    url: https://acme-core.internal.example
    timeout_ms: 1000
`
	dir := writeConfigDirWithTenant(t, tenant)

	var buf bytes.Buffer
	prevOut := log.Writer()
	log.SetOutput(&buf)
	defer log.SetOutput(prevOut)

	_, err := Load(dir)
	if err == nil {
		t.Fatalf("expected Load to reject a public route with no public_reason")
	}
	if !strings.Contains(err.Error(), "public_reason") {
		t.Fatalf("expected error to mention public_reason, got: %v", err)
	}
	if !strings.Contains(buf.String(), "public_route_rejected") {
		t.Fatalf("expected a logged JSON line for the rejected public route, got: %q", buf.String())
	}
}

// P0: a route marked public:true WITH a public_reason loads successfully.
func TestLoad_PublicRouteWithReason_Accepted(t *testing.T) {
	tenant := `tenant: acme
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
    url: https://acme-core.internal.example
    timeout_ms: 1000
`
	dir := writeConfigDirWithTenant(t, tenant)

	snap, err := Load(dir)
	if err != nil {
		t.Fatalf("expected a public route with a stated reason to load, got: %v", err)
	}
	tc, ok := snap.Tenants["acme"]
	if !ok {
		t.Fatalf("expected tenant acme to be loaded")
	}
	if tc.Routes[0].PublicReason == "" {
		t.Fatalf("expected PublicReason to be populated")
	}
}
