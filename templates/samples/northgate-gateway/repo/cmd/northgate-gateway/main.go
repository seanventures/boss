package main

import (
	"crypto/tls"
	"crypto/x509"
	"log"
	"net/http"
	"os"
	"time"

	"northgate/internal/auth"
	"northgate/internal/config"
	"northgate/internal/metrics"
	"northgate/internal/proxy"
	"northgate/internal/ratelimit"
)

const version = "0.1.0"

// readyzHandler reports the tri-state readiness the PRD requires: 503
// "config not loaded" before any config has ever loaded, 200 "ready" once
// one has (whether or not a later reload was rejected -- state.Ready()
// never un-sets once true, and the rejection itself is logged separately
// by config.ReloadOnce/Watch).
func readyzHandler(state *config.ReloadState) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		if state.Ready() {
			w.WriteHeader(http.StatusOK)
			w.Write([]byte("ready"))
			return
		}
		w.WriteHeader(http.StatusServiceUnavailable)
		w.Write([]byte("config not loaded"))
	}
}

// routeRequiresClientCA reports whether any route in snap (which may be nil
// if the initial config load failed) declares auth.type: mtls -- such a
// route needs the TLS listener itself to verify client certificate chains
// via a configured CA pool, not just the per-route check in the handler.
func routeRequiresClientCA(snap *config.Snapshot) bool {
	if snap == nil {
		return false
	}
	for _, tenant := range snap.Tenants {
		for _, r := range tenant.Routes {
			if r.Auth.Type == "mtls" {
				return true
			}
		}
	}
	return false
}

func getenv(key, fallback string) string {
	if v := os.Getenv(key); v != "" {
		return v
	}
	return fallback
}

func main() {
	host := getenv("HOST", "0.0.0.0")
	port := getenv("PORT", "8080")
	configDir := getenv("CONFIG_DIR", "config")

	store := &config.Store{}
	state := &config.ReloadState{}
	limiter := ratelimit.NewLimiter(1000, 1000)

	reg := metrics.NewRegistry()
	if err := config.ReloadOnce(configDir, store, state, reg); err != nil {
		// A broken initial config must not crash the process: start
		// unready (/readyz reports 503 "config not loaded") rather than
		// aborting, so the gateway can still be fixed by a later reload
		// instead of needing a restart.
		log.Printf("initial config load failed, starting unready: %v", err)
	}

	go config.Watch(configDir, 300*time.Millisecond, store, state, reg, func(snap *config.Snapshot, err error) {
		if err == nil {
			limiter.Reset()
		}
	})

	jwks := auth.NewJWKSCache()
	handler := proxy.NewHandler(store, jwks, limiter)
	handler.SetMetricsRegistry(reg)
	proxy.SetPIIFieldsLookup(func(tenant string) []string {
		snap := store.Current()
		if snap == nil {
			return nil
		}
		if t, ok := snap.Tenants[tenant]; ok {
			return t.PIIFields
		}
		return nil
	})

	mux := http.NewServeMux()
	mux.HandleFunc("/healthz", func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
		w.Write([]byte("ok"))
	})
	mux.HandleFunc("/readyz", readyzHandler(state))
	mux.HandleFunc("/metrics", func(w http.ResponseWriter, r *http.Request) {
		metrics.RenderMetricsHandler(reg, version)(w, r)
	})
	mux.Handle("/", handler)

	instrumented := metrics.Middleware(reg, "/metrics", handler.RouteTemplate, mux)

	addr := host + ":" + port

	// mTLS is opt-in per deployment: setting MTLS_CERT_FILE/MTLS_KEY_FILE
	// (and, for requiring client certs, MTLS_CLIENT_CA_FILE) switches this
	// instance's listener to TLS with client-certificate support, which
	// routes with auth.type: mtls (and partner-sensitive tenants) need --
	// without it, r.TLS is always nil and such routes could never pass.
	//
	// When no MTLS_CLIENT_CA_FILE is configured at the listener level, the
	// TLS handshake itself performs no chain verification on any presented
	// certificate (ClientAuth stays at its zero behavior otherwise) --
	// trust is NOT established here. The actual authorization decision for
	// auth.type: mtls routes is made per-route in
	// internal/proxy/handler.go's authenticate(), which loads the route's
	// own auth.client_ca and fails closed (auth.VerifyClientCert) if that
	// presented certificate doesn't chain to it, regardless of what (if
	// anything) this listener-level CA pool verified. The listener-level
	// MTLS_CLIENT_CA_FILE is only a coarse, deployment-wide trust anchor
	// for TLS termination; per-route trust is always re-checked below.
	certFile, keyFile := getenv("MTLS_CERT_FILE", ""), getenv("MTLS_KEY_FILE", "")
	if certFile != "" && keyFile != "" {
		tlsConfig := &tls.Config{ClientAuth: tls.RequestClientCert}
		clientCAFile := getenv("MTLS_CLIENT_CA_FILE", "")
		if clientCAFile != "" {
			caPEM, err := os.ReadFile(clientCAFile)
			if err != nil {
				log.Fatalf("MTLS_CLIENT_CA_FILE %q unreadable: %v", clientCAFile, err)
			}
			pool := x509.NewCertPool()
			if !pool.AppendCertsFromPEM(caPEM) {
				log.Fatalf("MTLS_CLIENT_CA_FILE %q contains no usable certificate", clientCAFile)
			}
			tlsConfig.ClientCAs = pool
			tlsConfig.ClientAuth = tls.VerifyClientCertIfGiven
		} else if routeRequiresClientCA(store.Current()) {
			// Any route whose auth.type is mtls declares (and validateTenant
			// requires) a client_ca, so per-route verification in
			// internal/proxy/handler.go would still fail closed -- but
			// requesting a client cert at the listener with no CA configured
			// at all (tls.RequestClientCert performs no verification
			// whatsoever) means any certificate, however bogus, is "accepted"
			// at the TLS layer and handed to the handler. Refuse to start
			// rather than run a TLS listener that silently offers no chain
			// verification for a deployment that has mTLS routes configured.
			log.Fatalf("TLS is enabled and a configured route requires auth.type: mtls (client_ca), but MTLS_CLIENT_CA_FILE is unset; refusing to start a listener that cannot verify client certificate chains")
		}
		server := &http.Server{Addr: addr, Handler: instrumented, TLSConfig: tlsConfig}
		log.Printf("northgate-gateway listening on %s with mTLS support (config dir %s)", addr, configDir)
		if err := server.ListenAndServeTLS(certFile, keyFile); err != nil {
			log.Fatalf("server error: %v", err)
		}
		return
	}

	log.Printf("northgate-gateway listening on %s (config dir %s)", addr, configDir)
	if err := http.ListenAndServe(addr, instrumented); err != nil {
		log.Fatalf("server error: %v", err)
	}
}
