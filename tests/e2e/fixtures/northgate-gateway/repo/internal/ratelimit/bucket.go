package ratelimit

import (
	"sync"
	"time"
)

// TokenBucket is a classic token-bucket limiter: it refills at rps tokens
// per second up to a maximum of burst.
type TokenBucket struct {
	mu         sync.Mutex
	rps        float64
	burst      float64
	tokens     float64
	lastRefill time.Time
}

func NewTokenBucket(rps, burst int) *TokenBucket {
	return &TokenBucket{
		rps:        float64(rps),
		burst:      float64(burst),
		tokens:     float64(burst),
		lastRefill: time.Now(),
	}
}

// Allow consumes one token if available and reports whether the request may
// proceed.
func (b *TokenBucket) Allow() bool {
	b.mu.Lock()
	defer b.mu.Unlock()
	now := time.Now()
	elapsed := now.Sub(b.lastRefill).Seconds()
	b.lastRefill = now
	b.tokens += elapsed * b.rps
	if b.tokens > b.burst {
		b.tokens = b.burst
	}
	if b.tokens < 1 {
		return false
	}
	b.tokens--
	return true
}
