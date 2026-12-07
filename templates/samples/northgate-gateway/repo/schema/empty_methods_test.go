package schema

import "testing"

// Regression test for the finding: an empty "methods" array passed
// schema validation, while internal/proxy/router.go's methodAllowed
// treats an empty slice as "allow every method" -- letting a route
// intended for one method (e.g. read-only GET) forward any verb. The
// schema must reject methods: [] so such a route can never be shipped.
func TestValidate_EmptyMethods_Rejected(t *testing.T) {
	doc := map[string]any{
		"tenant":  "acme",
		"owner":   "Team Acme",
		"contact": "acme@example.com",
		"tier":    "standard",
		"routes": []any{
			map[string]any{
				"path":     "/v1/widgets",
				"methods":  []any{},
				"upstream": "acme-core",
				"public":   true,
			},
		},
		"upstreams": map[string]any{
			"acme-core": map[string]any{"url": "https://acme-core.internal.example"},
		},
	}

	if err := Validate(doc); err == nil {
		t.Fatal("expected Validate to reject an empty methods array, got nil error")
	}
}

func TestValidate_NonEmptyMethods_Accepted(t *testing.T) {
	doc := map[string]any{
		"tenant":  "acme",
		"owner":   "Team Acme",
		"contact": "acme@example.com",
		"tier":    "standard",
		"routes": []any{
			map[string]any{
				"path":     "/v1/widgets",
				"methods":  []any{"GET"},
				"upstream": "acme-core",
				"public":   true,
			},
		},
		"upstreams": map[string]any{
			"acme-core": map[string]any{"url": "https://acme-core.internal.example", "timeout_ms": 5000},
		},
	}

	if err := Validate(doc); err != nil {
		t.Fatalf("expected a route with a non-empty methods array to validate cleanly, got: %v", err)
	}
}
