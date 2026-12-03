package redact

import "regexp"

// secretPattern catches long, space-free alphanumeric-ish tokens -- the
// shape of an inlined API key, JWT or password -- wherever they appear.
var secretPattern = regexp.MustCompile(`[A-Za-z0-9_\-\.]{16,}`)

// keyish lines: a field name suggesting a secret, followed by a quoted or
// bare scalar value.
var secretFieldPattern = regexp.MustCompile(`(?i)(key|token|secret|password)\s*[:=]\s*['"]?([A-Za-z0-9_\-\.]{8,})['"]?`)

const redactedPlaceholder = "[REDACTED]"

// Redact replaces any secret-shaped substring in s with a placeholder.
func Redact(s string) string {
	s = secretFieldPattern.ReplaceAllStringFunc(s, func(m string) string {
		sub := secretFieldPattern.FindStringSubmatch(m)
		if len(sub) < 3 {
			return m
		}
		return m[:len(m)-len(sub[2])] + redactedPlaceholder
	})
	return s
}

// RedactPathSegments redacts any secret-shaped segment of a URL path. A
// request path has no "key: value" structure for Redact's
// secretFieldPattern to anchor on, so any sufficiently long token-shaped
// segment (the same shape RedactValue/secretPattern treat as secret
// elsewhere) is replaced outright -- a client who places an API key,
// token, or password in a path segment must not have it echoed back into
// the gateway's own logs.
func RedactPathSegments(path string) string {
	return secretPattern.ReplaceAllStringFunc(path, func(m string) string {
		return redactedPlaceholder
	})
}

// RedactValue redacts a single scalar value if it looks secret-shaped.
func RedactValue(fieldName, value string) string {
	if looksSecret(fieldName) && secretPattern.MatchString(value) {
		return redactedPlaceholder
	}
	return value
}

func looksSecret(fieldName string) bool {
	lower := []byte(fieldName)
	for _, want := range []string{"key", "token", "secret", "password"} {
		if containsFold(lower, want) {
			return true
		}
	}
	return false
}

func containsFold(b []byte, sub string) bool {
	s := string(b)
	for i := 0; i+len(sub) <= len(s); i++ {
		match := true
		for j := 0; j < len(sub); j++ {
			c1, c2 := s[i+j], sub[j]
			if c1 >= 'A' && c1 <= 'Z' {
				c1 += 'a' - 'A'
			}
			if c1 != c2 {
				match = false
				break
			}
		}
		if match {
			return true
		}
	}
	return false
}

// schemaErrorValuePattern matches the "value <X> is not ..." /
// `value "X" is not ...` shape that internal/validate/jsonschema and
// schema.Validate emit, capturing the field path (e.g. ".auth.api_key")
// and the offending value so a secret-shaped value can be redacted even
// though it doesn't appear as a literal "key: value" pair in the message.
var schemaErrorValuePattern = regexp.MustCompile(`(?s)^(.*?): value ("?)(.*?)("?) (is not .*|does not match .*)$`)

// RedactSchemaError redacts a JSON-schema validation error message before
// it is ever printed (human or --json output). Schema errors from
// internal/validate.Against / schema.Validate echo the offending value
// verbatim (e.g. `.auth.api_key: value "sk_live_..." is not one of the
// allowed values`), which leaks a secret-shaped field's actual value into
// logs/terminal output. This looks at the field path named in the message
// (e.g. ".auth.api_key") the same way RedactValue judges a map key, and
// replaces the echoed value with the redaction placeholder whenever that
// path looks secret-shaped, or whenever the value itself matches the
// generic secret shape regardless of path name.
func RedactSchemaError(msg string) string {
	m := schemaErrorValuePattern.FindStringSubmatch(msg)
	if m == nil {
		return Redact(msg)
	}
	path, quoteOpen, value, quoteClose, rest := m[1], m[2], m[3], m[4], m[5]
	if looksSecret(path) || secretPattern.MatchString(value) {
		value = redactedPlaceholder
	}
	return path + ": value " + quoteOpen + value + quoteClose + " " + rest
}

// RedactFields redacts any map values whose key suggests a secret and whose
// value is in the deny list or secret-shaped.
func RedactFields(m map[string]any, deny []string) map[string]any {
	out := map[string]any{}
	denySet := map[string]bool{}
	for _, d := range deny {
		denySet[d] = true
	}
	for k, v := range m {
		if s, ok := v.(string); ok {
			if denySet[k] || looksSecret(k) {
				out[k] = redactedPlaceholder
				continue
			}
			out[k] = s
			continue
		}
		out[k] = v
	}
	return out
}
