package auth

import (
	"crypto/rsa"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"math/big"
	"net/http"
	"strings"
	"sync"
	"time"

	"northgate/internal/tlsutil"
)

type jwk struct {
	Kty string `json:"kty"`
	Kid string `json:"kid"`
	N   string `json:"n"`
	E   string `json:"e"`
}

type jwksDoc struct {
	Keys []jwk `json:"keys"`
}

type cachedSet struct {
	keys      map[string]*rsa.PublicKey
	fetchedAt time.Time
	err       error
}

// negativeCacheEntry records that a given (url, kid) pair was looked up and
// found absent from the JWKS as of lastSeen. Without this, a caller sending
// an unverified JWT header with a made-up kid forces a fresh JWKS fetch
// attempt (bounded only by the per-url minRefetch) on every single request;
// recording the miss lets repeated lookups for the same unknown kid within
// negativeCacheTTL be rejected immediately, with no further outbound
// fetches, regardless of how many distinct unknown kids an attacker cycles
// through for the same url.
type negativeCacheEntry struct {
	lastSeen time.Time
}

// fetchCall tracks one in-flight (possibly shared) outbound fetch for a
// single url: every concurrent caller gets a pointer to the same
// fetchCall and blocks on its done channel, which the one goroutine that
// actually performs the fetch closes after populating keys/err -- a
// closed channel can be received from by any number of goroutines, each
// getting the zero value immediately, so this safely broadcasts to every
// waiter regardless of how many there are.
type fetchCall struct {
	done chan struct{}
	keys map[string]*rsa.PublicKey
	err  error
}

// JWKSCache fetches and caches JWKS documents per issuer URL, serving a
// stale cache (up to staleTTL) if a refetch fails rather than failing open
// or closed outright.
type JWKSCache struct {
	mu          sync.Mutex
	sets        map[string]*cachedSet
	lastAttempt map[string]time.Time
	staleTTL    time.Duration
	minRefetch  time.Duration
	// maxKeyAge is the absolute upper bound on how long any key -- even one
	// still present in the last successfully fetched set -- is trusted
	// without a successful refetch. minRefetch alone only throttles *how
	// often* a refetch is attempted; it does not stop an issuer that is
	// unreachable (network partition, outage) from having its last-known
	// keys trusted forever, since every Get would just keep hitting the
	// "refetch failed, fall back to stale cache within staleTTL" path. Once
	// a cached key is older than maxKeyAge, a failed refresh must fail
	// closed (reject auth) instead of continuing to trust it.
	maxKeyAge time.Duration
	// negativeTTL bounds how long an unknown-kid miss is remembered before
	// it is eligible to trigger another outbound fetch, independent of
	// minRefetch's per-url throttling.
	negativeTTL time.Duration
	negative    map[string]map[string]negativeCacheEntry
	client      *http.Client

	// inFlight dedups concurrent fetches for the same URL. Without this, N
	// concurrent requests carrying an unknown kid for the same url would
	// each take the "not rate-limited yet" branch simultaneously (the
	// lastAttempt check and its update are two separate lock acquisitions,
	// so a second goroutine can read the stale lastAttempt before the
	// first goroutine's update lands) and all N trigger their own outbound
	// JWKS fetch -- a thundering herd that scales with request
	// concurrency, not with the number of distinct unknown kids. Every
	// caller for the same url instead waits on one shared fetchCall, and
	// only the goroutine that created it performs the actual fetch.
	inFlight map[string]*fetchCall
}

func NewJWKSCache() *JWKSCache {
	return &JWKSCache{
		sets:        map[string]*cachedSet{},
		lastAttempt: map[string]time.Time{},
		staleTTL:    10 * time.Minute,
		minRefetch:  30 * time.Second,
		maxKeyAge:   10 * time.Minute,
		negativeTTL: 30 * time.Second,
		negative:    map[string]map[string]negativeCacheEntry{},
		client: &http.Client{
			Timeout:   5 * time.Second,
			Transport: tlsutil.UpstreamTransport(),
			// A JWKS URL is required to be https:// at config-validation and
			// fetch time; without this check, an https:// URL that issues a
			// redirect to an http:// location would silently downgrade key
			// retrieval to a plaintext channel an on-path attacker can
			// tamper with to substitute their own signing key.
			CheckRedirect: func(req *http.Request, via []*http.Request) error {
				if req.URL.Scheme != "https" {
					return fmt.Errorf("refusing to follow jwks redirect to non-https url %s", req.URL)
				}
				return nil
			},
		},
		inFlight:    map[string]*fetchCall{},
	}
}

