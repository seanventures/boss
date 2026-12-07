package lint

import (
	"regexp"
	"strconv"
	"strings"
)

// withLines applies f to every line of text independently and rejoins the
// result, for fixes that only ever need to look at one line at a time.
func withLines(text string, f func(line string) string) string {
	lines := strings.Split(text, "\n")
	for i, l := range lines {
		lines[i] = f(l)
	}
	return strings.Join(lines, "\n")
}

var nonKebabRun = regexp.MustCompile(`[^a-z0-9-]+`)

// kebabCasePath lowercases each segment of path and collapses any run of
// non-kebab characters (underscores, camelCase boundaries once lowercased,
// spaces, etc.) into a single hyphen. Path parameter segments (":id",
// "{id}") are left untouched since they aren't a style violation.
func kebabCasePath(path string) string {
	segs := strings.Split(path, "/")
	for i, seg := range segs {
		if seg == "" || strings.HasPrefix(seg, ":") || strings.HasPrefix(seg, "{") {
			continue
		}
		lower := strings.ToLower(seg)
		kebab := nonKebabRun.ReplaceAllString(lower, "-")
		kebab = strings.Trim(kebab, "-")
		segs[i] = kebab
	}
	return strings.Join(segs, "/")
}

// Fix applies every mechanically-fixable rule it can to doc's raw text and
// re-validates. It returns the fixed bytes and the violations that remain
// (every one of which is, by construction, fixable == "never").
func Fix(doc *Doc) (fixed []byte, remaining []Violation) {
	text := string(doc.Raw)

	// upstream-https-required: rewrite http:// -> https:// in url: lines,
	// quoting the full value so the result is valid YAML (a bare opening
	// quote with no matching close corrupts the line and leaves the
	// original violation reported as still remaining). The URL may be
	// followed by a trailing inline YAML comment (e.g. `url: http://foo #
	// comment`); only the URL portion is quoted, and the comment (if any)
	// is preserved verbatim after it.
	httpURL := regexp.MustCompile(`(?m)^(\s*url:\s*)"?(http://[^"\s#]*)"?[ \t]*(#.*)?$`)
	text = httpURL.ReplaceAllStringFunc(text, func(line string) string {
		m := httpURL.FindStringSubmatch(line)
		rest := strings.TrimPrefix(m[2], "http://")
		out := m[1] + `"https://` + rest + `"`
		if m[3] != "" {
			out += " " + m[3]
		}
		return out
	})

	// rate-limit-required: clamp an existing inline flow-map rate_limit
	// (e.g. `rate_limit: {rps: 0, burst: 99999}`) in place first -- the
	// block-form clamp below only looks at separate `rps:`/`burst:` lines,
	// so a valid inline map would otherwise survive --fix unchanged and be
	// reported as needing a human even though its bounds are mechanically
	// fixable.
	text = withLines(text, clampInlineRateLimit)

	// rate-limit-required: append a default rate_limit block to any route
	// that has none. Done per-route by re-running validate between passes
	// since inserting YAML by text-splice is line-sensitive.
	text = insertMissingRateLimits(text)

	// request-size-capped: add a default max_body_bytes to any route that
	// doesn't declare one.
	text = insertMissingMaxBodyBytes(text)

	// versioned-base-path: prefix an unversioned route path with /v1.
	versionPrefix := regexp.MustCompile(`^(\s*(?:-\s*)?path:\s*)"?(/[^"\s]*)"?\s*$`)
	unversioned := regexp.MustCompile(`^/v[0-9]+/`)
	text = withLines(text, func(line string) string {
		m := versionPrefix.FindStringSubmatch(line)
		if m == nil || unversioned.MatchString(m[2]) {
			return line
		}
		return m[1] + `"/v1` + m[2] + `"`
	})

	// kebab-case-path: lowercase each path segment and replace runs of
	// underscores or other non-kebab characters with a single hyphen.
	text = withLines(text, func(line string) string {
		m := versionPrefix.FindStringSubmatch(line)
		if m == nil {
			return line
		}
		return m[1] + `"` + kebabCasePath(m[2]) + `"`
	})

	// timeout-within-bounds: clamp any upstream timeout_ms outside
	// [100, 30000] to the nearest bound.
	timeoutLine := regexp.MustCompile(`^(\s*timeout_ms:\s*)(-?[0-9]+)\s*$`)
	text = withLines(text, func(line string) string {
		m := timeoutLine.FindStringSubmatch(line)
		if m == nil {
			return line
		}
		n, err := strconv.Atoi(m[2])
		if err != nil {
			return line
		}
		if n < 100 {
			n = 100
		} else if n > 30000 {
			n = 30000
		}
		return m[1] + strconv.Itoa(n)
	})

	// no-wildcard-methods: a bare "*" grants every method, which is never
	// actually intended; replace it with the full explicit standard-method
	// list so the route keeps its current (unrestricted) behavior while
	// naming every method instead of wildcarding it.
	wildcardMethods := regexp.MustCompile(`^(\s*methods:\s*)\[\s*"?\*"?\s*\]\s*$`)
	text = withLines(text, func(line string) string {
		m := wildcardMethods.FindStringSubmatch(line)
		if m == nil {
			return line
		}
		return m[1] + `["GET", "POST", "PUT", "PATCH", "DELETE"]`
	})

	fixedDoc := &Doc{Path: doc.Path, Raw: []byte(text), Lines: strings.Split(text, "\n")}
	if err := unmarshalInto(fixedDoc); err != nil {
		// Fixing corrupted the YAML; bail out and report the original
		// violations unfixed rather than hand back something broken.
		return doc.Raw, ValidateDoc(doc)
	}

	remaining = ValidateDoc(fixedDoc)
	return fixedDoc.Raw, remaining
}

