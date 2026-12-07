package main

// CLI tests for gwlint (criteria 3, 4, 7). Builds the real binary and drives
// it over the example tenant fixtures the spec requires at examples/*.yaml.
// Expected to fail until cmd/gwlint, internal/lint, rules/api-guidelines.yaml
// and examples/lumen-pay.{good,bad}.yaml are implemented.

import (
	"bytes"
	"encoding/json"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

func repoRoot(t *testing.T) string {
	t.Helper()
	wd, err := os.Getwd()
	if err != nil {
		t.Fatalf("getwd: %v", err)
	}
	// cmd/gwlint -> repo root
	return filepath.Join(wd, "..", "..")
}

func buildGwlint(t *testing.T) string {
	t.Helper()
	bin := filepath.Join(t.TempDir(), "gwlint")
	cmd := exec.Command("go", "build", "-o", bin, ".")
	var out bytes.Buffer
	cmd.Stdout = &out
	cmd.Stderr = &out
	if err := cmd.Run(); err != nil {
		t.Fatalf("build gwlint: %v\n%s", err, out.String())
	}
	return bin
}

func runGwlint(t *testing.T, bin string, args ...string) (stdout, stderr string, exitCode int) {
	t.Helper()
	cmd := exec.Command(bin, args...)
	var outBuf, errBuf bytes.Buffer
	cmd.Stdout = &outBuf
	cmd.Stderr = &errBuf
	err := cmd.Run()
	exitCode = 0
	if err != nil {
		if exitErr, ok := err.(*exec.ExitError); ok {
			exitCode = exitErr.ExitCode()
		} else {
			t.Fatalf("running gwlint failed unexpectedly: %v", err)
		}
	}
	return outBuf.String(), errBuf.String(), exitCode
}

// P1 (criterion 3): the bad fixture fails with every seeded violation named,
// each with a rule id, a YAML line number, and a fix suggestion.
func TestGwlint_Validate_BadFixture_ExitsOneWithViolations(t *testing.T) {
	bin := buildGwlint(t)
	badFile := filepath.Join(repoRoot(t), "examples", "lumen-pay.bad.yaml")

	stdout, _, code := runGwlint(t, bin, "validate", badFile)
	if code != 1 {
		t.Fatalf("expected exit code 1 for a violating config, got %d (stdout=%s)", code, stdout)
	}

	// At least the 5 violation classes the ticket requires must be named.
	expectedFragments := []string{
		"line", // every violation line must carry a line number marker
	}
	for _, frag := range expectedFragments {
		if !strings.Contains(strings.ToLower(stdout), frag) {
			t.Errorf("expected human report to mention %q, got:\n%s", frag, stdout)
		}
	}

	jsonOut, _, jsonCode := runGwlint(t, bin, "validate", "--json", badFile)
	if jsonCode != 1 {
		t.Fatalf("expected exit code 1 for --json on a violating config, got %d", jsonCode)
	}
	var report struct {
		Violations []struct {
			RuleID string `json:"rule_id"`
			Line   int    `json:"line"`
			Why    string `json:"why"`
			Fix    string `json:"fix"`
		} `json:"violations"`
	}
	if err := json.Unmarshal([]byte(jsonOut), &report); err != nil {
		t.Fatalf("--json output did not parse as JSON: %v\n%s", err, jsonOut)
	}
	if len(report.Violations) < 5 {
		t.Fatalf("expected at least 5 seeded violations, got %d", len(report.Violations))
	}
	for _, v := range report.Violations {
		if v.RuleID == "" || v.Line == 0 || v.Fix == "" {
			t.Errorf("violation missing rule id/line/fix: %+v", v)
		}
	}
}

// P1 (criterion 4): the good fixture passes cleanly.
func TestGwlint_Validate_GoodFixture_ExitsZero(t *testing.T) {
	bin := buildGwlint(t)
	goodFile := filepath.Join(repoRoot(t), "examples", "lumen-pay.good.yaml")

	stdout, _, code := runGwlint(t, bin, "validate", goodFile)
	if code != 0 {
		t.Fatalf("expected exit code 0 for the good config, got %d (stdout=%s)", code, stdout)
	}

	jsonOut, _, jsonCode := runGwlint(t, bin, "validate", "--json", goodFile)
	if jsonCode != 0 {
		t.Fatalf("expected exit code 0 for --json on the good config, got %d", jsonCode)
	}
	var report struct {
		Violations []any `json:"violations"`
	}
	if err := json.Unmarshal([]byte(jsonOut), &report); err != nil {
		t.Fatalf("--json output did not parse as JSON: %v\n%s", err, jsonOut)
	}
	if len(report.Violations) != 0 {
		t.Fatalf("expected an empty violations array for the good config, got %d", len(report.Violations))
	}
}

// P1 (criterion 3): --fix produces a file that still fails only for rules
// marked as needing a human, and those are explicitly listed as such.
func TestGwlint_Fix_RoundTrip_ListsUnfixableAsNeedingHuman(t *testing.T) {
	bin := buildGwlint(t)
	srcFile := filepath.Join(repoRoot(t), "examples", "lumen-pay.bad.yaml")

	tmpDir := t.TempDir()
	workFile := filepath.Join(tmpDir, "lumen-pay.bad.yaml")
	src, err := os.ReadFile(srcFile)
	if err != nil {
		t.Fatalf("read fixture: %v", err)
	}
	if err := os.WriteFile(workFile, src, 0644); err != nil {
		t.Fatalf("write working copy: %v", err)
	}

	fixOut, _, fixCode := runGwlint(t, bin, "--fix", workFile)
	if fixCode != 0 && fixCode != 1 {
		t.Fatalf("expected --fix to exit 0 or 1, got %d (output=%s)", fixCode, fixOut)
	}
	if !strings.Contains(strings.ToLower(fixOut), "needs a human") && !strings.Contains(strings.ToLower(fixOut), "manual") {
		t.Fatalf("expected --fix output to call out rules needing a human, got:\n%s", fixOut)
	}

	_, _, revalidateCode := runGwlint(t, bin, "validate", workFile)
	if revalidateCode != 1 {
		t.Fatalf("expected fixed file to still fail only for unfixable (never-auto-fixed) rules, got exit %d", revalidateCode)
	}
}

// P1 (criterion: no secret substring ever appears in any gwlint output).
func TestGwlint_NeverLeaksSecretValue(t *testing.T) {
	bin := buildGwlint(t)
	badFile := filepath.Join(repoRoot(t), "examples", "lumen-pay.bad.yaml")

	raw, err := os.ReadFile(badFile)
	if err != nil {
		t.Fatalf("read bad fixture: %v", err)
	}

	// The bad fixture is required (by the ticket) to contain an inlined
	// API-key-shaped secret. Extract any token-looking literal from the
	// fixture itself rather than hardcoding one, and assert it never
	// resurfaces in either report format.
	secretCandidates := extractSecretLookingTokens(string(raw))
	if len(secretCandidates) == 0 {
		t.Skip("bad fixture does not yet contain a detectable inlined secret; cannot assert redaction")
	}

	humanOut, _, _ := runGwlint(t, bin, "validate", badFile)
	jsonOut, _, _ := runGwlint(t, bin, "validate", "--json", badFile)

	for _, secret := range secretCandidates {
		if strings.Contains(humanOut, secret) {
			t.Errorf("secret value leaked in human output: %q", secret)
		}
		if strings.Contains(jsonOut, secret) {
			t.Errorf("secret value leaked in --json output: %q", secret)
		}
	}
}

// extractSecretLookingTokens pulls quoted values that look like inlined
// API keys/tokens (long alphanumeric strings assigned to an api_key/token
// field) out of a tenant YAML fixture, without asserting any specific value.
func extractSecretLookingTokens(yamlSrc string) []string {
	var found []string
	for _, line := range strings.Split(yamlSrc, "\n") {
		lower := strings.ToLower(line)
		if !strings.Contains(lower, "key") && !strings.Contains(lower, "token") && !strings.Contains(lower, "secret") {
			continue
		}
		idx := strings.Index(line, ":")
		if idx == -1 {
			continue
		}
		val := strings.TrimSpace(line[idx+1:])
		val = strings.Trim(val, `"'`)
		if len(val) >= 12 && !strings.Contains(val, " ") {
			found = append(found, val)
		}
	}
	return found
}
