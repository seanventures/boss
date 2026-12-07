package config

import (
	"path/filepath"
	"testing"
)

// Regression test for the finding: a nonexistent CONFIG_DIR was silently
// treated as a validly-empty deployment (missing tenants dir -> empty
// snapshot, no error), which let /readyz report 200 "ready" for a gateway
// that never actually loaded any config.
func TestLoad_NonexistentConfigDir_Rejected(t *testing.T) {
	missing := filepath.Join(t.TempDir(), "does-not-exist")
	if _, err := Load(missing); err == nil {
		t.Fatalf("expected Load to reject a nonexistent config dir")
	}
}
