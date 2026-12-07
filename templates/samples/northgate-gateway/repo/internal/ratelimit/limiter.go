package ratelimit

import "sync"

// Limiter holds one token bucket per (tenant, route) pair, plus a single
// process-wide backstop bucket guarding traffic that hasn't resolved to a
// tenant yet.
type Limiter struct {
	mu       sync.Mutex
	buckets  map[string]*TokenBucket
	backstop *TokenBucket
}

func NewLimiter(backstopRPS, backstopBurst int) *Limiter {
	return &Limiter{
		buckets:  map[string]*TokenBucket{},
		backstop: NewTokenBucket(backstopRPS, backstopBurst),
	}
}

// AllowRoute enforces the per-tenant+route bucket, creating it on first use.
func (l *Limiter) AllowRoute(key string, rps, burst int) bool {
	l.mu.Lock()
	b, ok := l.buckets[key]
	if !ok {
		b = NewTokenBucket(rps, burst)
		l.buckets[key] = b
	}
	l.mu.Unlock()
	return b.Allow()
}

// Reset drops all per-route buckets, e.g. after a config reload changes
// limits.
func (l *Limiter) Reset() {
	l.mu.Lock()
	l.buckets = map[string]*TokenBucket{}
	l.mu.Unlock()
}

// AllowBackstop enforces the global pre-tenant-resolution backstop.
func (l *Limiter) AllowBackstop() bool {
	return l.backstop.Allow()
}
