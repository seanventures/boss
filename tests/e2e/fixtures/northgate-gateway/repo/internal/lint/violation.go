package lint

// Violation is one rule firing against a document.
type Violation struct {
	RuleID   string `json:"rule_id"`
	Severity string `json:"severity"`
	Title    string `json:"title"`
	Why      string `json:"why"`
	Fix      string `json:"fix"`
	Line     int    `json:"line"`
	Fixable  string `json:"fixable"` // "never" or "mechanical"
}
