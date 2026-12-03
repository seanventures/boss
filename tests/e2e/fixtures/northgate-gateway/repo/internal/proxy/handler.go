package proxy

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"math/rand"
	"net/http"
	"os"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"northgate/internal/auth"
	"northgate/internal/config"
	"northgate/internal/metrics"
	"northgate/internal/ratelimit"
	"northgate/internal/redact"
	"northgate/internal/resilience"
	"northgate/internal/tlsutil"
	"northgate/internal/validate"
)

// basePIIDenyList is always redacted from access logs, regardless of a
// tenant's own declared pii_fields.
var basePIIDenyList = []string{"authorization", "api_key", "api-key", "x-api-key", "cookie"}

// maxRequestBodyBytes caps the size of an inbound request body; a route
// with no declared max_body_bytes still gets this backstop.
const maxRequestBodyBytes = 1 << 20 // 1MiB

// circuitBreakerThreshold is the number of consecutive upstream failures
// that trips the breaker open for an upstream.
const circuitBreakerThreshold = 5

// circuitBreakerCooldown is how long a tripped breaker stays open before
// a single half-open trial request is allowed through.
const circuitBreakerCooldown = 5 * time.Second

// retryBaseDelay and retryMaxAttempts configure the exponential-with-jitter
// backoff used for idempotent-method retries against upstreams.
const retryBaseDelay = 50 * time.Millisecond
const retryMaxAttempts = 3

// Handler is the gateway's main request-handling chain: route match ->
// auth -> rate limit -> CORS/size/validation -> proxy to upstream.
type Handler struct {
	Store   *config.Store
	JWKS    *auth.JWKSCache
	Limiter *ratelimit.Limiter
	Metrics *metrics.Registry
	client  *http.Client
	backoff resilience.Backoff

	breakerThreshold int
	breakerCooldown  time.Duration

	mu       sync.Mutex
	breakers map[string]*resilience.Breaker
}

// envDuration and envInt read an operator-tunable knob for the retry
// backoff / circuit breaker from the environment, falling back to the
// given default when unset or unparsable -- so "configurable max attempts
// and base delay" doesn't require a recompile to change.
func envDuration(key string, fallback time.Duration) time.Duration {
	v := os.Getenv(key)
	if v == "" {
		return fallback
	}
	ms, err := strconv.Atoi(v)
	if err != nil || ms <= 0 {
		return fallback
	}
	return time.Duration(ms) * time.Millisecond
}

func envInt(key string, fallback int) int {
	v := os.Getenv(key)
	if v == "" {
		return fallback
	}
	n, err := strconv.Atoi(v)
	if err != nil || n <= 0 {
		return fallback
	}
	return n
}

func NewHandler(store *config.Store, jwks *auth.JWKSCache, limiter *ratelimit.Limiter) *Handler {
	return &Handler{
		Store:   store,
		JWKS:    jwks,
		Limiter: limiter,
		client:  &http.Client{Timeout: 10 * time.Second, Transport: tlsutil.UpstreamTransport()},
		backoff: resilience.Backoff{
			BaseDelay:   envDuration("RETRY_BASE_DELAY_MS", retryBaseDelay),
			MaxAttempts: envInt("RETRY_MAX_ATTEMPTS", retryMaxAttempts),
		},
		breakerThreshold: envInt("CIRCUIT_BREAKER_THRESHOLD", circuitBreakerThreshold),
		breakerCooldown:  envDuration("CIRCUIT_BREAKER_COOLDOWN_MS", circuitBreakerCooldown),
		breakers:         map[string]*resilience.Breaker{},
	}
}

// SetMetricsRegistry wires a metrics registry into the handler so auth,
// rate-limit, validation and upstream outcomes are recorded as counters.
// A nil registry (the default, e.g. in tests that construct Handler via
// NewHandler without calling this) is a safe no-op everywhere it's used.
func (h *Handler) SetMetricsRegistry(reg *metrics.Registry) {
	h.Metrics = reg
}

// incOutcome records a route- and result-labeled counter against the
// handler's metrics registry, doing nothing if no registry has been wired
// in. route must always be a templated route (e.g. "/v1/payments" or
// "unmatched"), never the raw request path or any other user-controlled
// value, per the BOSS observability standard: a raw path label is
// unbounded cardinality and can leak user data (e.g. a path segment
// containing an id) into the metrics label space.
func (h *Handler) incOutcome(name, help, route, result string) {
	if h.Metrics == nil {
		return
	}
	h.Metrics.IncCounter(name, help, map[string]string{"route": route, "result": result})
}

