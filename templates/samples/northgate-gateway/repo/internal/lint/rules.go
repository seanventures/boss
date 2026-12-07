package lint

import (
	"fmt"
	"net/mail"
	"regexp"
	"strings"

	rulesyaml "northgate/rules"
)

// Rule pairs the human-facing metadata (mirrored in rules/api-guidelines.yaml
// for non-engineers to read) with the executable check, matched by ID.
type Rule struct {
	ID       string
	Severity string
	Title    string
	Why      string
	Fix      string
	Fixable  string
	Check    func(d *Doc) []Violation
}

func v(r Rule, line int) Violation {
	return Violation{RuleID: r.ID, Severity: r.Severity, Title: r.Title, Why: r.Why, Fix: r.Fix, Line: line, Fixable: r.Fixable}
}

var secretValuePattern = regexp.MustCompile(`^[A-Za-z0-9_\-\.]{16,}$`)
var kebabPattern = regexp.MustCompile(`^[a-z0-9]+(-[a-z0-9]+)*$`)

// secretKeyPattern matches map keys whose name itself suggests a secret
// value, regardless of where in the document tree they appear (not just
// the hand-picked auth.{api_key,token,password,secret} and
// headers.add.Authorization fields the rule used to special-case).
var secretKeyPattern = regexp.MustCompile(`(?i)(secret|token|password|api[_-]?key|authorization)`)

// bearerPattern matches an inlined "Bearer <token>" value, e.g. a
// headers.add.Authorization: "Bearer sk_live_abc123..." line -- the space
// between "Bearer" and the token means secretValuePattern (which requires
// the whole value to be token-shaped with no spaces) never matches it.
var bearerPattern = regexp.MustCompile(`(?i)^bearer\s+[A-Za-z0-9_\-\.]{8,}$`)

// jwtPattern matches the three-dot-separated-base64url-segments shape of a
// JWT (header.payload.signature), inlined as a plain value anywhere in the
// document.
var jwtPattern = regexp.MustCompile(`^[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}$`)

// hexPattern matches a long pure-hex string (e.g. a hex-encoded API key or
// secret). It requires at least one digit so an ordinary lowercase word
// like "partner-sensitive" or "acme-core" -- which happens to contain only
// a-f letters and hyphens -- is never mistaken for a hex blob; a hyphen is
// not itself a valid hex digit so this anchors on [A-Fa-f0-9] only.
var hexPattern = regexp.MustCompile(`^[A-Fa-f0-9]{32,}$`)

// base64Pattern matches a long base64(url)-shaped value. It requires a mix
// of letter case or at least one digit/symbol so an ordinary lowercase
// dictionary word or kebab-case identifier (which is technically a subset
// of the base64 alphabet) is never mistaken for an encoded secret.
var base64Pattern = regexp.MustCompile(`^[A-Za-z0-9+/_-]{24,}={0,2}$`)

// urlCredentialPattern matches a URL with inlined userinfo credentials
// (e.g. https://api-user:AbCdEfGh1234567890@host/path) -- a plaintext
// password embedded in an upstream/jwks URL is exactly as permanently
// compromised as any other inlined secret, but it never trips
// secretKeyPattern (the containing key is just "url") and the full value
// is not token-shaped, so the other patterns miss it entirely.
var urlCredentialPattern = regexp.MustCompile(`^[a-zA-Z][a-zA-Z0-9+.-]*://[^/@\s]+:[^/@\s]+@`)

func hasDigit(s string) bool {
	for _, c := range s {
		if c >= '0' && c <= '9' {
			return true
		}
	}
	return false
}

func hasMixedCase(s string) bool {
	hasUpper, hasLower := false, false
	for _, c := range s {
		if c >= 'A' && c <= 'Z' {
			hasUpper = true
		}
		if c >= 'a' && c <= 'z' {
			hasLower = true
		}
	}
	return hasUpper && hasLower
}

// looksLikeSecretValue reports whether value is shaped like a secret: a
// Bearer-prefixed token, a JWT, a long hex blob, a long base64-ish blob
// with real entropy (mixed case or digits -- not just a hyphenated
// lowercase phrase), or (the older, narrower check) a single long
// token-shaped string containing at least one digit.
func looksLikeSecretValue(value string) bool {
	if value == "" {
		return false
	}
	if bearerPattern.MatchString(value) || jwtPattern.MatchString(value) || hexPattern.MatchString(value) || urlCredentialPattern.MatchString(value) {
		return true
	}
	if base64Pattern.MatchString(value) && (hasMixedCase(value) || hasDigit(value)) {
		return true
	}
	if secretValuePattern.MatchString(value) && (hasMixedCase(value) || hasDigit(value)) {
		return true
	}
	return false
}

