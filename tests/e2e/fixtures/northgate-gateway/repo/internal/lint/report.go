package lint

import (
	"encoding/json"
	"fmt"
	"sort"
	"strings"

	"northgate/internal/redact"
)

// lessViolation is a total ordering over violations: primarily by line, then
// by rule id, title and fix. The extra keys make the order fully deterministic
// when several violations share a line (e.g. a route missing both a rate limit
// and a body cap), so the recorded "before" report is byte-for-byte
// reproducible across runs rather than depending on map iteration order.
func lessViolation(a, b Violation) bool {
	if a.Line != b.Line {
		return a.Line < b.Line
	}
	if a.RuleID != b.RuleID {
		return a.RuleID < b.RuleID
	}
	if a.Title != b.Title {
		return a.Title < b.Title
	}
	return a.Fix < b.Fix
}

// HumanReport renders violations as a readable, redacted report.
func HumanReport(path string, violations []Violation) string {
	sorted := append([]Violation{}, violations...)
	sort.Slice(sorted, func(i, j int) bool { return lessViolation(sorted[i], sorted[j]) })

	var sb strings.Builder
	if len(sorted) == 0 {
		fmt.Fprintf(&sb, "%s: no violations found\n", path)
		return sb.String()
	}
	fmt.Fprintf(&sb, "%s: %d violation(s)\n", path, len(sorted))
	for _, viol := range sorted {
		fmt.Fprintf(&sb, "  [%s] line %d: %s\n", strings.ToUpper(viol.Severity), viol.Line, redact.Redact(viol.Title))
		fmt.Fprintf(&sb, "    rule: %s\n", viol.RuleID)
		fmt.Fprintf(&sb, "    why: %s\n", redact.Redact(viol.Why))
		fmt.Fprintf(&sb, "    fix: %s\n", redact.Redact(viol.Fix))
	}
	return sb.String()
}

type jsonReport struct {
	Path       string      `json:"path"`
	Violations []Violation `json:"violations"`
}

// JSONReport renders violations as structured, redacted JSON.
func JSONReport(path string, violations []Violation) (string, error) {
	redacted := make([]Violation, len(violations))
	for i, viol := range violations {
		viol.Title = redact.Redact(viol.Title)
		viol.Why = redact.Redact(viol.Why)
		viol.Fix = redact.Redact(viol.Fix)
		redacted[i] = viol
	}
	sort.Slice(redacted, func(i, j int) bool { return lessViolation(redacted[i], redacted[j]) })
	b, err := json.MarshalIndent(jsonReport{Path: path, Violations: redacted}, "", "  ")
	if err != nil {
		return "", err
	}
	return string(b), nil
}
