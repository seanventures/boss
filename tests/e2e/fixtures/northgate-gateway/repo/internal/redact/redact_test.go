package redact

import "testing"

func TestRedactFields_DenyListedKeyRedacted(t *testing.T) {
	out := RedactFields(map[string]any{"merchant_id": "m-123", "customer_email": "a@example.com"}, []string{"customer_email"})
	if out["customer_email"] != redactedPlaceholder {
		t.Fatalf("expected deny-listed field to be redacted, got %v", out["customer_email"])
	}
	if out["merchant_id"] != "m-123" {
		t.Fatalf("expected non-deny-listed field to pass through unchanged, got %v", out["merchant_id"])
	}
}

func TestRedactFields_KeyShapedFieldNameRedactedEvenIfNotDenyListed(t *testing.T) {
	out := RedactFields(map[string]any{"api_key": "abcdef"}, nil)
	if out["api_key"] != redactedPlaceholder {
		t.Fatalf("expected a key-shaped field name to be redacted by default, got %v", out["api_key"])
	}
}

func TestRedactFields_NonStringValuesPassThrough(t *testing.T) {
	out := RedactFields(map[string]any{"count": 5}, nil)
	if out["count"] != 5 {
		t.Fatalf("expected non-string values to pass through unchanged, got %v", out["count"])
	}
}

func TestRedact_SecretFieldPatternRedactsInlineKeyValuePair(t *testing.T) {
	got := Redact(`api_key: "sk_live_abcdefghijklmnop"`)
	if got == `api_key: "sk_live_abcdefghijklmnop"` {
		t.Fatalf("expected an inlined key= value pair to be redacted, got %q", got)
	}
	if !containsSubstring(got, redactedPlaceholder) {
		t.Fatalf("expected redacted placeholder in output, got %q", got)
	}
}

func TestRedactValue_SecretShapedValueRedacted(t *testing.T) {
	if got := RedactValue("password", "averylongsecretvaluehere123"); got != redactedPlaceholder {
		t.Fatalf("expected a secret-shaped password value to be redacted, got %q", got)
	}
}

func TestRedactValue_NonSecretFieldNamePassesThrough(t *testing.T) {
	if got := RedactValue("merchant_id", "averylongsecretvaluehere123"); got != "averylongsecretvaluehere123" {
		t.Fatalf("expected a non-secret-named field to pass through unchanged, got %q", got)
	}
}

func containsSubstring(s, sub string) bool {
	for i := 0; i+len(sub) <= len(s); i++ {
		if s[i:i+len(sub)] == sub {
			return true
		}
	}
	return false
}