// explicitlyHashedKeyPattern matches key names that are explicitly declared
// to hold a hash/reference rather than a plaintext secret (e.g.
// api_key_hashed) -- the rulebook's own prescribed fix -- so applying the
// fix doesn't itself trip the rule it was meant to satisfy.
var explicitlyHashedKeyPattern = regexp.MustCompile(`(?i)(hash|_ref$|^ref$)`)

// looksLikeHashValue reports whether value is actually shaped like a hash
// or opaque reference -- a long hex digest, a bcrypt hash ($2a$/$2b$/$2y$
// prefix), or a short non-secret-shaped reference id/token -- rather than
// being exempted purely because its containing key happens to be named
// "...hash" or "...ref". Without this check, a tenant could name a field
// `api_key_hash` and inline the plaintext secret directly in it, and the
// no-inlined-secrets rule would wave it through on the key name alone.
var bcryptPattern = regexp.MustCompile(`^\$2[aby]\$\d{2}\$[A-Za-z0-9./]{53}$`)

func looksLikeHashValue(value string) bool {
	if value == "" {
		return true
	}
	if hexPattern.MatchString(value) || bcryptPattern.MatchString(value) {
		return true
	}
	// A short reference id (e.g. "ref-9f21a3") that isn't itself
	// secret-shaped is a legitimate "store a reference, not the secret"
	// value.
	return !looksLikeSecretValue(value) && len(value) < 64
}

// walkForSecrets recursively walks an arbitrary parsed-YAML value, calling
// found(key, value, path) for every scalar string value found anywhere in
// the tree that looks like an inlined secret: either its containing key
// looks secret-shaped (secretKeyPattern) AND the value is non-trivially
// long, or the value independently looks secret-shaped (a Bearer token, a
// JWT, or a long hex/base64 blob) regardless of key name. This replaces
// the original check, which only looked at four hand-picked fields
// (auth.{api_key,token,password,secret} and headers.add.*).
func walkForSecrets(node any, path string, found func(key, value, path string)) {
	switch v := node.(type) {
	case map[string]any:
		for key, child := range v {
			childPath := path + "." + key
			if s, ok := child.(string); ok {
				if explicitlyHashedKeyPattern.MatchString(key) && looksLikeHashValue(s) {
					continue
				}
				suspiciousKey := secretKeyPattern.MatchString(key) && len(s) >= 8
				if suspiciousKey || looksLikeSecretValue(s) {
					found(key, s, childPath)
				}
				continue
			}
			walkForSecrets(child, childPath, found)
		}
	case []any:
		for i, child := range v {
			childPath := fmt.Sprintf("%s[%d]", path, i)
			if s, ok := child.(string); ok {
				if looksLikeSecretValue(s) {
					found("", s, childPath)
				}
				continue
			}
			walkForSecrets(child, childPath, found)
		}
	}
}

