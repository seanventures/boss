package lint

import "testing"

// Regression test for the finding: the partner-sensitive mTLS rule only
// checked that *some* route used auth.type: mtls, so a tenant could leave
// other routes bearer-only and still pass. Every route in a
// partner-sensitive tenant must require mTLS, including routes marked
// public: true -- partner-sensitive data exposure is not something a
// route-level public flag can opt out of; see
// TestMTLSRequiredPartnerSensitive_PublicRouteNotExempt_Flagged below.

func TestMTLSRequiredPartnerSensitive_OneRouteNotMTLS_Flagged(t *testing.T) {
	doc := mustLoadDocFromString(t, `tenant: acme
owner: Team Acme
contact: acme@example.com
tier: partner-sensitive
routes:
  - path: /v1/widgets
    methods: [GET]
    upstream: acme-core
    auth:
      type: mtls
      client_ca: /etc/ca.pem
  - path: /v1/orders
    methods: [GET]
    upstream: acme-core
    auth:
      type: jwt
      issuer: https://issuer.example
      audience: acme-api
upstreams:
  acme-core:
    url: https://acme-core.internal.example
`)
	violations := ValidateDoc(doc)
	found := false
	for _, v := range violations {
		if v.RuleID == "mtls-required-partner-sensitive" {
			found = true
		}
	}
	if !found {
		t.Fatalf("expected mtls-required-partner-sensitive violation when one non-public route is not mTLS, got %+v", violations)
	}
}

// A route explicitly marked public: true (with a stated public_reason) is
// a deliberate, reviewed decision to skip bearer/jwt auth -- auth-required
// already allows this -- but partner-sensitive tier is a tenant-wide
// property, not a per-route one: a public route in a partner-sensitive
// tenant is still reachable by anyone on the internet, so it must still be
// flagged for lacking mTLS rather than silently exempted.
func TestMTLSRequiredPartnerSensitive_PublicRouteNotExempt_Flagged(t *testing.T) {
	doc := mustLoadDocFromString(t, `tenant: acme
owner: Team Acme
contact: acme@example.com
tier: partner-sensitive
routes:
  - path: /v1/widgets
    methods: [GET]
    upstream: acme-core
    auth:
      type: mtls
      client_ca: /etc/ca.pem
  - path: /v1/orders
    methods: [GET]
    upstream: acme-core
    public: true
    public_reason: "status page, no sensitive data"
upstreams:
  acme-core:
    url: https://acme-core.internal.example
`)
	violations := ValidateDoc(doc)
	found := false
	for _, v := range violations {
		if v.RuleID == "mtls-required-partner-sensitive" {
			found = true
		}
	}
	if !found {
		t.Fatalf("expected mtls-required-partner-sensitive violation for a public route in a partner-sensitive tenant, got %+v", violations)
	}
}

func TestMTLSRequiredPartnerSensitive_AllRoutesMTLS_NotFlagged(t *testing.T) {
	doc := mustLoadDocFromString(t, `tenant: acme
owner: Team Acme
contact: acme@example.com
tier: partner-sensitive
routes:
  - path: /v1/widgets
    methods: [GET]
    upstream: acme-core
    auth:
      type: mtls
      client_ca: /etc/ca.pem
  - path: /v1/orders
    methods: [GET]
    upstream: acme-core
    auth:
      type: mtls
      client_ca: /etc/ca.pem
upstreams:
  acme-core:
    url: https://acme-core.internal.example
`)
	violations := ValidateDoc(doc)
	for _, v := range violations {
		if v.RuleID == "mtls-required-partner-sensitive" {
			t.Fatalf("did not expect mtls-required-partner-sensitive violation when all routes are mTLS, got %+v", violations)
		}
	}
}