// fetchOnce performs (or waits on an already-in-progress) fetch of url,
// sharing the single outbound HTTP request across every concurrent caller.
func (c *JWKSCache) fetchOnce(url string) (map[string]*rsa.PublicKey, error) {
	c.mu.Lock()
	if call, ok := c.inFlight[url]; ok {
		c.mu.Unlock()
		<-call.done
		return call.keys, call.err
	}
	call := &fetchCall{done: make(chan struct{})}
	c.inFlight[url] = call
	c.mu.Unlock()

	call.keys, call.err = c.fetch(url)

	c.mu.Lock()
	delete(c.inFlight, url)
	c.mu.Unlock()

	close(call.done)
	return call.keys, call.err
}

func (c *JWKSCache) fetch(url string) (map[string]*rsa.PublicKey, error) {
	// Defense in depth: even though config loading/schema validation should
	// already reject a non-https jwks_url before this cache is ever asked
	// to fetch it, enforce it again here so a bug or bypass upstream of
	// this call can never result in key material being fetched over a
	// channel an attacker on the network path could tamper with.
	if !strings.HasPrefix(url, "https://") {
		return nil, fmt.Errorf("refusing to fetch jwks over non-https url %s", url)
	}
	resp, err := c.client.Get(url)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("jwks endpoint %s returned status %d", url, resp.StatusCode)
	}
	var doc jwksDoc
	if err := json.NewDecoder(resp.Body).Decode(&doc); err != nil {
		return nil, err
	}
	keys := map[string]*rsa.PublicKey{}
	for _, k := range doc.Keys {
		nBytes, err := base64.RawURLEncoding.DecodeString(k.N)
		if err != nil {
			continue
		}
		eBytes, err := base64.RawURLEncoding.DecodeString(k.E)
		if err != nil {
			continue
		}
		e := new(big.Int).SetBytes(eBytes).Int64()
		keys[k.Kid] = &rsa.PublicKey{N: new(big.Int).SetBytes(nBytes), E: int(e)}
	}
	return keys, nil
}

