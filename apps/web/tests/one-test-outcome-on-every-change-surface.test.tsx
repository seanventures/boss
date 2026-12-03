// @vitest-environment happy-dom
/** ONE TEST OUTCOME ON EVERY CHANGE SURFACE (video 2, round 4): change #32's suite failed only on
 *  tests that fail on the base commit too, yet the Checks tab read "✗ Tests failed". The header,
 *  timeline and Checks row read lib/tests-verdict, fed by the engine's `tests_state`. */
import React from "react";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { describe, expect, it } from "vitest";

import { parseChangeSet } from "../lib/repo-links";
import { suiteVerdict, testsLabel, testsVerdict } from "../lib/tests-verdict";
import { checksWords, timeline } from "../app/changes/[projectId]/[number]/review-panes";
import { CheckRows, suiteWords } from "../app/validation/checks-rows";

const WHY = "fails on the base commit too, not caused by this change: northgate/cmd/northgate-gateway::TestGateway_BootsWithShippedSampleConfig";

function change(checks: Record<string, unknown>) {
  return parseChangeSet({ number: 32, state: "open", branch: "boss/code/x", base_branch: "main", comments: [],
                          checks: { where: "BOSS's sandbox", run_status: "completed", ...checks } });
}

describe("a suite whose failures are all pre-existing", () => {
  const cs = change({ tests_passed: null, tests_state: "not_caused", tests_why: WHY });

  it("is never 'Tests failed' in the header or the timeline", () => {
    expect(checksWords(cs).label).not.toMatch(/Tests failed/);
    expect(checksWords(cs).tone).toBe("green");
    const said = timeline(cs).map((e) => String(e.text)).join(" | ");
    expect(said).not.toMatch(/Tests failed/);
    expect(said).toMatch(/not caused by this change/);
  });

  it("reads ✓ with its why in the Checks tab (no packet, and with the packet's row)", () => {
    const host = document.createElement("div");
    act(() => { createRoot(host).render(<CheckRows cs={cs} v={null} packet={null} onJump={() => {}} />); });
    const row = host.querySelector('[data-testid="ck-tests"]')!;
    expect(row.textContent).toMatch(/not caused by this change/);
    expect(row.textContent).not.toMatch(/failed$/);
    expect(suiteWords({ ok: null, not_caused: WHY })).toMatch(/^not caused by this change/);
    expect(suiteVerdict({ ok: null, not_caused: WHY }).state).toBe("not_caused");
  });

  it("an older engine's tests_note reads the same", () => {
    expect(testsVerdict({ tests_passed: null, tests_note: WHY }).state).toBe("not_caused");
  });
});

describe("a caused failure", () => {
  it("still reads 'Tests failed' everywhere", () => {
    const cs = change({ tests_passed: "false", tests_state: "failed" });
    expect(checksWords(cs).label).toBe("Tests failed");
    expect(timeline(cs).some((e) => e.text === "Tests failed")).toBe(true);
    expect(testsLabel(suiteVerdict({ ok: false }))).toBe("Tests failed");
  });
});

describe("a failure this change caused says what it is (video 2, laptop run 4)", () => {
  it("the bad-file change's header names the findings left for a person, never a bare 'Tests failed'", () => {
    const why = "the repository's own check fails on the 2 open findings left for a person (V-05, V-07); 23 more fail on the base commit too";
    const cs = change({ tests_passed: "false", tests_state: "failed", tests_why: why,
                        tests_short: "2 findings left for a person" });
    const ck = checksWords(cs);
    expect(ck.label).toBe("Tests failed · 2 findings left for a person");
    expect(ck.tone).toBe("red");
    expect(ck.why).toBe(why);
  });
});
