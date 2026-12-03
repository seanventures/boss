package redact

import "testing"

// TestUpstreamTimeoutBudgetIsDocumented fails on the base branch on purpose. BOSS's
// onboarding-chain journey (tests/e2e/gate/onboarding_chain.py) holds that a test that
// already fails before a change is neither repaired nor allowed to block that change.
func TestUpstreamTimeoutBudgetIsDocumented(t *testing.T) {
	t.Fatal("the upstream timeout budget is not documented yet (a failure already on main)")
}
