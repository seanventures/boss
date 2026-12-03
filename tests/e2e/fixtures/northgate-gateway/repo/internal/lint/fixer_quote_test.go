package lint

import (
	"strings"
	"testing"
)

// Regression test for the finding: --fix rewrote an unquoted
// "url: http://..." line by inserting only an opening quote, producing
// invalid/dangling-quote YAML and leaving upstream-https-required reported
// as still remaining. The fix must produce a validly quoted https URL.
func TestFix_UnquotedHTTPURL_ProducesValidQuotedHTTPS(t *testing.T) {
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
    url: http://acme-core.internal.example
`)

	fixed, remaining := Fix(doc)

	reparsed, err := parseYAMLBytes(fixed)
	if err != nil {
		t.Fatalf("fixed output is not valid YAML: %v\n%s", err, fixed)
	}
	upstreams, _ := reparsed["upstreams"].(map[string]any)
	acme, _ := upstreams["acme-core"].(map[string]any)
	url, _ := acme["url"].(string)
	if url != "https://acme-core.internal.example" {
		t.Fatalf("expected url to be rewritten to https://acme-core.internal.example, got %q\nfixed:\n%s", url, fixed)
	}

	for _, v := range remaining {
		if v.RuleID == "upstream-https-required" {
			t.Fatalf("expected upstream-https-required to be resolved by --fix, still remaining: %+v", v)
		}
	}
}

// Regression test for the finding: --fix did not account for a trailing
// inline YAML comment after the http:// URL (e.g. "url: http://foo #
// comment"), so the comment text got swallowed into the quoted URL value
// (or the line failed to match the fixer's regex at all). The fix must
// quote only the URL portion and preserve the comment after it.
func TestFix_UnquotedHTTPURLWithTrailingComment_QuotesOnlyURL(t *testing.T) {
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
    url: http://acme-core.internal.example # TODO: switch to prod
`)

	fixed, remaining := Fix(doc)

	reparsed, err := parseYAMLBytes(fixed)
	if err != nil {
		t.Fatalf("fixed output is not valid YAML: %v\n%s", err, fixed)
	}
	upstreams, _ := reparsed["upstreams"].(map[string]any)
	acme, _ := upstreams["acme-core"].(map[string]any)
	url, _ := acme["url"].(string)
	if url != "https://acme-core.internal.example" {
		t.Fatalf("expected url to be rewritten to https://acme-core.internal.example (comment stripped from the value), got %q\nfixed:\n%s", url, fixed)
	}
	if !strings.Contains(string(fixed), "# TODO: switch to prod") {
		t.Fatalf("expected the trailing comment to be preserved, fixed:\n%s", fixed)
	}

	for _, v := range remaining {
		if v.RuleID == "upstream-https-required" {
			t.Fatalf("expected upstream-https-required to be resolved by --fix, still remaining: %+v", v)
		}
	}
}
