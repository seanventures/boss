package config

import (
	"strings"
	"testing"
)

// F-105/F-103/F-107: a route with auth.type jwt/oauth2 but a non-https
// jwks_url, or a completely missing jwks_url, must be rejected at Load time.
// These pin the same guard exercised (for the "present but http://" case) by
// the existing loader_jwks_https_test.go, adding the oauth2 variant and the
// "missing entirely" variant.
func TestLoad_OAuth2HTTPJWKSURL_Rejected(t *testing.T) {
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
      type: oauth2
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
		t.Fatalf("expected Load to reject a non-https jwks_url for oauth2 routes")
	}
	if !strings.Contains(err.Error(), "jwks_url") {
		t.Fatalf("expected error mentioning jwks_url, got: %v", err)
	}
}

func TestLoad_MissingJWKSURL_Rejected(t *testing.T) {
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
		t.Fatalf("expected Load to reject a jwt route with no jwks_url at all")
	}
	if !strings.Contains(err.Error(), "jwks_url") {
		t.Fatalf("expected error mentioning jwks_url, got: %v", err)
	}
}
