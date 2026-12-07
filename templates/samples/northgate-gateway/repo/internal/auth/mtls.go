package auth

import (
	"crypto/x509"
	"fmt"
	"os"
	"sync"
)

// MTLSPolicy describes the client-certificate requirement for a route,
// including the trust anchor its certificate must chain to.
type MTLSPolicy struct {
	Required bool
	// ClientCAFile is the path to a PEM-encoded CA bundle. When Required is
	// true, ClientCAFile must be non-empty: a presented certificate is
	// rejected unless it chains to one of the CAs in that bundle.
	ClientCAFile string
}

// caPoolCache memoizes the parsed cert pool per CA file path so repeated
// per-request verification doesn't re-read and re-parse the PEM bundle from
// disk on every request.
var (
	caPoolMu    sync.Mutex
	caPoolCache = map[string]*x509.CertPool{}
)

func loadCAPool(path string) (*x509.CertPool, error) {
	caPoolMu.Lock()
	defer caPoolMu.Unlock()
	if pool, ok := caPoolCache[path]; ok {
		return pool, nil
	}
	pem, err := os.ReadFile(path)
	if err != nil {
		return nil, fmt.Errorf("read client_ca %q: %w", path, err)
	}
	pool := x509.NewCertPool()
	if !pool.AppendCertsFromPEM(pem) {
		return nil, fmt.Errorf("client_ca %q contains no usable certificate", path)
	}
	caPoolCache[path] = pool
	return pool, nil
}

// VerifyClientCert fails closed on any missing, expired, invalid, or
// untrusted cert when the policy requires mTLS. A certificate is only
// accepted if it chains to the CA pool loaded from policy.ClientCAFile --
// expiry/validity-window checks alone (the previous behavior) let any
// self-signed or arbitrary certificate pass, since x509.Certificate.Verify
// performs both the chain-of-trust and time-window checks together.
func VerifyClientCert(chain []*x509.Certificate, policy MTLSPolicy) error {
	if !policy.Required {
		return nil
	}
	if len(chain) == 0 {
		return fmt.Errorf("mtls required but no client certificate presented")
	}
	if policy.ClientCAFile == "" {
		return fmt.Errorf("mtls required but no client_ca configured; refusing to accept an unverifiable certificate")
	}
	pool, err := loadCAPool(policy.ClientCAFile)
	if err != nil {
		return fmt.Errorf("mtls trust anchor unavailable: %w", err)
	}
	intermediates := x509.NewCertPool()
	for _, c := range chain[1:] {
		intermediates.AddCert(c)
	}
	if _, err := chain[0].Verify(x509.VerifyOptions{
		Roots:         pool,
		Intermediates: intermediates,
		KeyUsages:     []x509.ExtKeyUsage{x509.ExtKeyUsageClientAuth},
	}); err != nil {
		return fmt.Errorf("mtls client certificate does not chain to configured client_ca: %w", err)
	}
	return nil
}
