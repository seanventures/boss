package lint

import (
	"os"
	"strings"
	"testing"
)

// TestReadmeRulebookTableNotStale fails if README.md's rulebook table (the
// content between the RULEBOOK:START/END markers) doesn't match what
// RulebookMarkdownTable would generate from the current rule set -- i.e.
// if someone edited rules/api-guidelines.yaml or rules.go without running
// `make docs`.
func TestReadmeRulebookTableNotStale(t *testing.T) {
	b, err := os.ReadFile("../../README.md")
	if err != nil {
		t.Fatalf("read README.md: %v", err)
	}
	want, err := RenderReadme(string(b))
	if err != nil {
		t.Fatalf("render expected README.md: %v", err)
	}
	if want != string(b) {
		t.Fatalf("README.md rulebook table is stale; run `make docs` to regenerate it")
	}
	if !strings.Contains(string(b), RulebookMarkdownTable()) {
		t.Fatalf("README.md does not contain the current rulebook table")
	}
}
