package config

import (
	"encoding/json"
	"fmt"
	"log"
	"os"
	"path/filepath"
	"strings"

	"gopkg.in/yaml.v3"

	"northgate/internal/lint"
)

// Load reads gateway.yaml plus every tenants/*.yaml file under dir and
// validates them as one atomic set. It never returns a partial snapshot.
func Load(dir string) (*Snapshot, error) {
	// A nonexistent CONFIG_DIR must not look like a validly-empty
	// deployment: gateway.yaml being absent is tolerated above (it's
	// optional), but a missing dir entirely means nothing was ever mounted
	// -- silently returning an empty snapshot would let /readyz report 200
	// "ready" for a gateway that never actually loaded any config.
	if info, err := os.Stat(dir); err != nil || !info.IsDir() {
		return nil, fmt.Errorf("config dir %q does not exist", dir)
	}

	global := &GlobalConfig{}
	globalPath := filepath.Join(dir, "gateway.yaml")
	if b, err := os.ReadFile(globalPath); err == nil {
		if err := yaml.Unmarshal(b, global); err != nil {
			return nil, fmt.Errorf("parse gateway.yaml: %w", err)
		}
	}

	// A missing tenants/ directory must not look like a validly-empty
	// fleet: treating os.IsNotExist as "zero tenants" would let /readyz
	// report ready for a deployment whose tenant config was never mounted
	// at all.
	tenantsDir := filepath.Join(dir, "tenants")
	entries, err := os.ReadDir(tenantsDir)
	if err != nil {
		return nil, fmt.Errorf("read tenants dir: %w", err)
	}

	tenants := map[string]*TenantConfig{}
	for _, e := range entries {
		if e.IsDir() || !(strings.HasSuffix(e.Name(), ".yaml") || strings.HasSuffix(e.Name(), ".yml")) {
			continue
		}
		path := filepath.Join(tenantsDir, e.Name())
		b, err := os.ReadFile(path)
		if err != nil {
			return nil, fmt.Errorf("read %s: %w", e.Name(), err)
		}
		var tc TenantConfig
		if err := yaml.Unmarshal(b, &tc); err != nil {
			return nil, fmt.Errorf("parse %s: %w", e.Name(), err)
		}
		if tc.ID == "" {
			return nil, fmt.Errorf("%s: missing tenant id", e.Name())
		}
		if err := validateTenant(&tc); err != nil {
			return nil, fmt.Errorf("%s: %w", e.Name(), err)
		}
		if err := lintTenantFile(path); err != nil {
			return nil, fmt.Errorf("%s: %w", e.Name(), err)
		}
		tenants[tc.ID] = &tc
	}

	return &Snapshot{Global: global, Tenants: tenants}, nil
}

// isEmptyAuth reports whether a is the zero-value RouteAuth -- i.e. no field
// of the auth block was set at all. Used to detect the public:true +
// non-empty-auth-block contradiction even when only a sub-field (e.g.
// issuer or client_ca) is set without an explicit type.
func isEmptyAuth(a RouteAuth) bool {
	return a.Type == "" && a.Issuer == "" && a.Audience == "" && len(a.Scopes) == 0 &&
		a.JWKSURL == "" && a.APIKeyHashed == "" && a.ClientCA == ""
}

