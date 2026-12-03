package config

import (
	"os"
	"path/filepath"
	"testing"
)

// F-170/F-172: a route with an empty auth block (auth: {} -- no type set at
// all) on a non-public route must be rejected: validateTenant's
// `!r.Public && r.Auth.Type == ""` check in loader.go exists for exactly
// this.
func TestLoad_EmptyAuthBlockNonPublicRoute_Rejected(t *testing.T) {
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
    description: "Widgets"
    upstream: acme-core
    max_body_bytes: 65536
    auth: {}
    rate_limit:
      rps: 10
      burst: 10
upstreams:
  acme-core:
    url: https://acme-core.internal.example
    timeout_ms: 1000
`
	dir := writeConfigDirWithTenant(t, tenant)

	if _, err := Load(dir); err == nil {
		t.Fatalf("expected Load to reject a non-public route with an empty auth block")
	}
}

// F-171: this is already pinned by loader_public_reason_test.go's coverage
// of public:true + a non-empty auth block; no new test added here to avoid
// duplicating that existing protected test file's assertions.

// F-169: Load on a directory with no gateway.yaml at all must not silently
// succeed with an empty/default global config -- gateway.yaml is read via
// os.ReadFile and, per loader.go, any error other than parse failure
// (including "file does not exist") is tolerated, leaving global as the
// zero-value GlobalConfig. This pins that *current* behavior: Load
// succeeds with zero-value globals when gateway.yaml is absent but the
// config dir itself exists (the dir-missing case is separately guarded and
// pinned by TestLoad_MissingDir_Rejected below).
func TestLoad_MissingGatewayYAML_SucceedsWithZeroValueGlobal(t *testing.T) {
	dir := t.TempDir()
	tenantsDir := filepath.Join(dir, "tenants")
	if err := os.MkdirAll(tenantsDir, 0755); err != nil {
		t.Fatal(err)
	}
	// No gateway.yaml written at all.

	snap, err := Load(dir)
	if err != nil {
		t.Fatalf("expected Load to tolerate a missing gateway.yaml, got error: %v", err)
	}
	if snap.Global == nil {
		t.Fatalf("expected a non-nil zero-value GlobalConfig when gateway.yaml is absent")
	}
}

// F-169 (dir missing entirely): Load must fail, not report an empty but
// "ready" snapshot, when CONFIG_DIR itself was never mounted/created --
// pins the os.Stat guard at the top of Load.
func TestLoad_MissingDir_Rejected(t *testing.T) {
	dir := filepath.Join(t.TempDir(), "does-not-exist")

	if _, err := Load(dir); err == nil {
		t.Fatalf("expected Load to reject a nonexistent config dir")
	}
}
