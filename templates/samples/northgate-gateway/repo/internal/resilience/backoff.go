// Package resilience provides upstream-retry backoff and a circuit breaker
// with a half-open probe state, shared by the proxy handler.
package resilience

import "time"

// Backoff computes exponential retry delays with jitter. Attempt is
// 1-indexed (the delay before the 2nd try is Delay(1), etc. -- there is no
// delay before the first attempt).
type Backoff struct {
	BaseDelay   time.Duration
	MaxAttempts int
}

// DefaultBackoff is used when a Backoff's fields are left zero.
func (b Backoff) withDefaults() Backoff {
	if b.BaseDelay <= 0 {
		b.BaseDelay = 50 * time.Millisecond
	}
	if b.MaxAttempts <= 0 {
		b.MaxAttempts = 3
	}
	return b
}

// Delay returns the backoff duration before retry attempt n (n >= 1):
// base * 2^(n-1), jittered by +/-50% using rand (a value in [0,1)).
func (b Backoff) Delay(n int, rand float64) time.Duration {
	b = b.withDefaults()
	if n < 1 {
		n = 1
	}
	base := b.BaseDelay
	for i := 1; i < n; i++ {
		base *= 2
	}
	jitterFactor := 0.5 + rand // in [0.5, 1.5)
	return time.Duration(float64(base) * jitterFactor)
}
