package metrics

import (
	"net/http"
	"strconv"
	"time"
)

// RouteTemplateKey is the context-free way handlers communicate the
// matched route template (never the raw path) to the metrics middleware.
type routeTemplateCtxKey struct{}

type statusRecorder struct {
	http.ResponseWriter
	status int
}

func (s *statusRecorder) WriteHeader(code int) {
	s.status = code
	s.ResponseWriter.WriteHeader(code)
}

// Middleware wraps next, recording http_requests_total and
// http_request_duration_seconds for every request except scrapes of
// metricsPath itself. routeOf must return a template, e.g. "/v1/payments",
// never the literal request path for unmatched routes.
func Middleware(reg *Registry, metricsPath string, routeOf func(*http.Request) string, next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == metricsPath {
			next.ServeHTTP(w, r)
			return
		}
		rec := &statusRecorder{ResponseWriter: w, status: 200}
		started := time.Now()
		next.ServeHTTP(rec, r)
		route := routeOf(r)
		labels := map[string]string{"method": r.Method, "route": route, "status": strconv.Itoa(rec.status)}
		reg.IncCounter("http_requests_total", "Total HTTP requests", labels)
		reg.ObserveHistogram("http_request_duration_seconds", "HTTP request latency",
			map[string]string{"method": r.Method, "route": route}, time.Since(started).Seconds())
	})
}

func RenderMetricsHandler(reg *Registry, version string) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		reg.SetGauge("app_info", "Build info", map[string]string{"version": version}, 1)
		reg.SetGauge("app_uptime_seconds", "Process uptime in seconds", nil, reg.Uptime())
		w.Header().Set("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
		w.WriteHeader(http.StatusOK)
		w.Write([]byte(reg.Render()))
	}
}
