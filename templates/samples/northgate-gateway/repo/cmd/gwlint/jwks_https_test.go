package main

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// Golden test for the finding: a jwks_url served over plain http let an
// attacker on the network path substitute their own signing key, forging
// tokens the gateway would then accept. gwlint must flag this at error
// severity (exit code 1), the same way it flags an http:// upstream.
func TestGwlint_Validate_HTTPJWKSURL_Flagged(t *testing.T) {
	bin := buildGwlint(t)

	dir := t.TempDir()
	badFile := filepath.Join(dir, "acme.yaml")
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
    auth:
      type: jwt
      issuer: "https://issuer.example"
      audience: "acme-api"
      jwks_url: "http://issuer.example/.well-known/jwks.json"
    rate_limit:
      rps: 10
      burst: 10
upstreams:
  acme-core:
    url: "https://acme-core.internal.example"
    timeout_ms: 1000
`
	if err := os.WriteFile(badFile, []byte(tenant), 0644); err != nil {
		t.Fatalf("write fixture: %v", err)
	}

	stdout, _, code := runGwlint(t, bin, "validate", badFile)
	if code != 1 {
		t.Fatalf("expected exit code 1 for an http jwks_url, got %d (stdout=%s)", code, stdout)
	}
	if !strings.Contains(stdout, "jwks-https-required") {
		t.Fatalf("expected human report to mention jwks-https-required, got:\n%s", stdout)
	}
}
