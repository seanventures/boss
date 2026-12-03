package main

import (
	"os"
	"path/filepath"
	"testing"
)

// Regression test for the finding: directory validation processed every
// file in the directory, not just .yaml/.yml tenant files, so a README or
// other non-YAML file sitting alongside tenant configs would be parsed as
// YAML and blow up the run instead of being silently skipped.
func TestGwlint_Validate_Directory_SkipsNonYAMLFiles(t *testing.T) {
	bin := buildGwlint(t)

	dir := t.TempDir()
	goodTenant := `tenant: acme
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
    public: true
    public_reason: "Intentionally public catalog."
    rate_limit:
      rps: 10
      burst: 10
    max_body_bytes: 65536
upstreams:
  acme-core:
    url: "https://acme-core.internal.example"
    timeout_ms: 1000
`
	if err := os.WriteFile(filepath.Join(dir, "acme.yaml"), []byte(goodTenant), 0644); err != nil {
		t.Fatalf("write tenant fixture: %v", err)
	}
	// Not valid YAML-as-a-tenant-config at all; must be skipped, not
	// parsed and reported as a schema/parse error.
	readme := "# Tenant configs\n\nThis directory holds per-tenant onboarding YAML files.\n"
	if err := os.WriteFile(filepath.Join(dir, "README.md"), []byte(readme), 0644); err != nil {
		t.Fatalf("write README: %v", err)
	}

	stdout, stderr, code := runGwlint(t, bin, "validate", dir)
	if code != 0 {
		t.Fatalf("expected exit 0 validating a directory with a clean tenant file plus a README, got %d\nstdout=%s\nstderr=%s", code, stdout, stderr)
	}
}
