/**
 * THE ONE TEST OUTCOME every change surface shows (video 2, round 4): the PR said "fails on the
 * base commit too" while the Checks tab said "✗ Tests failed", the header "Tests failed" and the
 * card "Not ready". The engine reads it once — `test_evidence.tests_state`, baseline-aware —
 * and sends `tests_state` / `tests_why` on the change's checks and `not_caused` on a packet's
 * suite row. Nothing here reads raw `tests_passed` when the engine's reading is there.
 */
export type TestsState = "passed" | "failed" | "not_caused" | "unknown";

/** `short`: a failed suite's cause in a few words (engine test_evidence.caused_short): "2 findings
 *  left for a person", "caused here: TestX". */
export type TestsVerdict = { state: TestsState; why: string | null; short?: string | null };

type ChecksLike = { tests_passed?: string | null; tests_state?: string | null; tests_why?: string | null;
                    tests_short?: string | null; tests_note?: string | null } | null | undefined;

const STATES: TestsState[] = ["passed", "failed", "not_caused", "unknown"];

/** The change's verdict from its checks record (engine `tests_state`, else the legacy field). */
export function testsVerdict(c: ChecksLike): TestsVerdict {
  if (!c) return { state: "unknown", why: null };
  const s = String(c.tests_state ?? "");
  if ((STATES as string[]).includes(s)) return { state: s as TestsState, why: c.tests_why ?? null, short: c.tests_short ?? null };
  if (c.tests_note) return { state: "not_caused", why: c.tests_note };
  if (c.tests_passed === "true") return { state: "passed", why: null };
  if (c.tests_passed === "false") return { state: "failed", why: null };
  return { state: "unknown", why: null };
}

/** One suite row of a review packet (engine review_packet.from_tests). */
export function suiteVerdict(t: { ok?: boolean | null; failed?: number | null; not_caused?: string | null }): TestsVerdict {
  if (t.not_caused) return { state: "not_caused", why: t.not_caused };
  if (Boolean(t.failed) || t.ok === false) return { state: "failed", why: null };
  if (t.ok === true) return { state: "passed", why: null };
  return { state: "unknown", why: null };
}

/** The words a surface prints for a verdict — never "Tests failed" for a failure not caused here. */
export function testsLabel(v: TestsVerdict): string {
  switch (v.state) {
    case "passed": return "Tests passed";
    case "failed": return "Tests failed";
    case "not_caused": return "Tests: not caused by this change";
    default: return "Tests not run yet";
  }
}
