package proxy

import (
	"net/http"
	"path"
	"sort"
	"strings"

	"northgate/internal/config"
)

// Matched is a resolved route plus the tenant and upstream it belongs to,
// and the upstream path to use after any configured rewrite.
type Matched struct {
	Tenant      *config.TenantConfig
	Route       *config.Route
	Upstream    config.Upstream
	RewrittenPath string
}

// Match finds the first route, across every tenant in snap, whose host,
// path and method match req. A route with no Host matches any request
// host. Path matching is exact unless the route sets PathPrefix, in which
// case it matches any request path sharing that prefix. If the route sets
// Rewrite, the matched prefix is replaced with Rewrite for the upstream
// request.
func Match(snap *config.Snapshot, req *http.Request) (*Matched, bool) {
	if snap == nil {
		return nil, false
	}
	host := req.Host
	if i := strings.IndexByte(host, ':'); i >= 0 {
		host = host[:i]
	}

	// Normalize the path before it is used for either matching or
	// rewriting: path.Clean collapses "." and ".." segments, so a request
	// like "/v1/../internal/debug" is matched (and forwarded upstream) as
	// "/internal/debug", never as a disguised "/v1/..." prefix match.
	reqPath := path.Clean(req.URL.Path)
	if !strings.HasPrefix(reqPath, "/") {
		reqPath = "/" + reqPath
	}

	tenantIDs := make([]string, 0, len(snap.Tenants))
	for id := range snap.Tenants {
		tenantIDs = append(tenantIDs, id)
	}
	sort.Strings(tenantIDs)

	// A CORS preflight request carries the real method it is asking
	// permission for in Access-Control-Request-Method, not in req.Method
	// (which is always OPTIONS). Two routes can share the same host+path
	// but allow different methods (e.g. a GET route and a POST route on
	// the same path with different CORS policies); matching on req.Method
	// alone would always pick the first such route regardless of which
	// method the preflight is actually for, so the wrong route's CORS
	// policy would answer every preflight on that path. When this header
	// is present, match against it instead so the preflight resolves to
	// the same route the real request would.
	matchMethod := req.Method
	if req.Method == http.MethodOptions {
		if want := req.Header.Get("Access-Control-Request-Method"); want != "" {
			matchMethod = want
		}
	}

	for _, id := range tenantIDs {
		tenant := snap.Tenants[id]
		for i := range tenant.Routes {
			route := &tenant.Routes[i]
			if route.Host != "" && route.Host != host {
				continue
			}
			if !pathMatches(route, reqPath) {
				continue
			}
			if !methodAllowed(route.Methods, matchMethod) {
				continue
			}
			up, ok := tenant.Upstreams[route.Upstream]
			if !ok {
				continue
			}
			return &Matched{Tenant: tenant, Route: route, Upstream: up, RewrittenPath: rewritePath(route, reqPath)}, true
		}
	}
	return nil, false
}

func pathMatches(route *config.Route, reqPath string) bool {
	if route.PathPrefix {
		return strings.HasPrefix(reqPath, route.Path)
	}
	return route.Path == reqPath
}

// rewritePath applies the route's configured rewrite, replacing the
// matched route.Path prefix with route.Rewrite. Non-prefix routes with a
// rewrite configured replace the whole path.
func rewritePath(route *config.Route, reqPath string) string {
	if route.Rewrite == "" {
		return reqPath
	}
	if route.PathPrefix && strings.HasPrefix(reqPath, route.Path) {
		return route.Rewrite + strings.TrimPrefix(reqPath, route.Path)
	}
	return route.Rewrite
}

func methodAllowed(methods []string, method string) bool {
	if method == http.MethodOptions {
		// A CORS preflight must reach ServeHTTP's dedicated OPTIONS branch
		// regardless of the route's configured methods, so applyCORS gets a
		// chance to answer it; the route's actual method list still gates
		// every non-OPTIONS request normally.
		return true
	}
	if len(methods) == 0 {
		// A route with no configured methods allows nothing, not everything:
		// the schema requires methods to be non-empty, so an empty list here
		// means the route is misconfigured and must fail closed.
		return false
	}
	for _, m := range methods {
		if m == method {
			return true
		}
	}
	return false
}
