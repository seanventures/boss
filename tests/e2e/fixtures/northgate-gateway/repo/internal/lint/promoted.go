package lint

import (
	"fmt"
	"net/url"
	"sort"
)

// PromotedHostViolation names one url/jwks_url field (by its YAML path and
// line) whose host is not in the explicit production allowlist.
type PromotedHostViolation struct {
	FieldPath string
	Value     string
	Host      string
	Line      int
}

// CheckPromotedHosts walks every url/jwks_url field in doc and rejects any
// whose host is not explicitly present in allowed. This is an allowlist
// (not a "staging" blocklist) specifically so an unmapped staging host
// survives promotion no matter what it is named -- a literal substring
// check like "contains staging" is trivially evaded by a staging issuer
// named anything else (e.g. qa-issuer.example); only an explicit map of
// known-good production hosts can catch every unmapped host.
func CheckPromotedHosts(doc *Doc, allowed map[string]bool) []PromotedHostViolation {
	fields := findURLFields(doc.Data, "")
	var out []PromotedHostViolation
	for _, f := range fields {
		host := hostOf(f.value)
		if allowed[host] {
			continue
		}
		out = append(out, PromotedHostViolation{
			FieldPath: f.path,
			Value:     f.value,
			Host:      host,
			Line:      doc.LineOf(f.value),
		})
	}
	sort.Slice(out, func(i, j int) bool { return out[i].Line < out[j].Line })
	return out
}

func hostOf(raw string) string {
	u, err := url.Parse(raw)
	if err != nil || u.Host == "" {
		return raw
	}
	return u.Host
}

type urlField struct {
	path  string
	value string
}

func findURLFields(node any, path string) []urlField {
	var out []urlField
	switch v := node.(type) {
	case map[string]any:
		for key, child := range v {
			childPath := key
			if path != "" {
				childPath = path + "." + key
			}
			if s, ok := child.(string); ok && (key == "url" || key == "jwks_url") {
				out = append(out, urlField{path: childPath, value: s})
				continue
			}
			out = append(out, findURLFields(child, childPath)...)
		}
	case []any:
		for i, item := range v {
			out = append(out, findURLFields(item, fmt.Sprintf("%s[%d]", path, i))...)
		}
	}
	return out
}