// RouteTemplate returns the matched route's path, or "unmatched" if the
// request didn't resolve to any configured route -- for use as the metrics
// route label.
func (h *Handler) RouteTemplate(r *http.Request) string {
	snap := h.Store.Current()
	m, ok := Match(snap, r)
	if !ok {
		return "unmatched"
	}
	return m.Route.Path
}

// statusCapture wraps a ResponseWriter to record the status code written,
// for access logging.
type statusCapture struct {
	http.ResponseWriter
	status int
}

func (s *statusCapture) WriteHeader(code int) {
	s.status = code
	s.ResponseWriter.WriteHeader(code)
}

func (h *Handler) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	started := time.Now()
	sc := &statusCapture{ResponseWriter: w, status: http.StatusOK}
	reqID := requestID()
	sc.Header().Set("X-Request-Id", reqID)

	tenantID, routeTemplate := "", "unmatched"
	defer func() {
		logAccess(reqID, r, tenantID, routeTemplate, sc.status, time.Since(started))
	}()

	if !h.Limiter.AllowBackstop() {
		sc.status = http.StatusTooManyRequests
		http.Error(sc, "too many requests", http.StatusTooManyRequests)
		return
	}

	snap := h.Store.Current()
	m, ok := Match(snap, r)
	if !ok {
		sc.status = http.StatusNotFound
		http.NotFound(sc, r)
		return
	}
	tenantID, routeTemplate = m.Tenant.ID, m.Route.Path

	bodyLimit := int64(maxRequestBodyBytes)
	if m.Route.MaxBodyBytes > 0 {
		bodyLimit = m.Route.MaxBodyBytes
	}
	r.Body = http.MaxBytesReader(sc, r.Body, bodyLimit)

	if !applyCORS(sc, r, m.Route.CORS, m.Route.Methods) {
		sc.status = http.StatusForbidden
		return
	}
	if r.Method == http.MethodOptions {
		sc.WriteHeader(http.StatusNoContent)
		return
	}

	// A route cannot be both public: true and carry a declared auth type:
	// config loading (internal/config/loader.go:validateTenant) and gwlint
	// both reject that contradiction before it is ever hot-reloaded, but
	// treat it as "requires auth" here too, as a runtime backstop -- a
	// public route with a non-empty auth.Type must never skip
	// authentication just because some future bug or bypass let the
	// contradiction slip past those load-time checks.
	requiresAuth := !m.Route.Public || m.Route.Auth.Type != ""
	if requiresAuth {
		if err := h.authenticate(r, m); err != nil {
			// Log the matched route's own template (e.g. "/v1/widgets"), never
			// the raw request path: a raw path can carry secret- or
			// PII-shaped segments (e.g. /v1/users/<ssn>, or a path-embedded
			// token) that would otherwise leak into the gateway's own logs
			// on every failed auth attempt.
			log.Printf("auth failed for %s %s: %v", r.Method, routeTemplate, err)
			h.incOutcome("auth_checks_total", "Authentication outcomes by route and result", routeTemplate, "failure")
			sc.status = http.StatusUnauthorized
			http.Error(sc, "unauthorized", http.StatusUnauthorized)
			return
		}
		h.incOutcome("auth_checks_total", "Authentication outcomes by route and result", routeTemplate, "success")
	}

	tenantRPS, tenantBurst := m.Tenant.RateLimit.RPS, m.Tenant.RateLimit.Burst
	if tenantRPS > 0 {
		if tenantBurst <= 0 {
			tenantBurst = tenantRPS
		}
		if !h.Limiter.AllowRoute("tenant:"+m.Tenant.ID, tenantRPS, tenantBurst) {
			h.incOutcome("ratelimit_checks_total", "Rate limit outcomes by route and result", routeTemplate, "limited")
			sc.status = http.StatusTooManyRequests
			http.Error(sc, "rate limit exceeded", http.StatusTooManyRequests)
			return
		}
	}

	// The bucket key must be unique per route *configuration*, not per
	// incoming request method: two tenants (or two routes on different
	// hosts) can declare the same path, and a shared key would let one
	// route's traffic exhaust another's rate-limit budget. It also must
	// NOT vary by the method of the request actually being served -- a
	// single route declaring methods: [GET, POST] has exactly one rate
	// limit budget per AC-10, and splitting it per-method would let GET
	// and POST traffic against the same route evade that shared cap. Keying
	// on the route's own declared method set (rather than r.Method) still
	// distinguishes two separately-configured routes that happen to share a
	// tenant/host/path but declare disjoint methods (e.g. a GET-only route
	// and a POST-only route), since each such route has its own methods
	// list, while a single multi-method route keeps one key for all its
	// methods.
	key := "route:" + m.Tenant.ID + "|" + strings.Join(m.Route.Methods, ",") + "|" + m.Route.Host + "|" + m.Route.Path
	rps, burst := m.Route.RateLimit.RPS, m.Route.RateLimit.Burst
	if rps <= 0 {
		rps = 10
	}
	if burst <= 0 {
		burst = rps
	}
	if !h.Limiter.AllowRoute(key, rps, burst) {
		h.incOutcome("ratelimit_checks_total", "Rate limit outcomes by route and result", routeTemplate, "limited")
		sc.status = http.StatusTooManyRequests
		http.Error(sc, "rate limit exceeded", http.StatusTooManyRequests)
		return
	}
	h.incOutcome("ratelimit_checks_total", "Rate limit outcomes by route and result", routeTemplate, "allowed")

	h.proxy(sc, r, m, reqID)
}

