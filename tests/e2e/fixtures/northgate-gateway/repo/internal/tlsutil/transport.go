// Package tlsutil provides an outbound HTTP transport that additionally
// trusts one or more CAs named by the UPSTREAM_CA_FILE environment
// variable, on top of the system roots. It exists so the demo's
// self-signed mock upstreams can terminate real TLS without weakening
// verification for any other upstream the gateway talks to.
package tlsutil

import (
	"crypto/tls"
	"crypto/x509"
	"log"
	"net/http"
	"os"
	"strings"
)

// UpstreamTransport returns http.DefaultTransport unless UPSTREAM_CA_FILE
// is set and names at least one readable certificate, in which case it
// returns a transport that also trusts those certificates.
//
// UPSTREAM_CA_FILE may name a single CA file, or multiple CA files
// separated by commas or colons (e.g. when a deployment proxies to more
// than one self-signed upstream, such as both Lumen's and Orbit's mock
// upstreams in docker-compose.yml, each of which has its own cert) --
// every named file is loaded into the same trust pool.
func UpstreamTransport() http.RoundTripper {
	caFileEnv := os.Getenv("UPSTREAM_CA_FILE")
	if caFileEnv == "" {
		return http.DefaultTransport
	}

	pool, err := x509.SystemCertPool()
	if err != nil || pool == nil {
		pool = x509.NewCertPool()
	}

	anyLoaded := false
	for _, caFile := range splitCAFileList(caFileEnv) {
		caPEM, err := os.ReadFile(caFile)
		if err != nil {
			log.Printf("UPSTREAM_CA_FILE entry %q unreadable, skipping: %v", caFile, err)
			continue
		}
		if !pool.AppendCertsFromPEM(caPEM) {
			log.Printf("UPSTREAM_CA_FILE entry %q contains no usable certificate, skipping", caFile)
			continue
		}
		anyLoaded = true
	}
	if !anyLoaded {
		log.Printf("UPSTREAM_CA_FILE %q named no usable certificate, falling back to system roots only", caFileEnv)
		return http.DefaultTransport
	}

	transport := http.DefaultTransport.(*http.Transport).Clone()
	transport.TLSClientConfig = &tls.Config{RootCAs: pool}
	return transport
}

// splitCAFileList splits UPSTREAM_CA_FILE on commas or colons (whichever
// is present) and trims whitespace from each entry, so a single-file
// value (the common case) behaves exactly as before.
func splitCAFileList(v string) []string {
	sep := ","
	if strings.Contains(v, ":") && !strings.Contains(v, ",") {
		sep = ":"
	}
	parts := strings.Split(v, sep)
	out := make([]string, 0, len(parts))
	for _, p := range parts {
		p = strings.TrimSpace(p)
		if p != "" {
			out = append(out, p)
		}
	}
	return out
}
