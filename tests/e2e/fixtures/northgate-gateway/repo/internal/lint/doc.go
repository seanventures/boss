package lint

import (
	"fmt"
	"os"
	"strings"

	"gopkg.in/yaml.v3"
)

// Doc is a tenant YAML file loaded generically (not tied to the gateway's
// strict runtime schema), plus its raw lines for line-number reporting.
type Doc struct {
	Path  string
	Raw   []byte
	Lines []string
	Data  map[string]any
}

func LoadDoc(path string) (*Doc, error) {
	raw, err := os.ReadFile(path)
	if err != nil {
		return nil, fmt.Errorf("read %s: %w", path, err)
	}
	data, err := parseYAMLBytes(raw)
	if err != nil {
		return nil, err
	}
	return &Doc{
		Path:  path,
		Raw:   raw,
		Lines: strings.Split(string(raw), "\n"),
		Data:  data,
	}, nil
}

func parseYAMLBytes(raw []byte) (map[string]any, error) {
	var data map[string]any
	if err := yaml.Unmarshal(raw, &data); err != nil {
		return nil, fmt.Errorf("invalid yaml: %w", err)
	}
	return data, nil
}

// LineOf returns the 1-based line number of the first line containing
// needle, or 1 if not found. A --fix pass can quote a bare scalar (e.g.
// `path: /admin` -> `path: "/admin"`) without changing the value ValidateDoc
// re-derives from the re-parsed YAML, so a plain Contains against the exact
// unquoted needle would silently miss the (now-quoted) line and fall back to
// the useless default of line 1. Also match with each line's double quotes
// stripped so the lookup is robust to that quoting either way.
func (d *Doc) LineOf(needle string) int {
	if line := d.LineOfOrZero(needle); line != 0 {
		return line
	}
	return 1
}

// LineOfOrZero is LineOf without the line-1 fallback, so a caller can tell
// "not found" apart from "found on line 1" and try an alternate needle.
func (d *Doc) LineOfOrZero(needle string) int {
	for i, line := range d.Lines {
		if lineMatchesNeedle(line, needle) {
			return i + 1
		}
	}
	return 0
}

// lineMatchesNeedle reports whether line contains needle anchored so that a
// path-shaped needle (e.g. "path: /v1/admin") can't match a line whose path
// merely has that needle as a prefix of a longer segment (e.g.
// "path: /v1/admin-tools"): the character immediately following the
// matched needle in the line, if any, must not be a path/identifier
// character that would make it part of a longer token or path segment.
func lineMatchesNeedle(line, needle string) bool {
	for _, candidate := range []string{line, strings.ReplaceAll(line, `"`, "")} {
		idx := strings.Index(candidate, needle)
		if idx < 0 {
			continue
		}
		end := idx + len(needle)
		if end >= len(candidate) {
			return true
		}
		next := candidate[end]
		// A trailing path/identifier character (letter, digit, '-', '_',
		// '/') directly after the needle means it's a prefix of a longer
		// segment/token, not an exact match -- e.g. needle "/v1/admin"
		// must not match "/v1/admin-tools".
		if isPathBoundaryChar(next) {
			return true
		}
	}
	return false
}

func isPathBoundaryChar(b byte) bool {
	switch {
	case b >= 'a' && b <= 'z', b >= 'A' && b <= 'Z', b >= '0' && b <= '9', b == '-', b == '_', b == '/':
		return false
	default:
		return true
	}
}

func (d *Doc) routes() []map[string]any {
	raw, _ := d.Data["routes"].([]any)
	var out []map[string]any
	for _, r := range raw {
		if m, ok := r.(map[string]any); ok {
			out = append(out, m)
		}
	}
	return out
}

func getString(m map[string]any, key string) string {
	if v, ok := m[key].(string); ok {
		return v
	}
	return ""
}

func getBool(m map[string]any, key string) bool {
	if v, ok := m[key].(bool); ok {
		return v
	}
	return false
}

func getMap(m map[string]any, key string) map[string]any {
	if v, ok := m[key].(map[string]any); ok {
		return v
	}
	return nil
}

func getStringList(m map[string]any, key string) []string {
	raw, _ := m[key].([]any)
	var out []string
	for _, v := range raw {
		if s, ok := v.(string); ok {
			out = append(out, s)
		}
	}
	return out
}

func getInt(m map[string]any, key string) int {
	switch v := m[key].(type) {
	case int:
		return v
	case float64:
		return int(v)
	}
	return 0
}
