package config

import (
	"strings"
	"testing"
)

// P0: a jwks_url that isn't https:// can be tampered with in transit --
// an attacker on the network path can substitute their own signing key and
// forge tokens the gateway will then accept. Load must refuse such a
// tenant file outright, regardless of what gwlint (a separate CI step)
// would say about it.
func TestLoad_HTTPJWKSURL_Rejected(t *testing.T) {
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
      issuer: "https://issuer.acme.example"
      audience: "northgate"
      jwks_url: "http://issuer.acme.example/.well-known/jwks.json"
    rate_limit:
      rps: 10
      burst: 10
upstreams:
  acme-core:
    url: https://acme-core.internal.example
    timeout_ms: 1000
`
	dir := writeConfigDirWithTenant(t, tenant)

	_, err := Load(dir)
	if err == nil {
		t.Fatalf("expected Load to reject a non-https jwks_url")
	}
	if !strings.Contains(err.Error(), "jwks_url") || !strings.Contains(err.Error(), "https://") {
		t.Fatalf("expected a clear error mentioning jwks_url and https://, got: %v", err)
	}
}

// Sanity check: an https jwks_url loads fine (the schema/auth config is
// otherwise valid).
func TestLoad_HTTPSJWKSURL_Accepted(t *testing.T) {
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
      issuer: "https://issuer.acme.example"
      audience: "northgate"
      jwks_url: "https://issuer.acme.example/.well-known/jwks.json"
    rate_limit:
      rps: 10
      burst: 10
upstreams:
  acme-core:
    url: https://acme-core.internal.example
    timeout_ms: 1000
`
	dir := writeConfigDirWithTenant(t, tenant)

	if _, err := Load(dir); err != nil {
		t.Fatalf("expected an https jwks_url to load, got: %v", err)
	}
}