// logAccess emits one structured JSON access-log line per request. Query
// parameters and the fixed base deny-list are redacted through
// internal/redact so no PII or secret-shaped value survives into logs,
// regardless of which surface (human log or future log aggregator) reads
// them.
func logAccess(reqID string, r *http.Request, tenant, route string, status int, latency time.Duration) {
	fields := map[string]any{}
	for k, vs := range r.URL.Query() {
		if len(vs) > 0 {
			fields[k] = vs[0]
		}
	}
	deny := append([]string{}, basePIIDenyList...)
	if tc := currentPIIFields(tenant); len(tc) > 0 {
		deny = append(deny, tc...)
	}
	redacted := redact.RedactFields(fields, deny)

	entry := map[string]any{
		"request_id": reqID,
		"method":     r.Method,
		"tenant":     tenant,
		"route":      route,
		"status":     status,
		"latency_ms": float64(latency.Microseconds()) / 1000.0,
		"query":      redacted,
	}
	b, err := json.Marshal(entry)
	if err != nil {
		log.Printf("access log marshal failed: %v", err)
		return
	}
	// Use a prefix-free, flag-free logger so the emitted line is exactly the
	// JSON bytes with a trailing newline -- log.Println/Printf on the
	// standard logger would prepend a timestamp and break JSON parsing.
	accessLogger.Println(string(b))
}

// accessLogger writes access-log lines with no timestamp/file prefix so
// each line is valid, directly-parseable JSON.
var accessLogger = log.New(os.Stdout, "", 0)

// piiFieldsLookup is set by the gateway at startup so logAccess can resolve
// a tenant's declared pii_fields without threading the whole snapshot
// through every call site.
var piiFieldsLookup func(tenant string) []string

func currentPIIFields(tenant string) []string {
	if piiFieldsLookup == nil || tenant == "" {
		return nil
	}
	return piiFieldsLookup(tenant)
}

// SetPIIFieldsLookup wires a tenant -> declared PII field names resolver,
// used by access-log redaction.
func SetPIIFieldsLookup(f func(tenant string) []string) {
	piiFieldsLookup = f
}

// applyCORS enforces the route's CORS policy. It writes the appropriate
// response headers and returns false if the caller should stop processing
// (a disallowed preflight/origin was rejected). methods is the matched
// route's own allowed methods (used to answer Access-Control-Allow-Methods
// precisely instead of claiming every HTTP method is allowed regardless of
// what the route actually permits).
func applyCORS(w http.ResponseWriter, r *http.Request, c config.CORS, methods []string) bool {
	origin := r.Header.Get("Origin")
	if origin == "" || len(c.AllowOrigins) == 0 {
		return true
	}
	allowed := false
	for _, o := range c.AllowOrigins {
		if o == "*" || o == origin {
			allowed = true
			break
		}
	}
	if !allowed {
		if r.Method == http.MethodOptions {
			w.WriteHeader(http.StatusForbidden)
			return false
		}
		return true
	}
	w.Header().Set("Access-Control-Allow-Origin", origin)
	wildcard := false
	for _, o := range c.AllowOrigins {
		if o == "*" {
			wildcard = true
			break
		}
	}
	// Runtime backstop for cors-no-wildcard-with-credentials: never emit a
	// credentialed response for a wildcard-origin route, even if an invalid
	// config somehow reached the running gateway (manual edit, a gwlint bug,
	// a future rule change).
	if c.AllowCredentials && !wildcard {
		w.Header().Set("Access-Control-Allow-Credentials", "true")
	}
	if r.Method == http.MethodOptions {
		allowMethods := "GET, POST, PUT, PATCH, DELETE, OPTIONS"
		if len(methods) > 0 {
			allowMethods = strings.Join(methods, ", ") + ", OPTIONS"
		}
		w.Header().Set("Access-Control-Allow-Methods", allowMethods)
		w.Header().Set("Access-Control-Allow-Headers", "Authorization, Content-Type, X-API-Key")
	}
	return true
}

