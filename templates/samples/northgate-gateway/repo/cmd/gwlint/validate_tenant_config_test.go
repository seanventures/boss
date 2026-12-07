package main

// Tests for the task "Validate tenant config with gwlint": the exact CLI
// workflow the ticket runs -- `gwlint validate --json examples/lumen-pay.bad.yaml`
// must report violations (the recorded rejection), and `gwlint --fix` must then
// rewrite the file, producing a diff. These drive the real built binary over the
// shipped example fixtures. gwlint is a CLI, not a network service, so there is
// no /metrics endpoint to exercise here.
//
// Reuses buildGwlint/runGwlint/repoRoot from gwlint_test.go (same package).

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
)

// P0 (acceptance: validate the tenant config): running the exact ticket command
// `gwlint validate --json examples/lumen-pay.bad.yaml` must exit non-zero and
// return a parseable report whose every violation carries a rule id, a line
// number and a suggested fix -- the material gwlint records as the rejection.
type tenantValidateReport struct {
	Path       string `json:"path"`
	Violations []struct {
		RuleID   string `json:"rule_id"`
		Severity string `json:"severity"`
		Title    string `json:"title"`
		Why      string `json:"why"`
		Fix      string `json:"fix"`
		Line     int    `json:"line"`
		Fixable  string `json:"fixable"`
	} `json:"violations"`
}

// P0 (acceptance: the recorded rejection). Running the ticket's exact command
// twice against the frozen bad fixture must reproduce the same recorded
// rejection -- the same path and the same violations, each carrying a rule
// id, severity, title, why, fix and fixable value. This is the "before
// report" the PR records; it must be reproducible, not merely nonempty.
func TestValidateTenantConfig_BadFixture_JSONReportsFixableViolations(t *testing.T) {
	bin := buildGwlint(t)
	badFile := filepath.Join(repoRoot(t), "examples", "lumen-pay.bad.yaml")

	recordedOut, _, recordedCode := runGwlint(t, bin, "validate", "--json", badFile)
	if recordedCode == 0 {
		t.Fatalf("expected a non-zero exit for the bad tenant config, got 0 (stdout=%s)", recordedOut)
	}
	var recorded tenantValidateReport
	if err := json.Unmarshal([]byte(recordedOut), &recorded); err != nil {
		t.Fatalf("validate --json output did not parse as JSON: %v\n%s", err, recordedOut)
	}
	if len(recorded.Violations) == 0 {
		t.Fatalf("expected at least one violation to record as the rejection, got none")
	}
	if recorded.Path != badFile {
		t.Errorf("recorded rejection path = %q, want %q", recorded.Path, badFile)
	}
	for i, v := range recorded.Violations {
		if v.RuleID == "" {
			t.Errorf("violation %d missing rule_id (needed for the recorded report): %+v", i, v)
		}
		if v.Severity == "" {
			t.Errorf("violation %d missing severity: %+v", i, v)
		}
		if v.Title == "" {
			t.Errorf("violation %d missing title: %+v", i, v)
		}
		if v.Why == "" {
			t.Errorf("violation %d missing why: %+v", i, v)
		}
		if v.Fixable == "" {
			t.Errorf("violation %d missing fixable: %+v", i, v)
		}
		if v.Line <= 0 {
			t.Errorf("violation %d missing a valid line number: %+v", i, v)
		}
		if v.Fix == "" {
			t.Errorf("violation %d missing a suggested fix: %+v", i, v)
		}
	}

	// A fresh run against the same frozen fixture must reproduce the exact
	// recorded rejection -- same path, same violation count, same per-field
	// content for every violation in order.
	freshOut, _, freshCode := runGwlint(t, bin, "validate", "--json", badFile)
	if freshCode != recordedCode {
		t.Fatalf("fresh run exit code %d does not match recorded rejection exit code %d", freshCode, recordedCode)
	}
	var fresh tenantValidateReport
	if err := json.Unmarshal([]byte(freshOut), &fresh); err != nil {
		t.Fatalf("fresh validate --json output did not parse as JSON: %v\n%s", err, freshOut)
	}
	if fresh.Path != recorded.Path {
		t.Errorf("fresh report path = %q, want recorded path %q", fresh.Path, recorded.Path)
	}
	if len(fresh.Violations) != len(recorded.Violations) {
		t.Fatalf("fresh report has %d violations, recorded rejection has %d", len(fresh.Violations), len(recorded.Violations))
	}
	for i := range recorded.Violations {
		want := recorded.Violations[i]
		got := fresh.Violations[i]
		if got.RuleID != want.RuleID || got.Severity != want.Severity || got.Title != want.Title ||
			got.Why != want.Why || got.Fix != want.Fix || got.Line != want.Line || got.Fixable != want.Fixable {
			t.Errorf("fresh violation %d = %+v, want recorded %+v", i, got, want)
		}
	}
}

