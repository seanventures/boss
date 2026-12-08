package main

// Strengthens the FROZEN TestGwlint_Schema_AcceptsEveryShippedTenantConfig
// in schema_alltenants_test.go, which only asserts the shipped tenant
// configs aren't rejected at the schema level (exit code != 2). The actual
// requirement is stronger: every shipped config/tenants/*.yaml must pass
// `gwlint validate` completely cleanly -- exit code 0, meaning zero lint
// violations of any severity, not merely "not schema-invalid" (exit 1,
// warning/error-only, is not good enough for a file we ship as the
// reference example tenants).

import (
	"path/filepath"
	"testing"
)

func TestGwlint_ShippedTenantConfigs_ZeroViolations(t *testing.T) {
	bin := buildGwlint(t)
	root := repoRoot(t)

	matches, err := filepath.Glob(filepath.Join(root, "config", "tenants", "*.yaml"))
	if err != nil {
		t.Fatal(err)
	}
	if len(matches) == 0 {
		t.Skip("no tenant configs found under config/tenants")
	}
	for _, f := range matches {
		f := f
		t.Run(filepath.Base(f), func(t *testing.T) {
			stdout, stderr, exitCode := runGwlint(t, bin, "validate", f)
			if exitCode != 0 {
				t.Fatalf("expected %s to have zero lint violations (exit 0), got exit %d\nstdout=%s\nstderr=%s", f, exitCode, stdout, stderr)
			}
		})
	}
}
