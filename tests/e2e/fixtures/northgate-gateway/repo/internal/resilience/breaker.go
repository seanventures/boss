package resilience

import (
	"sync"
	"time"
)

type breakerPhase int

const (
	phaseClosed breakerPhase = iota
	phaseOpen
	phaseHalfOpen
)

// Breaker is a per-upstream circuit breaker with a half-open probe state:
// Threshold consecutive failures trips it open for Cooldown; after the
// cooldown elapses, exactly one trial request is let through (half-open) --
// its success closes the breaker, its failure re-opens it for another
// Cooldown.
type Breaker struct {
	Threshold int
	Cooldown  time.Duration
	Now       func() time.Time

	mu                  sync.Mutex
	phase               breakerPhase
	consecutiveFailures int
	openUntil           time.Time
}

func (b *Breaker) now() time.Time {
	if b.Now != nil {
		return b.Now()
	}
	return time.Now()
}

func (b *Breaker) threshold() int {
	if b.Threshold <= 0 {
		return 5
	}
	return b.Threshold
}

func (b *Breaker) cooldown() time.Duration {
	if b.Cooldown <= 0 {
		return 5 * time.Second
	}
	return b.Cooldown
}

// Allow reports whether a request may proceed to the upstream right now.
// In the open phase it denies until the cooldown elapses, at which point it
// transitions to half-open and allows exactly one trial request through.
func (b *Breaker) Allow() bool {
	b.mu.Lock()
	defer b.mu.Unlock()

	switch b.phase {
	case phaseClosed:
		return true
	case phaseOpen:
		if b.now().Before(b.openUntil) {
			return false
		}
		b.phase = phaseHalfOpen
		return true
	case phaseHalfOpen:
		// Only the single in-flight trial may proceed; any other request
		// arriving concurrently is denied until that trial resolves.
		return false
	default:
		return true
	}
}

// RecordSuccess reports a successful upstream call. In half-open it closes
// the breaker and resets the failure count; in closed it resets the count.
func (b *Breaker) RecordSuccess() {
	b.mu.Lock()
	defer b.mu.Unlock()
	b.consecutiveFailures = 0
	b.phase = phaseClosed
}

// RecordFailure reports a failed upstream call. In closed it increments the
// failure count, tripping open at the threshold; in half-open the failed
// trial immediately re-opens the breaker for another cooldown.
func (b *Breaker) RecordFailure() {
	b.mu.Lock()
	defer b.mu.Unlock()
	if b.phase == phaseHalfOpen {
		b.phase = phaseOpen
		b.openUntil = b.now().Add(b.cooldown())
		return
	}
	b.consecutiveFailures++
	if b.consecutiveFailures >= b.threshold() {
		b.phase = phaseOpen
		b.openUntil = b.now().Add(b.cooldown())
	}
}
