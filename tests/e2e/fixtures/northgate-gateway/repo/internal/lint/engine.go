package lint

import (
	"path/filepath"
	"strings"

	"northgate/schema"
)

// Validate loads path, checks it against schema/tenant.schema.json (a
// structural failure is returned as err, caller should exit 2), then runs
// every lint rule against it. Schema is checked before rules so a
// structurally invalid doc never reaches rule evaluation.
func Validate(path string) (violations []Violation, err error) {
	doc, err := LoadDoc(path)
	if err != nil {
		return nil, err
	}
	if err := schema.Validate(doc.Data); err != nil {
		return nil, err
	}
	return ValidateDoc(doc), nil
}

func ValidateDoc(doc *Doc) []Violation {
	var out []Violation
	for _, r := range Rules() {
		out = append(out, r.Check(doc)...)
	}

	base := strings.TrimSuffix(filepath.Base(doc.Path), filepath.Ext(doc.Path))
	base = strings.TrimSuffix(base, ".good")
	base = strings.TrimSuffix(base, ".bad")
	id := getString(doc.Data, "tenant")
	if id != "" && id != base {
		out = append(out, v(ruleByID("tenant-id-matches-filename"), doc.LineOf("tenant:")))
	}

	return out
}

// HasBlockingViolation reports whether violations contains at least one
// error-severity finding. It is the single source of truth for "does this
// config block" shared by gwlint's CLI exit code and hot-reload's rejection
// gate (internal/config.lintTenantFile), so the two can never drift apart:
// warn-severity violations (e.g. missing description) are advisory and
// never block either path.
func HasBlockingViolation(violations []Violation) bool {
	for _, v := range violations {
		if v.Severity == "error" {
			return true
		}
	}
	return false
}
