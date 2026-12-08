package main

// Regression test for the finding: gwlint's schema-validation error path
// (internal/schema/schema.Validate, surfaced through internal/lint.Validate
// as a plain error) echoed the offending value verbatim, which leaks a
// secret-shaped field value into stderr/CI logs for any tenant file whose
// invalid field happens to look like a secret. Both human and --json output
// must redact it via internal/redact.

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// secretShapedValue looks like an inlined API key/token -- long,
// space-free, alphanumeric-ish -- and is deliberately placed where it will
// fail schema validation (auth.type only allows a fixed enum), so the
// schema error message would otherwise echo it verbatim.
const secretShapedValue = "fake_key_4242424242424242" // FAKE: not a real key of any service

func writeSecretShapedSchemaViolation(t *testing.T) string {
	t.Helper()
	dir := t.TempDir()
	f := filepath.Join(dir, "acme.yaml")
	tenant := `tenant: acme
owner: "Acme"
contact: "acme@example.com"
tier: standard
routes:
  - path: /v1/widgets
    methods: [GET]
    upstream: acme-core
    auth:
      type: "` + secretShapedValue + `"
upstreams:
  acme-core:
    url: "https://acme-core.internal.example"
    timeout_ms: 1000
`
	if err := os.WriteFile(f, []byte(tenant), 0644); err != nil {
		t.Fatal(err)
	}
	return f
}

func TestGwlint_SchemaError_RedactsSecretShapedValue_HumanOutput(t *testing.T) {
	bin := buildGwlint(t)
	f := writeSecretShapedSchemaViolation(t)

	stdout, stderr, exitCode := runGwlint(t, bin, "validate", f)
	if exitCode != 2 {
		t.Fatalf("expected a schema violation to exit 2, got %d (stdout=%s stderr=%s)", exitCode, stdout, stderr)
	}
	combined := stdout + stderr
	if strings.Contains(combined, secretShapedValue) {
		t.Fatalf("secret-shaped value leaked in human output: %q", combined)
	}
	if !strings.Contains(combined, "[REDACTED]") {
		t.Fatalf("expected a redaction placeholder in human output, got: %q", combined)
	}
}

func TestGwlint_SchemaError_RedactsSecretShapedValue_JSONOutput(t *testing.T) {
	bin := buildGwlint(t)
	f := writeSecretShapedSchemaViolation(t)

	stdout, stderr, exitCode := runGwlint(t, bin, "validate", "--json", f)
	if exitCode != 2 {
		t.Fatalf("expected a schema violation to exit 2 under --json too, got %d (stdout=%s stderr=%s)", exitCode, stdout, stderr)
	}
	combined := stdout + stderr
	if strings.Contains(combined, secretShapedValue) {
		t.Fatalf("secret-shaped value leaked in --json output: %q", combined)
	}
	if !strings.Contains(combined, "[REDACTED]") {
		t.Fatalf("expected a redaction placeholder in --json output, got: %q", combined)
	}
}
