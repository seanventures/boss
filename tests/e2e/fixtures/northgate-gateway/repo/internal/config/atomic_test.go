package config

// Unit test for the atomic config Store (criterion 6: `go test -race ./...`
// must pass for this package). Concurrent readers must never observe a
// partially-swapped snapshot. Expected to fail until internal/config
// (Store, Snapshot, Swap, Current) is implemented.

import (
	"sync"
	"testing"
)

// P1: concurrent Swap and Current calls never race and Current always
// returns a fully-formed, non-nil snapshot once one has been set.
func TestStore_ConcurrentSwapAndRead_NoRace(t *testing.T) {
	store := &Store{}

	first := &Snapshot{Tenants: map[string]*TenantConfig{
		"lumen-pay": {ID: "lumen-pay"},
	}}
	store.Swap(first)

	var wg sync.WaitGroup
	stop := make(chan struct{})

	// Writer: keeps swapping in new snapshots.
	wg.Add(1)
	go func() {
		defer wg.Done()
		i := 0
		for {
			select {
			case <-stop:
				return
			default:
				i++
				store.Swap(&Snapshot{Tenants: map[string]*TenantConfig{
					"lumen-pay": {ID: "lumen-pay"},
				}})
			}
		}
	}()

	// Readers: keep reading and must never see a nil/partial snapshot.
	for r := 0; r < 4; r++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for i := 0; i < 1000; i++ {
				snap := store.Current()
				if snap == nil {
					t.Error("Current() returned nil after an initial Swap")
					return
				}
				if snap.Tenants == nil || snap.Tenants["lumen-pay"] == nil {
					t.Error("Current() returned a partially-formed snapshot")
					return
				}
			}
		}()
	}

	close(stop)
	wg.Wait()
}
