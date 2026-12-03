package auth

import (
	"crypto/sha256"
	"crypto/subtle"
	"encoding/hex"
)

// HashAPIKey returns the stored, hashed form of a plaintext API key.
func HashAPIKey(plaintext string) string {
	sum := sha256.Sum256([]byte(plaintext))
	return hex.EncodeToString(sum[:])
}

// VerifyAPIKey compares a presented plaintext key against a stored hash in
// constant time.
func VerifyAPIKey(presented, storedHash string) bool {
	got := HashAPIKey(presented)
	return subtle.ConstantTimeCompare([]byte(got), []byte(storedHash)) == 1
}
