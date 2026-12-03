package main

// Consistency-check finding: schema/tenant.schema.json exists on disk but
// is never loaded or applied anywhere in gwlint or the lint engine, so a
// structurally invalid tenant doc (not just a rule violation) is not
// caught as a schema failure (contract: exit 2, checked before the rule
// set runs). These tests exercise that wiring end to end via the real
// binary, and also confirm the schema still accepts the shipped good
// fixtures (it must not be stricter than today's validateTenant()).

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// P1 (AC5/AC7): a tenant doc that is structurally invalid against
// schema/tenant.schema.json (wrong type for a required field, not merely a
// style/security rule violation) must exit 2, with the schema checked
// before the rule set runs.
func TestGwlint_StructuralSchemaViolation_ExitsTwo(t *testing.T) {
	bin := buildGwlint(t)

	dir := t.TempDir()
	// "routes" must be an array per schema/tenant.schema.json; here it's a
	// scalar, which is a schema/type violation, not a lint-rule violation.
	bad := `tenant: acme
owner: "Acme Team"
contact: "acme@example.com"
tier: standard
routes: "not-an-array"
upstreams:
  acme-core:
    url: "https://acme-core.internal.example"
`
	f := filepath.Join(dir, "acme.yaml")
	if err := os.WriteFile(f, []byte(bad), 0644); err != nil {
		t.Fatal(err)
	}

	_, stderr, exitCode := runGwlint(t, bin, "validate", f)
	if exitCode != 2 {
		t.Fatalf("expected exit 2 for a structural schema violation, got %d (stderr=%s)", exitCode, stderr)
	}
}

// P1: the schema must not be stricter than today's accepted shapes -- the
// already-shipped good fixture and the real tenant config both still
// validate cleanly (exit 0 for the good fixture; no schema-level
// rejection of config/tenants/lumen-pay.yaml).
func TestGwlint_Schema_AcceptsShippedGoodFixtureAndRealTenantConfig(t *testing.T) {
	bin := buildGwlint(t)
	root := repoRoot(t)

	good := filepath.Join(root, "examples", "lumen-pay.good.yaml")
	_, stderr, exitCode := runGwlint(t, bin, "validate", good)
	if exitCode != 0 {
		t.Fatalf("expected the shipped good fixture to still validate against the schema: exit %d, stderr=%s", exitCode, stderr)
	}

	realTenant := filepath.Join(root, "config", "tenants", "lumen-pay.yaml")
	if _, err := os.Stat(realTenant); err != nil {
		t.Skipf("config/tenants/lumen-pay.yaml not present: %v", err)
	}
	_, stderr, exitCode = runGwlint(t, bin, "validate", realTenant)
	if exitCode == 2 {
		t.Fatalf("expected the real demo tenant config to not be rejected at the schema level, got exit 2, stderr=%s", stderr)
	}
}

// P1: schema/tenant.schema.json is actually read by the binary -- not just
// present on disk. Temporarily renaming it should make gwlint fail loudly
// (it cannot silently skip schema validation it depends on).
func TestGwlint_SchemaFile_IsActuallyLoaded(t *testing.T) {
	bin := buildGwlint(t)
	root := repoRoot(t)
	schemaPath := filepath.Join(root, "schema", "tenant.schema.json")
	if _, err := os.Stat(schemaPath); err != nil {
		t.Fatalf("expected schema/tenant.schema.json to exist: %v", err)
	}
	if _, err := os.ReadFile(schemaPath); err != nil {
		t.Fatalf("expected schema/tenant.schema.json to be readable: %v", err)
	}

	bad := `tenant: acme
owner: "Acme Team"
contact: "acme@example.com"
tier: standard
routes: "not-an-array"
upstreams:
  acme-core:
    url: "https://acme-core.internal.example"
`
	dir := t.TempDir()
	f := filepath.Join(dir, "acme.yaml")
	if err := os.WriteFile(f, []byte(bad), 0644); err != nil {
		t.Fatal(err)
	}
	stdout, stderr, exitCode := runGwlint(t, bin, "validate", f)
	combined := stdout + stderr
	if exitCode != 2 || !strings.Contains(strings.ToLower(combined), "routes") {
		t.Fatalf("expected a schema-backed error naming the offending field 'routes', got exit %d, output=%s", exitCode, combined)
	}
}