func validateTenant(tc *TenantConfig) error {
	for _, r := range tc.Routes {
		if r.Path == "" {
			return fmt.Errorf("route missing path")
		}
		if r.Upstream == "" {
			return fmt.Errorf("route %s missing upstream", r.Path)
		}
		if _, ok := tc.Upstreams[r.Upstream]; !ok {
			return fmt.Errorf("route %s references unknown upstream %q", r.Path, r.Upstream)
		}
		if !r.Public && r.Auth.Type == "" {
			return fmt.Errorf("route %s has no auth and is not marked public", r.Path)
		}
		if r.Public && r.PublicReason == "" {
			logPublicRouteRejected(r.Path)
			return fmt.Errorf("route %s is public but has no public_reason", r.Path)
		}
		// A route marked public: true alongside a non-empty auth block (most
		// dangerously auth.type: mtls) is a contradiction the proxy handler
		// resolves by trusting Public and skipping authentication entirely
		// -- the declared mtls requirement is silently never enforced. This
		// must be caught even when only a sub-field (issuer, jwks_url,
		// client_ca, ...) is set without an explicit type: a non-empty auth
		// block of any shape alongside public: true is still a contradiction
		// a reviewer needs to see, not a value worth silently ignoring.
		// Reject the config at load time (not just via gwlint) so hot
		// reload can never swap in this bypass either.
		if r.Public && !isEmptyAuth(r.Auth) {
			return fmt.Errorf("route %s: public: true and a non-empty auth block are contradictory; a public route is never authenticated regardless of the declared auth block", r.Path)
		}
		switch r.Auth.Type {
		case "jwt", "oauth2":
			// A JWT/OAuth2-authenticated route with no issuer or audience
			// would let auth.VerifyJWT skip those checks entirely (it only
			// compares when the "want" value is non-empty), so an unset
			// issuer/audience silently accepts tokens from any issuer or
			// minted for any other API.
			if r.Auth.Issuer == "" {
				return fmt.Errorf("route %s: auth.type %s requires a non-empty issuer", r.Path, r.Auth.Type)
			}
			if r.Auth.Audience == "" {
				return fmt.Errorf("route %s: auth.type %s requires a non-empty audience", r.Path, r.Auth.Type)
			}
			// A jwks_url served over plain http is trivially tamperable by
			// anyone on the network path: swap the keys in transit and any
			// attacker-signed JWT verifies successfully. Require https://
			// unconditionally at load time, independent of whatever gwlint
			// rule also flags this, since hot reload must never accept a
			// tenant file CI happened not to run gwlint against.
			// A JWT/OAuth2 route with no jwks_url at all has no way to
			// verify a signature, and -- more dangerously -- an empty
			// string trivially satisfies the "doesn't start with http://"
			// style of check; require it be both present and https://.
			if r.Auth.JWKSURL == "" {
				return fmt.Errorf("route %s: auth.type %s requires a non-empty auth.jwks_url", r.Path, r.Auth.Type)
			}
			if !strings.HasPrefix(r.Auth.JWKSURL, "https://") {
				return fmt.Errorf("route %s: auth.jwks_url must use https:// (got %q)", r.Path, r.Auth.JWKSURL)
			}
		case "api_key":
			// VerifyAPIKey (internal/auth/apikey.go) only ever checks a
			// SHA-256 hex digest against the presented key's own SHA-256
			// hex digest; a route with no api_key_hashed configured would
			// compare the presented key's hash against an empty string,
			// which VerifyAPIKey (via a fixed-length constant-time compare)
			// correctly always rejects, but that just means api_key auth on
			// this route can never succeed for anyone -- an availability
			// footgun masquerading as a security control. Require the hash
			// be configured at load time so this is caught at config review,
			// not discovered when a partner's valid key is silently and
			// permanently rejected.
			if r.Auth.APIKeyHashed == "" {
				return fmt.Errorf("route %s: auth.type api_key requires a non-empty auth.api_key_hashed", r.Path)
			}
		case "mtls":
			// VerifyClientCert only checks that a presented cert exists and
			// is within its validity window; it never checks the cert
			// against a trust anchor. Without a configured client CA there
			// is no chain of trust at all, so refuse to load.
			if r.Auth.ClientCA == "" {
				return fmt.Errorf("route %s: auth.type mtls requires auth.client_ca (no client CA configured, so no trust chain can be verified)", r.Path)
			}
		}
	}
	return nil
}

// lintTenantFile re-runs the FULL gwlint rule set (internal/lint.Validate)
// against a tenant file on disk, so that a config which passes the Go
// struct-level validateTenant checks but violates ANY gwlint rule -- not
// just a hand-picked "security" subset, and not just error-severity rules
// -- is still rejected at load/reload time, not only caught by a separate
// CI lint step.
//
// A prior version of this gate only checked a hard-coded subset of rule
// IDs (auth-required, jwt-audience-required, ...) and deliberately
// excluded rules like upstream-https-required, rate-limit-required and
// request-size-capped as "style/operational hygiene". That let a tenant
// edit introduce e.g. an http:// upstream -- leaking Authorization headers
// in plaintext -- and still get hot-loaded, because CI's `gwlint validate`
// is a separate step a hot-reloaded file never goes through. Hot reload now
// gates on every error-severity violation gwlint reports -- not a
// hand-picked subset -- using the same lint.HasBlockingViolation test
// `gwlint validate`'s exit code is built on. It deliberately does NOT
// reject on warn-severity violations alone: `gwlint validate` exits 0 for a
// warning-only file, so a hot-reloaded file held to a stricter bar than
// that would let CI accept an edit the running gateway refuses to apply --
// the same inconsistency this gate exists to prevent, just in the other
// direction.
func lintTenantFile(path string) error {
	violations, err := lint.Validate(path)
	if err != nil {
		return fmt.Errorf("lint: %w", err)
	}
	if !lint.HasBlockingViolation(violations) {
		return nil
	}
	var errs []string
	for _, v := range violations {
		if v.Severity != "error" {
			continue
		}
		reason := fmt.Sprintf("%s[%s]: %s", v.RuleID, v.Severity, v.Title)
		if v.Fix != "" {
			reason += " (fix: " + v.Fix + ")"
		}
		errs = append(errs, reason)
	}
	return fmt.Errorf("gwlint rule violations: %s", strings.Join(errs, "; "))
}

// logPublicRouteRejected emits a structured JSON log line (mirroring
// logReloadRejected) when a route is rejected for being public with no
// stated reason -- the same rule gwlint enforces at lint time.
func logPublicRouteRejected(path string) {
	b, err := json.Marshal(map[string]any{
		"event":  "public_route_rejected",
		"path":   path,
		"reason": "public route has no public_reason",
	})
	if err != nil {
		log.Printf("public route %s rejected: no public_reason", path)
		return
	}
	log.Println(string(b))
}
