package lint

import "testing"

// Regression test for the finding: a jwks_url served over plain http is
// trivially tamperable in transit (an attacker on the network path can
// substitute their own signing key and forge tokens this gateway will
// accept), yet nothing in the rulebook flagged it. jwks-https-required
// closes that gap.

func TestJWKSHTTPSRequired_HTTPURL_Flagged(t *testing.T) {
	doc := mustLoadDocFromString(t, `tenant: acme
owner: Team Acme
contact: acme@example.com
tier: standard
routes:
  - path: /v1/widgets
    methods: [GET]
    upstream: acme-core
    auth:
      type: jwt
      issuer: https://issuer.example
      audience: acme-api
      jwks_url: "http://issuer.example/.well-known/jwks.json"
upstreams:
  acme-core:
    url: https://acme-core.internal.example
`)
	violations := ValidateDoc(doc)
	found := false
	for _, v := range violations {
		if v.RuleID == "jwks-https-required" {
			found = true
			if v.Severity != "error" {
				t.Fatalf("expected jwks-https-required to be error severity, got %q", v.Severity)
			}
		}
	}
	if !found {
		t.Fatalf("expected jwks-https-required violation for an http jwks_url, got %+v", violations)
	}
}

func TestJWKSHTTPSRequired_HTTPSURL_NotFlagged(t *testing.T) {
	doc := mustLoadDocFromString(t, `tenant: acme
owner: Team Acme
contact: acme@example.com
tier: standard
routes:
  - path: /v1/widgets
    methods: [GET]
    upstream: acme-core
    auth:
      type: jwt
      issuer: https://issuer.example
      audience: acme-api
      jwks_url: "https://issuer.example/.well-known/jwks.json"
upstreams:
  acme-core:
    url: https://acme-core.internal.example
`)
	violations := ValidateDoc(doc)
	for _, v := range violations {
		if v.RuleID == "jwks-https-required" {
			t.Fatalf("did not expect jwks-https-required violation for an https jwks_url, got %+v", violations)
		}
	}
}