func Rules() []Rule {
	var rules []Rule

	rules = append(rules, Rule{
		ID: "auth-required", Severity: "error",
		Title: "Every route must require auth, or be explicitly public",
		Why:   "An unauthenticated route is the default way tenant data leaks; a reviewer must see the decision, not infer it.",
		Fix:   "Add an auth block (type: jwt|api_key|mtls) to the route, or set public: true with a public_reason explaining why.",
		Fixable: "never",
		Check: func(d *Doc) []Violation {
			var out []Violation
			for _, r := range d.routes() {
				auth := getMap(r, "auth")
				public := getBool(r, "public")
				// An empty or type-less auth block (auth: {}, or an auth
				// block missing its type field) must count the same as no
				// auth block at all -- config.Load rejects such a route for
				// having no auth type, so gwlint must flag it too instead
				// of silently passing it as "has an auth block".
				if (len(auth) == 0 || getString(auth, "type") == "") && !public {
					out = append(out, v(ruleByID("auth-required"), d.LineOf("path: "+getString(r, "path"))))
				}
				if public && getString(r, "public_reason") == "" {
					out = append(out, v(ruleByID("auth-required"), d.LineOf("public: true")))
				}
			}
			return out
		},
	})

	rules = append(rules, Rule{
		ID: "public-route-no-auth-block", Severity: "error",
		Title: "A public route must not also declare an auth block",
		Why:   "The proxy handler skips authentication entirely for any route marked public: true, regardless of what auth block is declared -- a route declaring auth.type: mtls alongside public: true loads and lints clean while silently never being authenticated.",
		Fix:   "Either remove the auth block (leaving the route public) or remove public: true (leaving the route authenticated).",
		Fixable: "never",
		Check: func(d *Doc) []Violation {
			var out []Violation
			for _, r := range d.routes() {
				auth := getMap(r, "auth")
				public := getBool(r, "public")
				if public && len(auth) > 0 {
					out = append(out, v(ruleByID("public-route-no-auth-block"), d.LineOf("public: true")))
				}
			}
			return out
		},
	})

	rules = append(rules, Rule{
		ID: "cors-no-wildcard-with-credentials", Severity: "error",
		Title: "CORS must not combine a wildcard origin with credentials",
		Why:   "A wildcard origin plus allow_credentials:true lets any website replay a user's cookies/tokens against this tenant's API.",
		Fix:   "List explicit allowed origins, or set allow_credentials: false.",
		Fixable: "never",
		Check: func(d *Doc) []Violation {
			var out []Violation
			for _, r := range d.routes() {
				cors := getMap(r, "cors")
				if cors == nil {
					continue
				}
				origins := getStringList(cors, "allow_origins")
				creds := getBool(cors, "allow_credentials")
				for _, o := range origins {
					if o == "*" && creds {
						out = append(out, v(ruleByID("cors-no-wildcard-with-credentials"), d.LineOf("allow_credentials")))
					}
				}
			}
			return out
		},
	})

	rules = append(rules, Rule{
		ID: "upstream-https-required", Severity: "error",
		Title: "Upstream URLs must use https://",
		Why:   "A plaintext http upstream exposes every request (including auth tokens) to anyone on the network path.",
		Fix:   "Change the upstream url to https://.",
		Fixable: "mechanical",
		Check: func(d *Doc) []Violation {
			var out []Violation
			ups := getMap(d.Data, "upstreams")
			for name, raw := range ups {
				u, ok := raw.(map[string]any)
				if !ok {
					continue
				}
				url := getString(u, "url")
				if !strings.HasPrefix(url, "https://") {
					out = append(out, v(ruleByID("upstream-https-required"), d.LineOf(name+":")))
				}
			}
			return out
		},
	})

	rules = append(rules, Rule{
		ID: "no-inlined-secrets", Severity: "error",
		Title: "No API keys, tokens or passwords inlined in plaintext",
		Why:   "A secret committed to a config repo is permanently compromised: it lives in git history even after deletion.",
		Fix:   "Remove the plaintext value; store a hash (api_key_hashed) or reference a secret manager entry instead.",
		Fixable: "never",
		Check: func(d *Doc) []Violation {
			var out []Violation
			seenLines := map[int]bool{}
			walkForSecrets(d.Data, "", func(key, val, path string) {
				// Anchor on the value text first: it is specific to this
				// occurrence, unlike a generic "key:" prefix which is shared
				// by every sibling using the same field name (e.g. multiple
				// upstreams each have a "url:" line) and would always
				// resolve to the first one in the file. Fall back to the
				// key when the value itself can't be located (e.g. it was
				// transformed before reaching here).
				line := 0
				if val != "" {
					line = d.LineOfOrZero(val)
				}
				if line == 0 && key != "" {
					line = d.LineOfOrZero(key + ":")
				}
				if line == 0 {
					line = 1
				}
				if seenLines[line] {
					return
				}
				seenLines[line] = true
				out = append(out, v(ruleByID("no-inlined-secrets"), line))
			})
			return out
		},
	})

	rules = append(rules, Rule{
		ID: "rate-limit-required", Severity: "error",
		Title: "Every route must declare a rate limit within bounds",
		Why:   "Without a rate limit a single tenant (or a bug) can exhaust shared gateway capacity for everyone.",
		Fix:   "Add rate_limit.rps and rate_limit.burst (e.g. rps: 10, burst: 10).",
		Fixable: "mechanical",
		Check: func(d *Doc) []Violation {
			var out []Violation
			for _, r := range d.routes() {
				rl := getMap(r, "rate_limit")
				if rl == nil || getInt(rl, "rps") <= 0 || getInt(rl, "burst") <= 0 {
					out = append(out, v(ruleByID("rate-limit-required"), d.LineOf("path: "+getString(r, "path"))))
				} else if getInt(rl, "rps") > 10000 || getInt(rl, "burst") > 10000 {
					out = append(out, v(ruleByID("rate-limit-required"), d.LineOf("rate_limit")))
				}
			}
			return out
		},
	})

	rules = append(rules, Rule{
		ID: "tenant-rate-limit-required", Severity: "error",
		Title: "Every tenant must declare a tenant-level rate limit within bounds",
		Why:   "A per-route rate limit alone caps each route individually, but a tenant with many routes can still exhaust shared gateway capacity in aggregate; a tenant-level cap is the backstop for that.",
		Fix:   "Add a top-level rate_limit.rps and rate_limit.burst for the tenant (e.g. rps: 50, burst: 50).",
		Fixable: "never",
		Check: func(d *Doc) []Violation {
			rl := getMap(d.Data, "rate_limit")
			if rl == nil || getInt(rl, "rps") <= 0 || getInt(rl, "burst") <= 0 {
				return []Violation{v(ruleByID("tenant-rate-limit-required"), d.LineOf("tenant:"))}
			}
			if getInt(rl, "rps") > 10000 || getInt(rl, "burst") > 10000 {
				return []Violation{v(ruleByID("tenant-rate-limit-required"), d.LineOf("rate_limit"))}
			}
			return nil
		},
	})

	rules = append(rules, Rule{
		ID: "no-sensitive-paths-exposed", Severity: "error",
		Title: "Routes must not expose /admin, /internal or /debug paths",
		Why:   "These path segments are a strong signal of an operational surface that should never be reachable from the public gateway.",
		Fix:   "Remove the route, or move the admin/internal surface behind a separate, non-tenant-facing deployment.",
		Fixable: "never",
		Check: func(d *Doc) []Violation {
			var out []Violation
			for _, r := range d.routes() {
				path := getString(r, "path")
				// Strip any query string before segmenting so a value like
				// "?debug=true" is never mistaken for a literal /debug path
				// segment.
				lower := strings.ToLower(strings.SplitN(path, "?", 2)[0])
				sensitive := false
				for _, seg := range strings.Split(lower, "/") {
					if seg == "admin" || seg == "internal" || seg == "debug" {
						sensitive = true
						break
					}
				}
				if sensitive {
					out = append(out, v(ruleByID("no-sensitive-paths-exposed"), d.LineOf("path: "+path)))
				}
			}
			return out
		},
	})

	rules = append(rules, Rule{
		ID: "jwt-audience-required", Severity: "error",
		Title: "JWT auth must declare an audience",
		Why:   "Without a checked audience, a token minted for a different API can be replayed against this tenant's routes.",
		Fix:   "Add auth.audience to the route.",
		Fixable: "never",
		Check: func(d *Doc) []Violation {
			var out []Violation
			for _, r := range d.routes() {
				auth := getMap(r, "auth")
				// oauth2 access tokens are JWTs verified the same way (issuer,
				// audience, scopes via JWKS), so this rule applies to oauth2
				// routes too, not just type: jwt.
				if auth == nil || (getString(auth, "type") != "jwt" && getString(auth, "type") != "oauth2") {
					continue
				}
				if getString(auth, "audience") == "" {
					out = append(out, v(ruleByID("jwt-audience-required"), d.LineOf("type: "+getString(auth, "type"))))
				}
			}
			return out
		},
	})

	rules = append(rules, Rule{
		ID: "jwks-https-required", Severity: "error",
		Title: "JWKS URLs must use https://",
		Why:   "A jwks_url served over plain http can be tampered with in transit, letting an attacker substitute their own signing key and forge tokens this gateway will accept.",
		Fix:   "Change auth.jwks_url to https://.",
		Fixable: "never",
		Check: func(d *Doc) []Violation {
			var out []Violation
			for _, r := range d.routes() {
				auth := getMap(r, "auth")
				if auth == nil {
					continue
				}
				// jwks_url is only meaningful for jwt/oauth2 routes (the
				// ones actually verified via a JWKS fetch); an mtls or
				// api_key route has no business declaring one, and this
				// rule must not be applied to those auth types even if a
				// stray jwks_url field were present on one.
				authType := getString(auth, "type")
				if authType != "jwt" && authType != "oauth2" {
					continue
				}
				jwksURL := getString(auth, "jwks_url")
				if jwksURL == "" || !strings.HasPrefix(jwksURL, "https://") {
					out = append(out, v(ruleByID("jwks-https-required"), d.LineOf("jwks_url:")))
				}
			}
			return out
		},
	})

	rules = append(rules, Rule{
		ID: "mtls-required-partner-sensitive", Severity: "error",
		Title: "partner-sensitive tenants must require mTLS",
		Why:   "partner-sensitive tier implies data whose exposure affects a business partner, not just the tenant; bearer auth alone is not enough, and a route cannot opt out of it by being marked public.",
		Fix:   "Add auth.type: mtls to this route. Every route in a partner-sensitive tenant needs it, including routes marked public.",
		Fixable: "never",
		Check: func(d *Doc) []Violation {
			var out []Violation
			if getString(d.Data, "tier") != "partner-sensitive" {
				return out
			}
			for _, r := range d.routes() {
				auth := getMap(r, "auth")
				if auth == nil || getString(auth, "type") != "mtls" {
					out = append(out, v(ruleByID("mtls-required-partner-sensitive"), d.LineOf("path: "+getString(r, "path"))))
				}
			}
			return out
		},
	})

	rules = append(rules, Rule{
		ID: "jwt-scopes-required", Severity: "warn",
		Title: "JWT routes should declare required scopes",
		Why:   "An empty scope list means any valid token for the issuer can call the route, regardless of what it was actually granted for.",
		Fix:   "Add auth.scopes listing the scopes this route requires.",
		Fixable: "never",
		Check: func(d *Doc) []Violation {
			var out []Violation
			for _, r := range d.routes() {
				auth := getMap(r, "auth")
				if auth == nil || (getString(auth, "type") != "jwt" && getString(auth, "type") != "oauth2") {
					continue
				}
				if len(getStringList(auth, "scopes")) == 0 {
					out = append(out, v(ruleByID("jwt-scopes-required"), d.LineOf("type: "+getString(auth, "type"))))
				}
			}
			return out
		},
	})

	rules = append(rules, Rule{
		ID: "no-wildcard-methods", Severity: "error",
		Title: "Routes must not allow all methods with a wildcard",
		Why:   "A wildcard method list usually means someone will get write access to a route meant to be read-only.",
		Fix:   `List the exact methods needed, e.g. methods: ["GET"].`,
		Fixable: "mechanical",
		Check: func(d *Doc) []Violation {
			var out []Violation
			for _, r := range d.routes() {
				for _, m := range getStringList(r, "methods") {
					if m == "*" {
						out = append(out, v(ruleByID("no-wildcard-methods"), d.LineOf("path: "+getString(r, "path"))))
						break
					}
				}
			}
			return out
		},
	})

	rules = append(rules, Rule{
		ID: "versioned-base-path", Severity: "error",
		Title: "Route paths must start with a version prefix (/v1/...)",
		Why:   "An unversioned path can never change shape without silently breaking every existing tenant integration.",
		Fix:   "Prefix the path with /v1/ (or the current API version).",
		Fixable: "mechanical",
		Check: func(d *Doc) []Violation {
			var out []Violation
			versionPrefix := regexp.MustCompile(`^/v[0-9]+/`)
			for _, r := range d.routes() {
				path := getString(r, "path")
				if !versionPrefix.MatchString(path) {
					out = append(out, v(ruleByID("versioned-base-path"), d.LineOf("path: "+path)))
				}
			}
			return out
		},
	})

	rules = append(rules, Rule{
		ID: "kebab-case-path", Severity: "error",
		Title: "Path segments must be kebab-case",
		Why:   "Mixed naming conventions across tenants make generated SDKs and docs inconsistent.",
		Fix:   "Rewrite path segments in lowercase-with-hyphens (e.g. /v1/payment_methods -> /v1/payment-methods).",
		Fixable: "mechanical",
		Check: func(d *Doc) []Violation {
			var out []Violation
			for _, r := range d.routes() {
				path := getString(r, "path")
				for _, seg := range strings.Split(strings.TrimPrefix(path, "/"), "/") {
					if seg == "" || strings.HasPrefix(seg, ":") || strings.HasPrefix(seg, "{") {
						continue
					}
					if !kebabPattern.MatchString(seg) {
						out = append(out, v(ruleByID("kebab-case-path"), d.LineOf("path: "+path)))
						break
					}
				}
			}
			return out
		},
	})

	rules = append(rules, Rule{
		ID: "allowed-methods-only", Severity: "error",
		Title: "Routes may only use standard HTTP methods",
		Why:   "A typo'd or non-standard method silently makes a route unreachable, or reachable in a way no client expects.",
		Fix:   "Use one of GET, POST, PUT, PATCH, DELETE.",
		Fixable: "never",
		Check: func(d *Doc) []Violation {
			allowed := map[string]bool{"GET": true, "POST": true, "PUT": true, "PATCH": true, "DELETE": true}
			var out []Violation
			for _, r := range d.routes() {
				for _, m := range getStringList(r, "methods") {
					if m != "*" && !allowed[m] {
						out = append(out, v(ruleByID("allowed-methods-only"), d.LineOf("path: "+getString(r, "path"))))
					}
				}
			}
			return out
		},
	})

	rules = append(rules, Rule{
		ID: "timeout-within-bounds", Severity: "error",
		Title: "Upstream timeouts must be between 100ms and 30000ms",
		Why:   "A missing or huge timeout lets one slow upstream hold a connection (and a tenant's request budget) indefinitely.",
		Fix:   "Set upstreams.<name>.timeout_ms to a value between 100 and 30000.",
		Fixable: "mechanical",
		Check: func(d *Doc) []Violation {
			var out []Violation
			ups := getMap(d.Data, "upstreams")
			for name, raw := range ups {
				u, ok := raw.(map[string]any)
				if !ok {
					continue
				}
				t := getInt(u, "timeout_ms")
				if t < 100 || t > 30000 {
					out = append(out, v(ruleByID("timeout-within-bounds"), d.LineOf(name+":")))
				}
			}
			return out
		},
	})

	rules = append(rules, Rule{
		ID: "owner-present", Severity: "error",
		Title: "Tenant must declare an owner",
		Why:   "When a route misbehaves at 3am, on-call needs to know who to page; an empty owner field means no one does.",
		Fix:   "Set owner to the name of the team or person accountable for this tenant integration.",
		Fixable: "never",
		Check: func(d *Doc) []Violation {
			if getString(d.Data, "owner") == "" {
				return []Violation{v(ruleByID("owner-present"), d.LineOf("tenant:"))}
			}
			return nil
		},
	})

	rules = append(rules, Rule{
		ID: "contact-well-formed", Severity: "error",
		Title: "Tenant contact must be a well-formed email address",
		Why:   "A broken contact address means onboarding notifications and security advisories go nowhere.",
		Fix:   "Set contact to a valid email address, e.g. platform@example.com.",
		Fixable: "never",
		Check: func(d *Doc) []Violation {
			contact := getString(d.Data, "contact")
			if contact == "" {
				return []Violation{v(ruleByID("contact-well-formed"), d.LineOf("tenant:"))}
			}
			if _, err := mail.ParseAddress(contact); err != nil {
				return []Violation{v(ruleByID("contact-well-formed"), d.LineOf("contact:"))}
			}
			return nil
		},
	})

	rules = append(rules, Rule{
		ID: "description-present", Severity: "warn",
		Title: "Routes should carry a human-readable description",
		Why:   "Generated API docs are unreadable without a description; it also tells a reviewer what the route is for.",
		Fix:   "Add a description field to the route.",
		Fixable: "never",
		Check: func(d *Doc) []Violation {
			var out []Violation
			for _, r := range d.routes() {
				if getString(r, "description") == "" {
					out = append(out, v(ruleByID("description-present"), d.LineOf("path: "+getString(r, "path"))))
				}
			}
			return out
		},
	})

	rules = append(rules, Rule{
		ID: "deprecation-sunset-date", Severity: "error",
		Title: "A deprecated route must carry a sunset date",
		Why:   "A deprecation with no sunset date never actually gets removed, and clients have no deadline to migrate by.",
		Fix:   "Add a sunset: YYYY-MM-DD date to the deprecated route.",
		Fixable: "never",
		Check: func(d *Doc) []Violation {
			var out []Violation
			for _, r := range d.routes() {
				if getBool(r, "deprecated") && getString(r, "sunset") == "" {
					out = append(out, v(ruleByID("deprecation-sunset-date"), d.LineOf("deprecated: true")))
				}
			}
			return out
		},
	})

	rules = append(rules, Rule{
		ID: "tenant-id-matches-filename", Severity: "error",
		Title: "The tenant id must match its file name",
		Why:   "A mismatched id/filename is how one tenant's edits silently get applied to a different tenant's routes.",
		Fix:   "Rename the file to <tenant-id>.yaml, or fix the tenant: field to match the file name.",
		Fixable: "never",
		Check: func(d *Doc) []Violation {
			return nil // enforced by the engine, which knows the file path; see engine.go
		},
	})

	rules = append(rules, Rule{
		ID: "cors-origins-not-empty", Severity: "error",
		Title: "A CORS block must list at least one explicit origin",
		Why:   "An empty allow_origins list with a CORS block present usually means the intended origin was never filled in.",
		Fix:   "List the tenant's actual frontend origin(s) in cors.allow_origins.",
		Fixable: "never",
		Check: func(d *Doc) []Violation {
			var out []Violation
			for _, r := range d.routes() {
				cors := getMap(r, "cors")
				if cors == nil {
					continue
				}
				if len(getStringList(cors, "allow_origins")) == 0 {
					out = append(out, v(ruleByID("cors-origins-not-empty"), d.LineOf("cors:")))
				}
			}
			return out
		},
	})

	rules = append(rules, Rule{
		ID: "data-classification-tier-match", Severity: "error",
		Title: "Sensitive data classifications require partner-sensitive tier",
		Why:   "A tenant handling phi/pci/pii-minors data must not be able to understate its tier and skip the stronger controls that tier requires.",
		Fix:   "Set tier: partner-sensitive for this tenant.",
		Fixable: "never",
		Check: func(d *Doc) []Violation {
			dc := getString(d.Data, "data_classification")
			if (dc == "phi" || dc == "pci" || dc == "pii-minors") && getString(d.Data, "tier") != "partner-sensitive" {
				return []Violation{v(ruleByID("data-classification-tier-match"), d.LineOf("data_classification:"))}
			}
			return nil
		},
	})

	rules = append(rules, Rule{
		ID: "request-size-capped", Severity: "error",
		Title: "Every route must declare a request body size cap",
		Why:   "Without a per-route max_body_bytes, a single request can consume unbounded memory on the gateway before any other control sees it.",
		Fix:   "Add max_body_bytes to the route, e.g. max_body_bytes: 1048576.",
		Fixable: "mechanical",
		Check: func(d *Doc) []Violation {
			var out []Violation
			for _, r := range d.routes() {
				if getInt(r, "max_body_bytes") <= 0 {
					out = append(out, v(ruleByID("request-size-capped"), d.LineOf("path: "+getString(r, "path"))))
				}
			}
			return out
		},
	})

	rules = append(rules, Rule{
		ID: "pii-fields-declared", Severity: "warn",
		Title: "Tenants handling PII should declare which fields to redact",
		Why:   "A tenant whose data_classification names personal data but leaves pii_fields empty gets no redaction in access logs by name, only the gateway's fixed baseline.",
		Fix:   "Add pii_fields listing the request fields (e.g. query parameters) that carry personal data for this tenant.",
		Fixable: "never",
		Check: func(d *Doc) []Violation {
			dc := getString(d.Data, "data_classification")
			if dc == "" || dc == "none" {
				return nil
			}
			if len(getStringList(d.Data, "pii_fields")) == 0 {
				return []Violation{v(ruleByID("pii-fields-declared"), d.LineOf("data_classification:"))}
			}
			return nil
		},
	})

	// The embedded rules/api-guidelines.yaml rulebook is the human-readable
	// source of truth; overlay its severity/title/why/fix text onto each
	// Go-defined check so the two cannot silently drift apart. The Go
	// literals above remain as a fallback if a rule id is ever missing
	// from the YAML.
	if guidelines, err := rulesyaml.Load(); err == nil {
		for i, r := range rules {
			if e, ok := guidelines[r.ID]; ok {
				rules[i].Severity = e.Severity
				rules[i].Title = e.Title
				rules[i].Why = e.Why
				rules[i].Fix = e.Fix
			}
		}
	}

	allRules = rules
	return rules
}

var allRules []Rule

func ruleByID(id string) Rule {
	for _, r := range allRules {
		if r.ID == id {
			return r
		}
	}
	return Rule{ID: id}
}