func insertMissingRateLimits(text string) string {
	lines := strings.Split(text, "\n")
	var out []string
	i := 0
	for i < len(lines) {
		line := lines[i]
		out = append(out, line)
		trimmed := strings.TrimLeft(line, " ")
		indent := len(line) - len(trimmed)
		if strings.HasPrefix(trimmed, "- path:") {
			// scan ahead within this route block for an existing rate_limit key
			hasRateLimit := false
			j := i + 1
			for j < len(lines) {
				t := strings.TrimLeft(lines[j], " ")
				ind := len(lines[j]) - len(t)
				if strings.HasPrefix(t, "- ") && ind <= indent {
					break
				}
				if ind <= indent && t != "" && !strings.HasPrefix(lines[j], " ") {
					break
				}
				if strings.HasPrefix(t, "rate_limit:") {
					hasRateLimit = true
				}
				j++
			}
			if !hasRateLimit {
				pad := strings.Repeat(" ", indent+2)
				out = append(out, pad+"rate_limit:")
				out = append(out, pad+"  rps: 10")
				out = append(out, pad+"  burst: 10")
			} else {
				// An existing rate_limit block may still violate
				// rate-limit-required's bounds (rps/burst <= 0 or >
				// 10000); that rule is marked Fixable: "mechanical", so
				// --fix must correct those values in place instead of
				// leaving them to be reported as needing a human.
				clampRateLimitValues(lines, i+1, j)
			}
		}
		i++
	}
	return strings.Join(out, "\n")
}

var rateLimitValueLine = regexp.MustCompile(`^(\s*(?:rps|burst):\s*)(-?[0-9]+)\s*$`)

// clampRateLimitValues rewrites, in place, any rps:/burst: line within
// lines[start:end] whose value is <= 0 or > 10000 to the same default (10)
// used when the block is inserted fresh.
func clampRateLimitValues(lines []string, start, end int) {
	for k := start; k < end && k < len(lines); k++ {
		m := rateLimitValueLine.FindStringSubmatch(lines[k])
		if m == nil {
			continue
		}
		n, err := strconv.Atoi(m[2])
		if err != nil {
			continue
		}
		if n <= 0 || n > 10000 {
			lines[k] = m[1] + "10"
		}
	}
}

var inlineRateLimitLine = regexp.MustCompile(`^(\s*rate_limit:\s*\{\s*rps:\s*)(-?[0-9]+)(\s*,\s*burst:\s*)(-?[0-9]+)(\s*\}\s*)$`)

// clampInlineRateLimit rewrites a single-line flow-map rate_limit
// (`rate_limit: {rps: N, burst: M}`) in place, clamping either value to 10
// if it is <= 0 or > 10000 -- the same bound and default used for the
// block form.
func clampInlineRateLimit(line string) string {
	m := inlineRateLimitLine.FindStringSubmatch(line)
	if m == nil {
		return line
	}
	clamp := func(s string) string {
		n, err := strconv.Atoi(s)
		if err != nil || n <= 0 || n > 10000 {
			return "10"
		}
		return s
	}
	return m[1] + clamp(m[2]) + m[3] + clamp(m[4]) + m[5]
}

func insertMissingMaxBodyBytes(text string) string {
	lines := strings.Split(text, "\n")
	var out []string
	i := 0
	for i < len(lines) {
		line := lines[i]
		out = append(out, line)
		trimmed := strings.TrimLeft(line, " ")
		indent := len(line) - len(trimmed)
		if strings.HasPrefix(trimmed, "- path:") {
			hasMaxBody := false
			j := i + 1
			for j < len(lines) {
				t := strings.TrimLeft(lines[j], " ")
				ind := len(lines[j]) - len(t)
				if strings.HasPrefix(t, "- ") && ind <= indent {
					break
				}
				if ind <= indent && t != "" && !strings.HasPrefix(lines[j], " ") {
					break
				}
				if strings.HasPrefix(t, "max_body_bytes:") {
					hasMaxBody = true
				}
				j++
			}
			if !hasMaxBody {
				pad := strings.Repeat(" ", indent+2)
				out = append(out, pad+"max_body_bytes: 1048576")
			}
		}
		i++
	}
	return strings.Join(out, "\n")
}

func unmarshalInto(d *Doc) error {
	data, err := parseYAMLBytes(d.Raw)
	if err != nil {
		return err
	}
	d.Data = data
	return nil
}
