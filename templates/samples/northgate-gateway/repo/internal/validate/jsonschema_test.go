package validate

import "testing"

func TestAgainst_RequiredFieldMissingFails(t *testing.T) {
	schema := map[string]any{
		"type":     "object",
		"required": []any{"amount"},
	}
	if err := Against(schema, []byte(`{}`)); err == nil {
		t.Fatalf("expected missing required field to fail")
	}
}

func TestAgainst_WrongTypeFails(t *testing.T) {
	schema := map[string]any{
		"type": "object",
		"properties": map[string]any{
			"amount": map[string]any{"type": "number"},
		},
	}
	if err := Against(schema, []byte(`{"amount":"not-a-number"}`)); err == nil {
		t.Fatalf("expected wrong type to fail")
	}
}

func TestAgainst_ValidBodyPasses(t *testing.T) {
	schema := map[string]any{
		"type":     "object",
		"required": []any{"amount"},
		"properties": map[string]any{
			"amount": map[string]any{"type": "number"},
		},
	}
	if err := Against(schema, []byte(`{"amount":42}`)); err != nil {
		t.Fatalf("expected valid body to pass, got: %v", err)
	}
}

func TestAgainst_InvalidJSONFails(t *testing.T) {
	if err := Against(map[string]any{"type": "object"}, []byte(`not json`)); err == nil {
		t.Fatalf("expected invalid JSON to fail")
	}
}