func (h *Handler) authenticate(r *http.Request, m *Matched) error {
	switch m.Route.Auth.Type {
	case "jwt", "oauth2":
		// oauth2 access tokens here are JWTs validated via JWKS (issuer,
		// audience, required scopes, with JWKS caching) -- the same
		// mechanics as the jwt auth type, so oauth2 reuses that path
		// rather than duplicating JWT/JWKS verification logic.
		authz := r.Header.Get("Authorization")
		if !strings.HasPrefix(authz, "Bearer ") {
			return fmt.Errorf("missing bearer token")
		}
		token := strings.TrimPrefix(authz, "Bearer ")
		_, err := auth.VerifyJWT(token, m.Route.Auth.JWKSURL, m.Route.Auth.Issuer, m.Route.Auth.Audience, m.Route.Auth.Scopes, h.JWKS)
		return err
	case "api_key":
		presented := r.Header.Get("X-API-Key")
		if presented == "" || !auth.VerifyAPIKey(presented, m.Route.Auth.APIKeyHashed) {
			return fmt.Errorf("invalid api key")
		}
		return nil
	case "mtls":
		policy := auth.MTLSPolicy{Required: true, ClientCAFile: m.Route.Auth.ClientCA}
		if r.TLS == nil {
			return auth.VerifyClientCert(nil, policy)
		}
		return auth.VerifyClientCert(r.TLS.PeerCertificates, policy)
	default:
		return fmt.Errorf("route has no auth type configured")
	}
}

// isTimeoutErr reports whether err represents a network-level timeout
// (e.g. the upstream didn't respond within the route's configured
// timeout), as opposed to a connection refused/reset or other transport
// failure, so upstream outcomes can be labeled distinctly.
func isTimeoutErr(err error) bool {
	var netErr interface{ Timeout() bool }
	if errors.As(err, &netErr) {
		return netErr.Timeout()
	}
	return false
}

// isIdempotent reports whether retrying m on transport failure is safe.
func isIdempotent(method string) bool {
	switch method {
	case http.MethodGet, http.MethodHead, http.MethodPut, http.MethodDelete, http.MethodOptions:
		return true
	default:
		return false
	}
}

func (h *Handler) breakerFor(upstream string) *resilience.Breaker {
	h.mu.Lock()
	defer h.mu.Unlock()
	b, ok := h.breakers[upstream]
	if !ok {
		b = &resilience.Breaker{Threshold: h.breakerThreshold, Cooldown: h.breakerCooldown}
		h.breakers[upstream] = b
	}
	return b
}

func (h *Handler) breakerAllows(upstream string) bool {
	return h.breakerFor(upstream).Allow()
}

func (h *Handler) breakerRecord(upstream string, success bool) {
	b := h.breakerFor(upstream)
	if success {
		b.RecordSuccess()
		return
	}
	b.RecordFailure()
}