// P2 (acceptance: exact rejection content): the recorded "before" report must
// name the specific never-fixable findings this ticket's remediation
// addresses -- the admin surface, the inlined secret, the wildcard-CORS
// finding, the missing tenant-level rate limit and the missing pii_fields
// declaration -- each with the exact rule_id, fixability and line position
// of the offending line in the bad fixture, not merely "some violation,
// somewhere".
func TestValidateTenantConfig_BadFixture_RequiredRuleIDsFixabilityAndLines(t *testing.T) {
	bin := buildGwlint(t)
	badFile := filepath.Join(repoRoot(t), "examples", "lumen-pay.bad.yaml")

	jsonOut, _, code := runGwlint(t, bin, "validate", "--json", badFile)
	if code == 0 {
		t.Fatalf("expected a non-zero exit for the bad tenant config, got 0 (stdout=%s)", jsonOut)
	}

	type violation struct {
		RuleID  string `json:"rule_id"`
		Line    int    `json:"line"`
		Fixable string `json:"fixable"`
	}
	var report struct {
		Violations []violation `json:"violations"`
	}
	if err := json.Unmarshal([]byte(jsonOut), &report); err != nil {
		t.Fatalf("validate --json output did not parse as JSON: %v\n%s", err, jsonOut)
	}

	want := map[string]struct {
		line    int
		fixable string
	}{
		"no-inlined-secrets":                {17, "never"},
		"cors-no-wildcard-with-credentials": {20, "never"},
		"no-sensitive-paths-exposed":        {21, "never"},
		"tenant-rate-limit-required":        {1, "never"},
		"pii-fields-declared":               {5, "never"},
	}

	got := map[string]violation{}
	var ruleIDs []string
	for _, v := range report.Violations {
		got[v.RuleID] = v
		ruleIDs = append(ruleIDs, v.RuleID)
	}

	for ruleID, w := range want {
		g, ok := got[ruleID]
		if !ok {
			t.Errorf("expected the bad report to include rule_id %q, got rule IDs: %v", ruleID, ruleIDs)
			continue
		}
		if g.Line != w.line {
			t.Errorf("rule %q: expected line %d, got %d", ruleID, w.line, g.Line)
		}
		if g.Fixable != w.fixable {
			t.Errorf("rule %q: expected fixable %q, got %q", ruleID, w.fixable, g.Fixable)
		}
	}
}

// P1 (acceptance: --fix path): after recording the rejection, `gwlint --fix`
// on a working copy of the bad fixture must rewrite the file (producing the diff
// the PR carries) and exit 0 or 1 -- never crash. The test operates on a copy so
// it never mutates the committed fixture and is safe to run twice in a row.
func TestValidateTenantConfig_Fix_RewritesFileProducingDiff(t *testing.T) {
	bin := buildGwlint(t)
	srcFile := filepath.Join(repoRoot(t), "examples", "lumen-pay.bad.yaml")

	original, err := os.ReadFile(srcFile)
	if err != nil {
		t.Fatalf("read bad fixture: %v", err)
	}

	workFile := filepath.Join(t.TempDir(), "lumen-pay.bad.yaml")
	if err := os.WriteFile(workFile, original, 0644); err != nil {
		t.Fatalf("write working copy: %v", err)
	}

	_, _, fixCode := runGwlint(t, bin, "--fix", workFile)
	if fixCode != 0 && fixCode != 1 {
		t.Fatalf("expected --fix to exit 0 or 1, got %d", fixCode)
	}

	fixed, err := os.ReadFile(workFile)
	if err != nil {
		t.Fatalf("read fixed working copy: %v", err)
	}
	if string(fixed) == string(original) {
		t.Fatalf("expected --fix to rewrite the file (produce a diff), but content was unchanged")
	}
}
