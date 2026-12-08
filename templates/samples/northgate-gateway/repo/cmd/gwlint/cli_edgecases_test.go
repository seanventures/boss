package main

// P2 coverage: CLI error paths and input validation that the P0/P1 tests in
// gwlint_test.go and validate_tenant_config_test.go don't exercise -- missing
// args, unknown subcommands, a nonexistent target file, and the check-promoted
// subcommand's own exit codes. Reuses buildGwlint/runGwlint/repoRoot from
// gwlint_test.go (same package).

import (
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"testing"
)

func TestGwlint_NoArgs_PrintsUsageAndExitsTwo(t *testing.T) {
	bin := buildGwlint(t)
	_, stderr, code := runGwlint(t, bin)
	if code != 2 {
		t.Fatalf("expected exit 2 with no args, got %d", code)
	}
	if stderr == "" {
		t.Fatalf("expected usage text on stderr, got empty")
	}
}

func TestGwlint_UnknownSubcommand_ExitsTwo(t *testing.T) {
	bin := buildGwlint(t)
	_, stderr, code := runGwlint(t, bin, "bogus-command")
	if code != 2 {
		t.Fatalf("expected exit 2 for an unknown subcommand, got %d", code)
	}
	if stderr == "" {
		t.Fatalf("expected usage text on stderr for an unknown subcommand, got empty")
	}
}

func TestGwlint_Validate_NoTarget_ExitsTwo(t *testing.T) {
	bin := buildGwlint(t)
	_, _, code := runGwlint(t, bin, "validate")
	if code != 2 {
		t.Fatalf("expected exit 2 when validate is given no target, got %d", code)
	}
}

func TestGwlint_Validate_NonexistentFile_ExitsTwoWithError(t *testing.T) {
	bin := buildGwlint(t)
	missing := filepath.Join(t.TempDir(), "does-not-exist.yaml")
	_, stderr, code := runGwlint(t, bin, "validate", missing)
	if code != 2 {
		t.Fatalf("expected exit 2 for a nonexistent file, got %d", code)
	}
	if stderr == "" {
		t.Fatalf("expected an error message on stderr for a nonexistent file, got empty")
	}
}

func TestGwlint_Fix_NoArgs_ExitsTwo(t *testing.T) {
	bin := buildGwlint(t)
	_, _, code := runGwlint(t, bin, "--fix")
	if code != 2 {
		t.Fatalf("expected exit 2 when --fix is given no target, got %d", code)
	}
}

func TestGwlint_CheckPromoted_MissingArgs_ExitsTwo(t *testing.T) {
	bin := buildGwlint(t)
	goodFile := filepath.Join(repoRoot(t), "examples", "lumen-pay.good.yaml")

	if _, _, code := runGwlint(t, bin, "check-promoted", goodFile); code != 2 {
		t.Fatalf("expected exit 2 for check-promoted with no --allow, got %d", code)
	}
	if _, _, code := runGwlint(t, bin, "check-promoted", "--allow", "example.com"); code != 2 {
		t.Fatalf("expected exit 2 for check-promoted with no target file, got %d", code)
	}
}

// P2 (API contract: check-promoted's own pass/fail status codes). The good
// fixture's url/jwks_url hosts are rejected when --allow doesn't name them
// (exit 1, with each host named on stderr) and accepted once it does (exit 0).
func TestGwlint_CheckPromoted_RejectsThenAcceptsOnceAllowed(t *testing.T) {
	bin := buildGwlint(t)
	goodFile := filepath.Join(repoRoot(t), "examples", "lumen-pay.good.yaml")

	_, stderr, code := runGwlint(t, bin, "check-promoted", goodFile, "--allow", "unrelated-host.example")
	if code != 1 {
		t.Fatalf("expected exit 1 when no configured host is allowed, got %d (stderr=%s)", code, stderr)
	}
	if stderr == "" {
		t.Fatalf("expected the rejected hosts to be named on stderr, got empty")
	}

	allowed := allowedHostsFor(t, goodFile)
	stdout, _, okCode := runGwlint(t, bin, "check-promoted", goodFile, "--allow", allowed)
	if okCode != 0 {
		t.Fatalf("expected exit 0 once every host is allowed, got %d (stdout=%s)", okCode, stdout)
	}

	// Independently confirm the checker actually named every one of those
	// hosts when none were allowed -- if it silently omitted a configured
	// host, the fixture would pass with an allowlist narrower than the
	// hosts it truly declares, and this guards against that.
	_, rejectStderr, rejectCode := runGwlint(t, bin, "check-promoted", goodFile, "--allow", "placeholder-that-matches-nothing.invalid")
	if rejectCode != 1 {
		t.Fatalf("expected exit 1 to enumerate hosts via stderr, got %d", rejectCode)
	}
	named := map[string]bool{}
	for _, line := range splitLines(rejectStderr) {
		if host := hostFromPromoteLine(line); host != "" {
			named[host] = true
		}
	}
	for _, host := range strings.Split(allowed, ",") {
		if !named[host] {
			t.Errorf("fixture declares host %q but check-promoted did not name it on stderr when rejecting; it may be silently omitted from the check", host)
		}
	}
}

// allowedHostsFor extracts every host from the url/jwks_url fields of file by
// reading and parsing the YAML directly -- independent of what the
// check-promoted checker itself reports, so a checker that silently omits a
// configured host cannot make this allowlist (and therefore the test) too
// narrow to catch it.
func allowedHostsFor(t *testing.T, file string) string {
	t.Helper()
	raw, err := os.ReadFile(file)
	if err != nil {
		t.Fatalf("read fixture: %v", err)
	}
	hostRe := regexp.MustCompile(`(?:url|jwks_url):\s*"?https?://([a-zA-Z0-9.-]+)`)
	matches := hostRe.FindAllStringSubmatch(string(raw), -1)
	hosts := map[string]bool{}
	for _, m := range matches {
		hosts[m[1]] = true
	}
	if len(hosts) == 0 {
		t.Fatalf("expected at least one url/jwks_url host in %s, found none", file)
	}
	joined := ""
	for h := range hosts {
		if joined != "" {
			joined += ","
		}
		joined += h
	}
	return joined
}

func splitLines(s string) []string {
	var out []string
	start := 0
	for i := 0; i < len(s); i++ {
		if s[i] == '\n' {
			out = append(out, s[start:i])
			start = i + 1
		}
	}
	if start < len(s) {
		out = append(out, s[start:])
	}
	return out
}

// hostFromPromoteLine parses "promote: <file>:<line>: <host> is not an
// allowed production host (<field>=<value>)" lines from runCheckPromoted.
func hostFromPromoteLine(line string) string {
	const marker = " is not an allowed production host"
	idx := indexOf(line, marker)
	if idx == -1 {
		return ""
	}
	prefix := line[:idx]
	lastColon := lastIndexOf(prefix, ": ")
	if lastColon == -1 {
		return ""
	}
	return prefix[lastColon+2:]
}

func indexOf(s, sub string) int {
	for i := 0; i+len(sub) <= len(s); i++ {
		if s[i:i+len(sub)] == sub {
			return i
		}
	}
	return -1
}

func lastIndexOf(s, sub string) int {
	last := -1
	for i := 0; i+len(sub) <= len(s); i++ {
		if s[i:i+len(sub)] == sub {
			last = i
		}
	}
	return last
}