func (h *Handler) proxy(w http.ResponseWriter, r *http.Request, m *Matched, reqID string) {
	if !h.breakerAllows(m.Route.Upstream) {
		http.Error(w, "upstream circuit open", http.StatusServiceUnavailable)
		return
	}

	target := m.Upstream.URL + m.RewrittenPath
	if r.URL.RawQuery != "" {
		target += "?" + r.URL.RawQuery
	}

	timeout := 10 * time.Second
	if m.Upstream.TimeoutMs > 0 {
		timeout = time.Duration(m.Upstream.TimeoutMs) * time.Millisecond
	}

	var body []byte
	if r.Body != nil {
		var readErr error
		body, readErr = io.ReadAll(r.Body)
		if readErr != nil {
			// http.MaxBytesReader surfaces an oversized body as a
			// *http.MaxBytesError; forwarding the partially-read bytes
			// would silently bypass the route's size limit, so reject
			// outright. Any other read error (e.g. client disconnect
			// mid-upload) is a transport problem, not a size violation.
			var maxBytesErr *http.MaxBytesError
			if errors.As(readErr, &maxBytesErr) {
				http.Error(w, "request body too large", http.StatusRequestEntityTooLarge)
			} else {
				http.Error(w, "error reading request body", http.StatusBadRequest)
			}
			return
		}
	}

	if m.Route.RequestSchema != nil {
		// Validate even an empty body: a route with RequestSchema (e.g.
		// required fields) must reject a client that omits the body
		// entirely, not just one that sends a malformed non-empty body.
		// An empty body is treated as "{}" for schema-validation purposes
		// so a schema with no required fields still accepts it, while one
		// with required fields correctly rejects it.
		validateBody := body
		if len(validateBody) == 0 {
			validateBody = []byte("{}")
		}
		if err := validate.Against(m.Route.RequestSchema, validateBody); err != nil {
			// A validation error message echoes the offending value verbatim
			// (e.g. `.auth.api_key: value "sk_live_..." is not at least 32
			// character(s)`), so redact it through internal/redact before
			// logging -- otherwise a rejected request's secret-shaped field
			// value (an API key, token, or password a caller sent, even if
			// malformed/rejected) leaks into the gateway's own logs. The raw
			// request path can itself carry secret- or PII-shaped path
			// parameters (e.g. /v1/users/<ssn>) that RedactPathSegments only
			// catches when they happen to be secret-shaped; log the route's
			// own template (e.g. /v1/widgets) instead of the raw incoming
			// path so nothing path-shaped the client sent ever reaches logs.
			log.Printf("request validation failed for %s %s: %v", r.Method, m.Route.Path, redact.RedactSchemaError(err.Error()))
			h.incOutcome("request_validations_total", "Request schema validation outcomes by route and result", m.Route.Path, "fail")
			http.Error(w, "request body does not match the route's schema", http.StatusBadRequest)
			return
		}
		h.incOutcome("request_validations_total", "Request schema validation outcomes by route and result", m.Route.Path, "pass")
	}

	maxAttempts := 1
	if isIdempotent(r.Method) {
		maxAttempts = h.backoff.MaxAttempts
		if maxAttempts <= 0 {
			maxAttempts = retryMaxAttempts
		}
	}

	var resp *http.Response
	var err error
	for attempt := 0; attempt < maxAttempts; attempt++ {
		if attempt > 0 {
			time.Sleep(h.backoff.Delay(attempt, rand.Float64()))
		}
		var outReq *http.Request
		outReq, err = http.NewRequest(r.Method, target, bytesReader(body))
		if err != nil {
			http.Error(w, "bad gateway", http.StatusBadGateway)
			return
		}
		outReq.Header = r.Header.Clone()
		outReq.Header.Set("X-Request-Id", reqID)
		applyHeaderTransforms(outReq.Header, m.Route.Headers)

		client := h.client
		if timeout != 10*time.Second {
			client = &http.Client{Timeout: timeout, Transport: h.client.Transport}
		}
		resp, err = client.Do(outReq)
		if err == nil && resp.StatusCode < 500 {
			break
		}
		if err == nil && attempt < maxAttempts-1 {
			resp.Body.Close()
		}
	}

	w.Header().Set("X-Request-Id", reqID)

	if err != nil {
		h.breakerRecord(m.Route.Upstream, false)
		if isTimeoutErr(err) {
			h.incOutcome("upstream_requests_total", "Upstream request outcomes by route and result", m.Route.Path, "timeout")
		} else {
			h.incOutcome("upstream_requests_total", "Upstream request outcomes by route and result", m.Route.Path, "failure")
		}
		http.Error(w, "upstream unavailable", http.StatusBadGateway)
		return
	}
	if resp.StatusCode < 500 {
		h.incOutcome("upstream_requests_total", "Upstream request outcomes by route and result", m.Route.Path, "success")
	} else {
		h.incOutcome("upstream_requests_total", "Upstream request outcomes by route and result", m.Route.Path, "failure")
	}
	h.breakerRecord(m.Route.Upstream, resp.StatusCode < 500)
	defer resp.Body.Close()
	for k, vs := range resp.Header {
		for _, v := range vs {
			w.Header().Add(k, v)
		}
	}
	w.WriteHeader(resp.StatusCode)
	io.Copy(w, resp.Body)
}

// applyHeaderTransforms applies a route's configured header rename, remove
// and add transforms (in that order) to an outbound request's headers.
func applyHeaderTransforms(h http.Header, cfg config.Headers) {
	for oldName, newName := range cfg.Rename {
		if v := h.Get(oldName); v != "" {
			h.Del(oldName)
			h.Set(newName, v)
		}
	}
	for _, name := range cfg.Remove {
		h.Del(name)
	}
	for name, value := range cfg.Add {
		h.Set(name, value)
	}
}

func bytesReader(b []byte) io.Reader {
	if b == nil {
		return nil
	}
	return strings.NewReader(string(b))
}

var requestCounter int64

func requestID() string {
	n := atomic.AddInt64(&requestCounter, 1)
	return fmt.Sprintf("req-%d-%d", time.Now().UnixNano(), n)
}
