package main

import (
	"fmt"
	"os"
	"strings"

	"northgate/internal/lint"
	"northgate/internal/redact"
	"northgate/schema"
)

func main() {
	args := os.Args[1:]
	if len(args) == 0 {
		usage()
		os.Exit(2)
	}

	switch args[0] {
	case "validate":
		runValidate(args[1:])
	case "--fix":
		runFix(args[1:])
	case "check-promoted":
		runCheckPromoted(args[1:])
	default:
		usage()
		os.Exit(2)
	}
}

func usage() {
	fmt.Fprintln(os.Stderr, "usage: gwlint validate <file|dir> [--json]")
	fmt.Fprintln(os.Stderr, "       gwlint --fix <file>")
	fmt.Fprintln(os.Stderr, "       gwlint check-promoted <file> --allow host1,host2,...")
}

// runCheckPromoted rejects a promoted tenant file whose url/jwks_url host
// is not explicitly named in --allow -- an allowlist of known production
// hosts, not a "staging" blocklist, so an unmapped staging host is caught
// no matter what it is named.
func runCheckPromoted(args []string) {
	var target, allowRaw string
	for i := 0; i < len(args); i++ {
		switch args[i] {
		case "--allow":
			i++
			if i < len(args) {
				allowRaw = args[i]
			}
		default:
			target = args[i]
		}
	}
	if target == "" || allowRaw == "" {
		usage()
		os.Exit(2)
	}
	allowed := map[string]bool{}
	for _, h := range strings.Split(allowRaw, ",") {
		h = strings.TrimSpace(h)
		if h != "" {
			allowed[h] = true
		}
	}

	doc, err := lint.LoadDoc(target)
	if err != nil {
		fmt.Fprintf(os.Stderr, "%s: %v\n", target, err)
		os.Exit(2)
	}

	violations := lint.CheckPromotedHosts(doc, allowed)
	if len(violations) == 0 {
		fmt.Printf("%s: every url/jwks_url host is an allowed production host\n", target)
		os.Exit(0)
	}
	for _, v := range violations {
		fmt.Fprintf(os.Stderr, "promote: %s:%d: %s is not an allowed production host (%s=%s)\n",
			target, v.Line, v.Host, v.FieldPath, v.Value)
	}
	os.Exit(1)
}

func runValidate(args []string) {
	jsonMode := false
	var target string
	for _, a := range args {
		if a == "--json" {
			jsonMode = true
			continue
		}
		target = a
	}
	if target == "" {
		usage()
		os.Exit(2)
	}

	files, err := collectYAMLFiles(target)
	if err != nil {
		fmt.Fprintf(os.Stderr, "error: %v\n", err)
		os.Exit(2)
	}

	exitCode := 0
	for _, f := range files {
		violations, err := lint.Validate(f)
		if err != nil {
			// A schema-validation error (internal/validate /
			// internal/schema) echoes the offending value verbatim in its
			// message, which can leak a secret-shaped field's actual value
			// (e.g. an inlined API key failing the auth.type enum check
			// adjacent to it) into stderr/CI logs. Redact before printing,
			// in both human and --json output.
			fmt.Fprintf(os.Stderr, "%s: %s\n", f, redact.RedactSchemaError(err.Error()))
			os.Exit(2)
		}
		if lint.HasBlockingViolation(violations) {
			exitCode = 1
		}
		if jsonMode {
			out, err := lint.JSONReport(f, violations)
			if err != nil {
				fmt.Fprintf(os.Stderr, "error: %v\n", err)
				os.Exit(2)
			}
			fmt.Println(out)
		} else {
			fmt.Print(lint.HumanReport(f, violations))
		}
	}
	os.Exit(exitCode)
}

func runFix(args []string) {
	if len(args) == 0 {
		usage()
		os.Exit(2)
	}
	target := args[0]

	doc, err := lint.LoadDoc(target)
	if err != nil {
		fmt.Fprintf(os.Stderr, "%s: %v\n", target, err)
		os.Exit(2)
	}

	fixedBytes, remaining := lint.Fix(doc)
	if err := os.WriteFile(target, fixedBytes, 0644); err != nil {
		fmt.Fprintf(os.Stderr, "write %s: %v\n", target, err)
		os.Exit(2)
	}

	// Fix only re-runs the lint rule checks (ValidateDoc), not schema
	// validation; a mechanical fix like quoting a bare scalar or prefixing
	// a path with /v1 can still leave the file schema-invalid (or a
	// pre-existing schema violation can survive the fix untouched). Without
	// this, --fix could report "no violations remain" for a file that
	// `gwlint validate` (which checks schema first) would immediately
	// reject with exit code 2 -- the two commands silently disagreeing
	// about whether the fixed file is actually usable.
	fixedDoc, loadErr := lint.LoadDoc(target)
	var schemaErr error
	if loadErr == nil {
		schemaErr = schema.Validate(fixedDoc.Data)
	} else {
		schemaErr = loadErr
	}

	if len(remaining) == 0 && schemaErr == nil {
		fmt.Printf("%s: fixed, no violations remain\n", target)
		os.Exit(0)
	}

	if len(remaining) > 0 {
		fmt.Printf("%s: fixed the mechanically-fixable rules; %d violation(s) need a human:\n", target, len(remaining))
		fmt.Print(lint.HumanReport(target, remaining))
	}
	if schemaErr != nil {
		fmt.Printf("%s: schema validation still fails after --fix and needs a human: %s\n", target, redact.RedactSchemaError(schemaErr.Error()))
	}
	fmt.Println("These were deliberately left for manual review (needs a human) because they are security-sensitive and must never be auto-fixed.")
	os.Exit(1)
}

func collectYAMLFiles(target string) ([]string, error) {
	info, err := os.Stat(target)
	if err != nil {
		return nil, err
	}
	if !info.IsDir() {
		return []string{target}, nil
	}
	entries, err := os.ReadDir(target)
	if err != nil {
		return nil, err
	}
	var out []string
	for _, e := range entries {
		if e.IsDir() {
			continue
		}
		name := e.Name()
		if !strings.HasSuffix(name, ".yaml") && !strings.HasSuffix(name, ".yml") {
			continue
		}
		out = append(out, target+"/"+name)
	}
	return out, nil
}
