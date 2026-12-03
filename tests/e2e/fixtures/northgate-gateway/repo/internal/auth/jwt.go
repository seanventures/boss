package auth

import (
	"crypto"
	"crypto/rsa"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"time"
)

// Claims is the subset of JWT claims the gateway cares about.
type Claims struct {
	Issuer   string
	Audience string
	Scopes   []string
	Expiry   time.Time
}

type jwtHeader struct {
	Alg string `json:"alg"`
	Kid string `json:"kid"`
}

type jwtClaims struct {
	Iss   string `json:"iss"`
	Aud   string `json:"aud"`
	Scope string `json:"scope"`
	Exp   int64  `json:"exp"`
}

var ErrInvalidToken = errors.New("invalid token")

// VerifyJWT validates an RS256-signed compact JWT against the JWKS reachable
// at jwksURL, then checks issuer, audience, required scopes and expiry.
func VerifyJWT(token, jwksURL, wantIssuer, wantAudience string, wantScopes []string, cache *JWKSCache) (Claims, error) {
	parts := strings.Split(token, ".")
	if len(parts) != 3 {
		return Claims{}, ErrInvalidToken
	}
	headerJSON, err := base64.RawURLEncoding.DecodeString(parts[0])
	if err != nil {
		return Claims{}, ErrInvalidToken
	}
	var h jwtHeader
	if err := json.Unmarshal(headerJSON, &h); err != nil {
		return Claims{}, ErrInvalidToken
	}
	if h.Alg != "RS256" {
		return Claims{}, fmt.Errorf("unsupported alg %q", h.Alg)
	}

	pub, err := cache.Get(jwksURL, h.Kid)
	if err != nil {
		return Claims{}, fmt.Errorf("jwks lookup: %w", err)
	}

	sig, err := base64.RawURLEncoding.DecodeString(parts[2])
	if err != nil {
		return Claims{}, ErrInvalidToken
	}
	signingInput := parts[0] + "." + parts[1]
	hashed := sha256.Sum256([]byte(signingInput))
	if err := rsa.VerifyPKCS1v15(pub, crypto.SHA256, hashed[:], sig); err != nil {
		return Claims{}, fmt.Errorf("signature verification failed: %w", err)
	}

	claimsJSON, err := base64.RawURLEncoding.DecodeString(parts[1])
	if err != nil {
		return Claims{}, ErrInvalidToken
	}
	var c jwtClaims
	if err := json.Unmarshal(claimsJSON, &c); err != nil {
		return Claims{}, ErrInvalidToken
	}

	if c.Exp != 0 && time.Now().Unix() > c.Exp {
		return Claims{}, fmt.Errorf("token expired")
	}
	if wantIssuer != "" && c.Iss != wantIssuer {
		return Claims{}, fmt.Errorf("issuer mismatch")
	}
	if wantAudience != "" && c.Aud != wantAudience {
		return Claims{}, fmt.Errorf("audience mismatch")
	}
	gotScopes := strings.Fields(c.Scope)
	for _, want := range wantScopes {
		found := false
		for _, got := range gotScopes {
			if got == want {
				found = true
				break
			}
		}
		if !found {
			return Claims{}, fmt.Errorf("missing required scope %q", want)
		}
	}

	return Claims{Issuer: c.Iss, Audience: c.Aud, Scopes: gotScopes, Expiry: time.Unix(c.Exp, 0)}, nil
}
