package main

// Guards against any shipped config/tenants/*.yaml silently failing schema
// validation: schema_test.go only exercises lumen-pay.yaml by name, so a
// second tenant file that doesn't satisfy the schema's required fields
// could regress without any test noticing. This loops over every file in
// the directory instead of a single hard-coded name.

import (
	"path/filepath"
	"testing"
)

func TestGwlint_Schema_AcceptsEveryShippedTenantConfig(t *testing.T) {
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
			_, stderr, exitCode := runGwlint(t, bin, "validate", f)
			if exitCode == 2 {
				t.Fatalf("expected %s to not be rejected at the schema level, got exit 2, stderr=%s", f, stderr)
			}
		})
	}
}
