package config

import (
	"bytes"
	"encoding/json"
	"log"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"northgate/internal/metrics"
)

// These tests target the MAJOR review finding: hot-reload success/rejection
// is only logged today, never recorded as a metric. They exercise a
// synchronous ReloadOnce (the unit Watch's polling loop is expected to call
// on every detected change) so the assertion isn't racing a goroutine/sleep
// loop. ReloadOnce does not exist yet.

func writeValidConfigDir(t *testing.T) string {
	t.Helper()
	dir := t.TempDir()
	tenantsDir := filepath.Join(dir, "tenants")
	if err := os.MkdirAll(tenantsDir, 0755); err != nil {
		t.Fatal(err)
	}
	global := "environment: staging\n"
	if err := os.WriteFile(filepath.Join(dir, "gateway.yaml"), []byte(global), 0644); err != nil {
		t.Fatal(err)
	}
	tenant := `tenant: acme
owner: Team Acme
contact: acme@example.com
tier: standard
rate_limit:
  rps: 10
  burst: 10
routes:
  - path: /v1/widgets
    methods: [GET]
    description: "Product catalog listing"
    upstream: acme-core
    public: true
    public_reason: "Product catalog is intentionally unauthenticated."
    rate_limit:
      rps: 10
      burst: 10
    max_body_bytes: 65536
upstreams:
  acme-core:
    url: https://acme-core.internal.example
    timeout_ms: 1000
`
	if err := os.WriteFile(filepath.Join(tenantsDir, "acme.yaml"), []byte(tenant), 0644); err != nil {
		t.Fatal(err)
	}
	return dir
}

// P0: a successful reload increments gateway_config_reload_total with
// result="applied" and does not touch the rejected series.
func TestReloadOnce_Success_IncrementsAppliedReloadMetric(t *testing.T) {
	dir := writeValidConfigDir(t)
	store := &Store{}
	state := &ReloadState{}
	reg := metrics.NewRegistry()

	if err := ReloadOnce(dir, store, state, reg); err != nil {
		t.Fatalf("expected successful reload, got error: %v", err)
	}

	body := reg.Render()
	if !strings.Contains(body, `gateway_config_reload_total{result="applied"} 1`) {
		t.Fatalf("expected gateway_config_reload_total{result=\"applied\"} to be 1, got:\n%s", body)
	}
	if store.Current() == nil {
		t.Fatalf("expected store to hold the loaded snapshot after a successful reload")
	}
	if !state.Ready() {
		t.Fatalf("expected ReloadState to report ready after a successful reload")
	}
}

// P0: a rejected reload (invalid tenant YAML) increments
// gateway_config_reload_total with result="rejected", and the store keeps
// serving the last good config rather than being cleared.
func TestReloadOnce_Rejected_IncrementsRejectedReloadMetric_KeepsLastGood(t *testing.T) {
	dir := writeValidConfigDir(t)
	store := &Store{}
	state := &ReloadState{}
	reg := metrics.NewRegistry()

	if err := ReloadOnce(dir, store, state, reg); err != nil {
		t.Fatalf("seed reload should succeed: %v", err)
	}
	goodSnap := store.Current()

	// Corrupt the tenant file so the next reload fails validation/parsing.
	badTenant := "tenant: acme\nowner: [this is not a scalar\n"
	if err := os.WriteFile(filepath.Join(dir, "tenants", "acme.yaml"), []byte(badTenant), 0644); err != nil {
		t.Fatal(err)
	}

	if err := ReloadOnce(dir, store, state, reg); err == nil {
		t.Fatalf("expected the broken edit to be rejected")
	}

	body := reg.Render()
	if !strings.Contains(body, `gateway_config_reload_total{result="rejected"} 1`) {
		t.Fatalf("expected gateway_config_reload_total{result=\"rejected\"} to be 1, got:\n%s", body)
	}
	if store.Current() != goodSnap {
		t.Fatalf("expected the store to keep serving the last good snapshot after a rejected reload")
	}
	if state.LastRejectReason() == "" {
		t.Fatalf("expected the rejection reason to be recorded for /readyz-adjacent reporting")
	}
}

// P0: a rejected reload must be logged as a structured JSON object (not a
// plain fmt-printed line), carrying the error detail, so a log aggregator
// can parse it rather than relying on free-form text matching.
func TestReloadOnce_Rejected_LogsStructuredJSON(t *testing.T) {
	dir := writeValidConfigDir(t)
	store := &Store{}
	state := &ReloadState{}
	reg := metrics.NewRegistry()

	if err := ReloadOnce(dir, store, state, reg); err != nil {
		t.Fatalf("seed reload should succeed: %v", err)
	}

	badTenant := "tenant: acme\nowner: [this is not a scalar\n"
	if err := os.WriteFile(filepath.Join(dir, "tenants", "acme.yaml"), []byte(badTenant), 0644); err != nil {
		t.Fatal(err)
	}

	var buf bytes.Buffer
	prevOut := log.Writer()
	prevFlags := log.Flags()
	log.SetOutput(&buf)
	log.SetFlags(0)
	defer func() {
		log.SetOutput(prevOut)
		log.SetFlags(prevFlags)
	}()

	if err := ReloadOnce(dir, store, state, reg); err == nil {
		t.Fatalf("expected the broken edit to be rejected")
	}

	line := strings.TrimSpace(buf.String())
	var parsed map[string]any
	if err := json.Unmarshal([]byte(line), &parsed); err != nil {
		t.Fatalf("expected the rejection log line to be valid JSON, got %q: %v", line, err)
	}
	if parsed["result"] != "rejected" {
		t.Fatalf("expected result=rejected in logged JSON, got %v", parsed["result"])
	}
	errDetail, _ := parsed["error"].(string)
	if errDetail == "" {
		t.Fatalf("expected a non-empty error detail in logged JSON, got %v", parsed)
	}
}
