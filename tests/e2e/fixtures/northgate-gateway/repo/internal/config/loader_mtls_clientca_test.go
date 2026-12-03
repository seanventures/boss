package config

import (
	"strings"
	"testing"
)

// P0: a route declaring auth.type: mtls but no auth.client_ca has no trust
// anchor at all for VerifyClientCert to check against -- Load must refuse
// to start serving that route rather than accept client certs with no
// chain-of-trust verification.
func TestLoad_MTLSRouteWithoutClientCA_Rejected(t *testing.T) {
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
      type: mtls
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
		t.Fatalf("expected Load to reject an mtls route with no client_ca configured")
	}
	if !strings.Contains(err.Error(), "client_ca") {
		t.Fatalf("expected error to mention client_ca, got: %v", err)
	}
}

// Sanity check: an mtls route WITH a client_ca loads successfully.
func TestLoad_MTLSRouteWithClientCA_Accepted(t *testing.T) {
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
      type: mtls
      client_ca: /etc/northgate/client-ca.pem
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
		t.Fatalf("expected an mtls route with client_ca configured to load, got: %v", err)
	}
}
