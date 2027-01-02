/**
 * STEP-UP ONCE PER SESSION WINDOW: the console's "You'll confirm it's you first" hint follows the
 * API's two windows (identity/authz.py ROUTINE_STEP_UP): routine work (merge, approve, consent for
 * your own agents) uses the routine window; a critical or identity-administration action the short one.
 */
import { describe, expect, it } from "vitest";
import { can, isRoutineStepUp, snapshotFrom } from "../lib/identity/contract";

const now = Date.parse("2027-01-01T12:00:00Z");
const snap = snapshotFrom({
  epoch: 1, scope: "org", catalogue_fingerprint: "x",
  permissions: ["github:merge", "decision:approve", "delegation:grant", "secret:manage", "user:invite"],
  step_up_fresh_until: null,                                           // the 10 minutes have passed
  routine_step_up_fresh_until: new Date(now + 11 * 3600_000).toISOString(),
});

describe("step-up once per session window", () => {
  it("classes ordinary work as routine, sensitive actions not", () => {
    expect(isRoutineStepUp("github:merge")).toBe(true);
    expect(isRoutineStepUp("decision:approve")).toBe(true);
    expect(isRoutineStepUp("delegation:grant")).toBe(true);
    expect(isRoutineStepUp("secret:manage")).toBe(false);
    expect(isRoutineStepUp("user:invite")).toBe(false);
  });

  it("does not ask again for routine work inside the routine window", () => {
    for (const p of ["github:merge", "decision:approve", "delegation:grant"] as const) {
      expect(can(snap, p, { kind: "org" }, now).needsStepUp).toBe(false);
    }
  });

  it("still asks for a sensitive action after the short window", () => {
    expect(can(snap, "secret:manage", { kind: "org" }, now).needsStepUp).toBe(true);
    expect(can(snap, "user:invite", { kind: "org" }, now).needsStepUp).toBe(true);
  });

  it("an older API without the routine field keeps the short window", () => {
    const old = snapshotFrom({ epoch: 1, scope: "org", catalogue_fingerprint: "x",
      permissions: ["github:merge"], step_up_fresh_until: null });
    expect(can(old, "github:merge", { kind: "org" }, now).needsStepUp).toBe(true);
  });
});
