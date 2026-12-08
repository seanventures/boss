// Command echo-upstream is a tiny mock backend used by docker-compose so the
// gateway demo has something real to proxy to, with no external services.
//
// It also doubles as a demo identity provider: it generates an RSA key pair
// at startup, publishes the public half as a JWKS document, and can sign a
// demo JWT against its own key so `make run-staging` has a real JWT to send
// without depending on any external auth service.
package main

import (
	"crypto"
	"crypto/rand"
	"crypto/rsa"
	"crypto/sha256"
	"crypto/tls"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/base64"
	"encoding/json"
	"encoding/pem"
	"log"
	"math/big"
	"net"
	"net/http"
	"os"
	"time"
)

// selfSignedCert generates an ephemeral self-signed TLS certificate (valid
// for the docker-compose service names this mock is reachable as) so the
// demo can terminate TLS without depending on any externally-issued
// certificate. The private key never leaves this process; only the public
// certificate is written to certOutFile for the gateway to trust as its CA.
func selfSignedCert(priv *rsa.PrivateKey, dnsNames []string) (tls.Certificate, []byte, error) {
	tmpl := &x509.Certificate{
		SerialNumber: big.NewInt(1),
		Subject:      pkix.Name{CommonName: dnsNames[0]},
		NotBefore:    time.Now().Add(-time.Hour),
		NotAfter:     time.Now().Add(24 * time.Hour),
		KeyUsage:     x509.KeyUsageKeyEncipherment | x509.KeyUsageDigitalSignature | x509.KeyUsageCertSign,
		ExtKeyUsage:  []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth},
		IsCA:         true,
		BasicConstraintsValid: true,
		DNSNames:     dnsNames,
		IPAddresses:  []net.IP{net.ParseIP("127.0.0.1")},
	}
	der, err := x509.CreateCertificate(rand.Reader, tmpl, tmpl, &priv.PublicKey, priv)
	if err != nil {
		return tls.Certificate{}, nil, err
	}
	certPEM := pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: der})
	keyPEM := pem.EncodeToMemory(&pem.Block{Type: "RSA PRIVATE KEY", Bytes: x509.MarshalPKCS1PrivateKey(priv)})
	cert, err := tls.X509KeyPair(certPEM, keyPEM)
	if err != nil {
		return tls.Certificate{}, nil, err
	}
	return cert, certPEM, nil
}

func b64url(b []byte) string {
	return base64.RawURLEncoding.EncodeToString(b)
}

func signDemoJWT(priv *rsa.PrivateKey, kid, issuer, audience, scope string) (string, error) {
	header := map[string]any{"alg": "RS256", "typ": "JWT", "kid": kid}
	claims := map[string]any{
		"iss":   issuer,
		"aud":   audience,
		"scope": scope,
		"exp":   time.Now().Add(time.Hour).Unix(),
	}
	hb, _ := json.Marshal(header)
	cb, _ := json.Marshal(claims)
	signingInput := b64url(hb) + "." + b64url(cb)
	hashed := sha256.Sum256([]byte(signingInput))
	sig, err := rsa.SignPKCS1v15(rand.Reader, priv, crypto.SHA256, hashed[:])
	if err != nil {
		return "", err
	}
	return signingInput + "." + b64url(sig), nil
}

func main() {
	port := os.Getenv("PORT")
	if port == "" {
		port = "9000"
	}
	name := os.Getenv("UPSTREAM_NAME")
	if name == "" {
		name = "mock-upstream"
	}
	issuer := os.Getenv("DEMO_JWT_ISSUER")
	if issuer == "" {
		issuer = "https://issuer.lumenpay.example"
	}
	audience := os.Getenv("DEMO_JWT_AUDIENCE")
	if audience == "" {
		audience = "northgate"
	}
	scope := os.Getenv("DEMO_JWT_SCOPE")
	if scope == "" {
		scope = "payments.read"
	}
	const kid = "demo-key-1"

	priv, err := rsa.GenerateKey(rand.Reader, 2048)
	if err != nil {
		log.Fatalf("generate demo signing key: %v", err)
	}

	http.HandleFunc("/.well-known/jwks.json", func(w http.ResponseWriter, r *http.Request) {
		nBytes := priv.PublicKey.N.Bytes()
		eBytes := big.NewInt(int64(priv.PublicKey.E)).Bytes()
		w.Header().Set("Content-Type", "application/json")
		json.NewEncoder(w).Encode(map[string]any{
			"keys": []any{
				map[string]any{
					"kty": "RSA",
					"kid": kid,
					"use": "sig",
					"alg": "RS256",
					"n":   b64url(nBytes),
					"e":   b64url(eBytes),
				},
			},
		})
	})

	http.HandleFunc("/demo/token", func(w http.ResponseWriter, r *http.Request) {
		// Allow callers to request a token for a different scope than the
		// DEMO_JWT_SCOPE default (e.g. ?scope=payments.write), so a single
		// running demo upstream can mint tokens for routes with different
		// required scopes without restarting with a different env var.
		tokenScope := scope
		if qs := r.URL.Query().Get("scope"); qs != "" {
			tokenScope = qs
		}
		tok, err := signDemoJWT(priv, kid, issuer, audience, tokenScope)
		if err != nil {
			http.Error(w, "failed to sign demo token", http.StatusInternalServerError)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		json.NewEncoder(w).Encode(map[string]any{"token": tok})
	})

	http.HandleFunc("/", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		json.NewEncoder(w).Encode(map[string]any{
			"upstream": name,
			"path":     r.URL.Path,
			"method":   r.Method,
		})
	})
	host := os.Getenv("HOST")
	if host == "" {
		host = "0.0.0.0"
	}
	addr := host + ":" + port

	certOutFile := os.Getenv("CERT_OUT_FILE")
	if certOutFile == "" {
		log.Printf("echo-upstream %q listening on %s (plain HTTP, no CERT_OUT_FILE set)", name, addr)
		log.Fatal(http.ListenAndServe(addr, nil))
		return
	}

	dnsNames := []string{"localhost"}
	if name != "" {
		dnsNames = append(dnsNames, name)
	}
	if hostname := os.Getenv("TLS_HOSTNAME"); hostname != "" {
		dnsNames = append(dnsNames, hostname)
	}
	cert, certPEM, err := selfSignedCert(priv, dnsNames)
	if err != nil {
		log.Fatalf("generate self-signed TLS cert: %v", err)
	}
	if err := os.WriteFile(certOutFile, certPEM, 0644); err != nil {
		log.Fatalf("write TLS cert to %s: %v", certOutFile, err)
	}

	server := &http.Server{
		Addr:      addr,
		TLSConfig: &tls.Config{Certificates: []tls.Certificate{cert}},
	}
	log.Printf("echo-upstream %q listening on %s over TLS (self-signed cert written to %s; jwks at /.well-known/jwks.json, demo token at /demo/token)", name, addr, certOutFile)
	log.Fatal(server.ListenAndServeTLS("", ""))
}
