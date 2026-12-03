// Package schema loads schema/tenant.schema.json and validates a parsed
// tenant YAML document against it structurally (type/required/items), as
// distinct from gwlint's style/security rule checks.
package schema

import (
	_ "embed"
	"encoding/json"
	"fmt"
	"net/mail"
	"net/url"
	"regexp"
	"sort"
	"strings"
	"time"
	"unicode/utf8"
)

//go:embed tenant.schema.json
var schemaJSON []byte

func loadSchema() (map[string]any, error) {
	var m map[string]any
	if err := json.Unmarshal(schemaJSON, &m); err != nil {
		return nil, fmt.Errorf("parse schema: %w", err)
	}
	return m, nil
}

// Validate checks doc against schema/tenant.schema.json and returns a
// descriptive error naming the offending field on the first violation
// found, or nil if doc is structurally valid.
func Validate(doc map[string]any) error {
	root, err := loadSchema()
	if err != nil {
		return err
	}
	return validateNode(doc, root, root, "")
}

func resolveRef(ref string, root map[string]any) (map[string]any, error) {
	if !strings.HasPrefix(ref, "#/") {
		return nil, fmt.Errorf("unsupported $ref %q", ref)
	}
	var cur any = root
	for _, part := range strings.Split(ref[2:], "/") {
		m, ok := cur.(map[string]any)
		if !ok {
			return nil, fmt.Errorf("bad $ref %q", ref)
		}
		cur = m[part]
	}
	m, ok := cur.(map[string]any)
	if !ok {
		return nil, fmt.Errorf("$ref %q does not resolve to an object schema", ref)
	}
	return m, nil
}

func displayPath(path string) string {
	if path == "" {
		return "(root)"
	}
	return strings.TrimPrefix(path, ".")
}

func checkType(value any, t string) bool {
	switch t {
	case "object":
		_, ok := value.(map[string]any)
		return ok
	case "array":
		_, ok := value.([]any)
		return ok
	case "string":
		_, ok := value.(string)
		return ok
	case "boolean":
		_, ok := value.(bool)
		return ok
	case "integer":
		switch n := value.(type) {
		case int:
			return true
		case float64:
			return n == float64(int64(n))
		}
		return false
	case "number":
		switch value.(type) {
		case int, float64:
			return true
		}
		return false
	}
	return true
}

// numericValue extracts a float64 from a decoded JSON-schema or
// JSON-document value. Schema literals (parsed by encoding/json) and YAML
// document values (parsed by gopkg.in/yaml.v3) can surface an integer as
// either int or float64 depending on the decoder, so both are accepted.
func numericValue(v any) (float64, bool) {
	switch n := v.(type) {
	case float64:
		return n, true
	case int:
		return float64(n), true
	case int64:
		return float64(n), true
	}
	return 0, false
}

// checkFormat validates the handful of JSON-Schema "format" keywords this
// schema actually uses: email, uri and date. An unrecognized format is
// treated as unconstrained (no error) rather than rejecting the document
// for a format this validator doesn't know about.
func checkFormat(s, format string) error {
	switch format {
	case "email":
		_, err := mail.ParseAddress(s)
		return err
	case "uri":
		u, err := url.Parse(s)
		if err != nil {
			return err
		}
		if u.Scheme == "" || u.Host == "" {
			return fmt.Errorf("missing scheme or host")
		}
		return nil
	case "date":
		_, err := time.Parse("2006-01-02", s)
		return err
	default:
		return nil
	}
}

func validateNode(value any, node map[string]any, root map[string]any, path string) error {
	if ref, ok := node["$ref"].(string); ok {
		resolved, err := resolveRef(ref, root)
		if err != nil {
			return err
		}
		return validateNode(value, resolved, root, path)
	}

	if t, ok := node["type"].(string); ok {
		if !checkType(value, t) {
			return fmt.Errorf("%s: expected type %s, got %T", displayPath(path), t, value)
		}
	}

	if enumVals, ok := node["enum"].([]any); ok {
		match := false
		for _, e := range enumVals {
			if e == value {
				match = true
				break
			}
		}
		if !match {
			return fmt.Errorf("%s: value %v is not one of the allowed values", displayPath(path), value)
		}
	}

	if pattern, ok := node["pattern"].(string); ok {
		if s, ok2 := value.(string); ok2 {
			if re, err := regexp.Compile(pattern); err == nil && !re.MatchString(s) {
				return fmt.Errorf("%s: value %q does not match required pattern", displayPath(path), s)
			}
		}
	}

	if s, ok := value.(string); ok {
		runeLen := utf8.RuneCountInString(s)
		if minLen, ok := numericValue(node["minLength"]); ok && runeLen < int(minLen) {
			return fmt.Errorf("%s: value %q is shorter than the minimum length of %d", displayPath(path), s, int(minLen))
		}
		if maxLen, ok := numericValue(node["maxLength"]); ok && runeLen > int(maxLen) {
			return fmt.Errorf("%s: value %q is longer than the maximum length of %d", displayPath(path), s, int(maxLen))
		}
		if format, ok := node["format"].(string); ok {
			if err := checkFormat(s, format); err != nil {
				return fmt.Errorf("%s: value %q is not a valid %s: %w", displayPath(path), s, format, err)
			}
		}
	}

	if n, ok := numericValue(value); ok {
		if min, ok := numericValue(node["minimum"]); ok && n < min {
			return fmt.Errorf("%s: value %v is less than the minimum of %v", displayPath(path), value, min)
		}
		if max, ok := numericValue(node["maximum"]); ok && n > max {
			return fmt.Errorf("%s: value %v is greater than the maximum of %v", displayPath(path), value, max)
		}
	}

	switch val := value.(type) {
	case map[string]any:
		if required, ok := node["required"].([]any); ok {
			for _, r := range required {
				name, _ := r.(string)
				if _, exists := val[name]; !exists {
					return fmt.Errorf("%s: missing required field %q", displayPath(path), name)
				}
			}
		}
		props, _ := node["properties"].(map[string]any)
		addl, hasAddl := node["additionalProperties"].(map[string]any)
		keys := make([]string, 0, len(val))
		for k := range val {
			keys = append(keys, k)
		}
		sort.Strings(keys)
		for _, k := range keys {
			v := val[k]
			if propSchema, ok := props[k].(map[string]any); ok {
				if err := validateNode(v, propSchema, root, path+"."+k); err != nil {
					return err
				}
			} else if hasAddl {
				if err := validateNode(v, addl, root, path+"."+k); err != nil {
					return err
				}
			}
		}
	case []any:
		if minItems, ok := node["minItems"].(float64); ok && len(val) < int(minItems) {
			return fmt.Errorf("%s: array has %d item(s), expected at least %d", displayPath(path), len(val), int(minItems))
		}
		if items, ok := node["items"].(map[string]any); ok {
			for i, item := range val {
				if err := validateNode(item, items, root, fmt.Sprintf("%s[%d]", path, i)); err != nil {
					return err
				}
			}
		}
	}

	return nil
}