// Get returns the public key for kid at url, refreshing the cache on demand
// and falling back to a stale cache within staleTTL on a fetch failure --
// but never trusting any single key past maxKeyAge regardless of staleTTL,
// and never issuing an outbound fetch for a kid already known-absent within
// negativeTTL.
func (c *JWKSCache) Get(url, kid string) (*rsa.PublicKey, error) {
	c.mu.Lock()
	cs, ok := c.sets[url]
	if ok {
		// A cache hit only trusts the key while the cached set itself is
		// still fresh (within minRefetch). Without this, an issuer that
		// revokes a compromised key by dropping it from JWKS would never be
		// noticed here: every request for that kid would keep hitting this
		// fast path and returning the revoked key forever, since nothing
		// below this branch ever runs again for a kid once it is known.
		// Falling through to the refetch-or-rate-limit path below instead
		// re-checks the issuer at most once per minRefetch, so a revoked key
		// stops being trusted shortly after removal rather than persisting
		// until restart.
		if key, found := cs.keys[kid]; found && time.Since(cs.fetchedAt) < c.minRefetch {
			c.mu.Unlock()
			return key, nil
		}
	}

	// An unknown kid that was already looked up and found absent recently
	// is rejected immediately with no outbound fetch at all: without this,
	// an attacker cycling through N distinct made-up kids for the same url
	// still gets one fetch attempt per kid every minRefetch, which is
	// bounded per-kid but unbounded in aggregate across kids. The negative
	// cache remembers "this kid was absent as of time T" independent of the
	// per-url minRefetch throttle.
	if negByURL, found := c.negative[url]; found {
		if entry, miss := negByURL[kid]; miss && time.Since(entry.lastSeen) < c.negativeTTL {
			c.mu.Unlock()
			return nil, fmt.Errorf("kid %q not found in jwks at %s (negative-cached)", kid, url)
		}
	}

	// An unknown kid never gets a cache hit above, so without this guard a
	// caller can force an outbound JWKS fetch on every single request by
	// sending an unverified JWT header with a made-up kid. Rate-limit
	// refetches per URL regardless of kid outcome so that is bounded. The
	// check of lastAttempt and the decision to proceed-and-record-an-attempt
	// must happen under the same critical section as a single atomic
	// check-and-set: if they were two separate lock acquisitions, N
	// concurrent callers for the same url could each read the stale
	// lastAttempt before any of them recorded their own attempt, and all N
	// would pass the rate-limit check and trigger their own outbound fetch
	// -- a thundering herd scaling with request concurrency rather than
	// being bounded by minRefetch.
	last, attempted := c.lastAttempt[url]
	rateLimited := attempted && time.Since(last) < c.minRefetch
	if !rateLimited {
		c.lastAttempt[url] = time.Now()
	}
	c.mu.Unlock()

	if rateLimited {
		if ok {
			if key, found := cs.keys[kid]; found {
				// Even a rate-limited cache hit must not outlive maxKeyAge:
				// an issuer that is unreachable (so every refetch attempt
				// just gets rate-limited away rather than actually
				// retried) must not let a key be trusted indefinitely.
				if time.Since(cs.fetchedAt) >= c.maxKeyAge {
					return nil, fmt.Errorf("jwks key %q at %s exceeds max key age %s and cannot be refreshed (rate-limited); refusing to trust it", kid, url, c.maxKeyAge)
				}
				return key, nil
			}
			return nil, fmt.Errorf("kid %q not found in jwks at %s", kid, url)
		}
		return nil, fmt.Errorf("jwks fetch for %s is rate-limited and no usable cache exists", url)
	}

	keys, err := c.fetchOnce(url)
	if err != nil {
		if ok && time.Since(cs.fetchedAt) < c.staleTTL {
			// A failed refresh must still fail closed once the cached key is
			// older than maxKeyAge: staleTTL alone would let an unreachable
			// issuer's last-known keys be trusted indefinitely, since every
			// subsequent Get just re-fails the same refetch and falls back
			// here again.
			if time.Since(cs.fetchedAt) >= c.maxKeyAge {
				return nil, fmt.Errorf("jwks fetch failed, cached key %q at %s exceeds max key age %s; refusing to trust it: %w", kid, url, c.maxKeyAge, err)
			}
			if key, found := cs.keys[kid]; found {
				return key, nil
			}
		}
		return nil, fmt.Errorf("jwks fetch failed and no usable cache: %w", err)
	}

	c.mu.Lock()
	c.sets[url] = &cachedSet{keys: keys, fetchedAt: time.Now()}
	if _, found := keys[kid]; !found {
		negByURL, ok := c.negative[url]
		if !ok {
			negByURL = map[string]negativeCacheEntry{}
			c.negative[url] = negByURL
		}
		negByURL[kid] = negativeCacheEntry{lastSeen: time.Now()}
	} else {
		delete(c.negative[url], kid)
	}
	c.mu.Unlock()

	if key, found := keys[kid]; found {
		return key, nil
	}
	return nil, fmt.Errorf("kid %q not found in jwks at %s", kid, url)
}

// SetHTTPClient overrides the HTTP client used for fetches. This is exposed
// for tests (in this package and others, e.g. internal/proxy) that need to
// point the cache at an httptest.NewTLSServer -- jwks_url is required to be
// https:// in production, so tests exercise that same https code path
// rather than carving out an http:// exception -- while still trusting that
// server's self-signed certificate via srv.Client().
func (c *JWKSCache) SetHTTPClient(client *http.Client) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.client = client
}

// Refresh forces a refetch of url on the next Get by dropping its cache.
func (c *JWKSCache) Refresh(url string) {
	c.mu.Lock()
	delete(c.sets, url)
	c.mu.Unlock()
}

func (c *JWKSCache) CacheAge(url string) time.Duration {
	c.mu.Lock()
	defer c.mu.Unlock()
	cs, ok := c.sets[url]
	if !ok {
		return -1
	}
	return time.Since(cs.fetchedAt)
}
