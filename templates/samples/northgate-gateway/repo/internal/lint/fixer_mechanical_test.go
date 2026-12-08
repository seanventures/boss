package lint

import "testing"

// Round-trip tests for the mechanical fixes the rulebook marks fixable:
// versioned-base-path (prefix an unversioned path with /v1), kebab-case-path
// (rewrite path segments to kebab-case) and timeout-within-bounds (clamp
// upstream timeout_ms to [100, 30000]). Each asserts both that the
// violation is actually resolved and that the output re-parses as valid
// YAML with the expected value.

func TestFix_UnversionedPath_PrefixedWithV1(t *testing.T) {
	doc := mustLoadDocFromString(t, `tenant: acme
owner: Team Acme
contact: acme@example.com
tier: standard
rate_limit:
  rps: 10
  burst: 10
routes:
  - path: /widgets
    methods: [GET]
    upstream: acme-core
    public: true
    public_reason: "test"
    rate_limit:
      rps: 10
      burst: 10
    max_body_bytes: 1048576
upstreams:
  acme-core:
    url: "https://acme-core.internal.example"
    timeout_ms: 1000
`)

	fixed, remaining := Fix(doc)

	reparsed, err := parseYAMLBytes(fixed)
	if err != nil {
		t.Fatalf("fixed output is not valid YAML: %v\n%s", err, fixed)
	}
	routes, _ := reparsed["routes"].([]any)
	if len(routes) != 1 {
		t.Fatalf("expected exactly one route, got %d", len(routes))
	}
	route, _ := routes[0].(map[string]any)
	path, _ := route["path"].(string)
	if path != "/v1/widgets" {
		t.Fatalf("expected path to be prefixed to /v1/widgets, got %q\nfixed:\n%s", path, fixed)
	}

	for _, v := range remaining {
		if v.RuleID == "versioned-base-path" {
			t.Fatalf("expected versioned-base-path to be resolved by --fix, still remaining: %+v", v)
		}
	}
}

func TestFix_NonKebabCasePath_RewrittenToKebabCase(t *testing.T) {
	doc := mustLoadDocFromString(t, `tenant: acme
owner: Team Acme
contact: acme@example.com
tier: standard
rate_limit:
  rps: 10
  burst: 10
routes:
  - path: /v1/payment_methods
    methods: [GET]
    upstream: acme-core
    public: true
    public_reason: "test"
    rate_limit:
      rps: 10
      burst: 10
    max_body_bytes: 1048576
upstreams:
  acme-core:
    url: "https://acme-core.internal.example"
    timeout_ms: 1000
`)

	fixed, remaining := Fix(doc)

	reparsed, err := parseYAMLBytes(fixed)
	if err != nil {
		t.Fatalf("fixed output is not valid YAML: %v\n%s", err, fixed)
	}
	routes, _ := reparsed["routes"].([]any)
	route, _ := routes[0].(map[string]any)
	path, _ := route["path"].(string)
	if path != "/v1/payment-methods" {
		t.Fatalf("expected path to be rewritten to kebab-case /v1/payment-methods, got %q\nfixed:\n%s", path, fixed)
	}

	for _, v := range remaining {
		if v.RuleID == "kebab-case-path" {
			t.Fatalf("expected kebab-case-path to be resolved by --fix, still remaining: %+v", v)
		}
	}
}

func TestFix_TimeoutTooHigh_ClampedToMax(t *testing.T) {
	doc := mustLoadDocFromString(t, `tenant: acme
owner: Team Acme
contact: acme@example.com
tier: standard
rate_limit:
  rps: 10
  burst: 10
routes:
  - path: /v1/widgets
    methods: [GET]
    upstream: acme-core
    public: true
    public_reason: "test"
    rate_limit:
      rps: 10
      burst: 10
    max_body_bytes: 1048576
upstreams:
  acme-core:
    url: "https://acme-core.internal.example"
    timeout_ms: 999999
`)

	fixed, remaining := Fix(doc)

	reparsed, err := parseYAMLBytes(fixed)
	if err != nil {
		t.Fatalf("fixed output is not valid YAML: %v\n%s", err, fixed)
	}
	upstreams, _ := reparsed["upstreams"].(map[string]any)
	acme, _ := upstreams["acme-core"].(map[string]any)
	timeout, _ := acme["timeout_ms"].(int)
	if timeout != 30000 {
		t.Fatalf("expected timeout_ms to be clamped to 30000, got %v\nfixed:\n%s", acme["timeout_ms"], fixed)
	}

	for _, v := range remaining {
		if v.RuleID == "timeout-within-bounds" {
			t.Fatalf("expected timeout-within-bounds to be resolved by --fix, still remaining: %+v", v)
		}
	}
}

func TestFix_TimeoutTooLow_ClampedToMin(t *testing.T) {
	doc := mustLoadDocFromString(t, `tenant: acme
owner: Team Acme
contact: acme@example.com
tier: standard
rate_limit:
  rps: 10
  burst: 10
routes:
  - path: /v1/widgets
    methods: [GET]
    upstream: acme-core
    public: true
    public_reason: "test"
    rate_limit:
      rps: 10
      burst: 10
    max_body_bytes: 1048576
upstreams:
  acme-core:
    url: "https://acme-core.internal.example"
    timeout_ms: 5
`)

	fixed, remaining := Fix(doc)

	reparsed, err := parseYAMLBytes(fixed)
	if err != nil {
		t.Fatalf("fixed output is not valid YAML: %v\n%s", err, fixed)
	}
	upstreams, _ := reparsed["upstreams"].(map[string]any)
	acme, _ := upstreams["acme-core"].(map[string]any)
	timeout, _ := acme["timeout_ms"].(int)
	if timeout != 100 {
		t.Fatalf("expected timeout_ms to be clamped to 100, got %v\nfixed:\n%s", acme["timeout_ms"], fixed)
	}

	for _, v := range remaining {
		if v.RuleID == "timeout-within-bounds" {
			t.Fatalf("expected timeout-within-bounds to be resolved by --fix, still remaining: %+v", v)
		}
	}
}
