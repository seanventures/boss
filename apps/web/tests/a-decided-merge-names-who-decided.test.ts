/**
 * A DECIDED MERGE NAMES WHO DECIDED AND WAITS ON NOBODY (video 2, laptop run 5).
 *
 * Change #35's merge was auto-approved by the Release manager under dev autonomy ("not
 * production: environment 'local'"), yet the merge step said "waiting on you · A person" beside
 * "Merge landed". The engine now stamps the step from the decision record (runner._merge_facts /
 * _decided_fields): `merge.person_needed: false`, `decided`, and `ran_as` naming the agent.
 */
import { describe, expect, it } from "vitest";

import { laneAgentOf } from "../app/agents/chain-model";
import { mergeDecided, needsYou, personWait, stepClock, waitsForMerge } from "../lib/step-timing";

const DECIDED = {
  note: "Decided by Release manager under dev autonomy; BOSS is merging change #35.",
  await: { kind: "merge", id: "crun_ac77", decision_id: "dec_d0e3" },
  merge: { state: "merge_pending", pull_request_number: 35, person_needed: false,
           decided_by: "Release manager", decided_words: "Decided by Release manager under dev autonomy" },
  decided: { by: "autonomy:dev:release_manager", agent: "release_manager", name: "Release manager",
             under: "dev autonomy", words: "Decided by Release manager under dev autonomy" },
  ran_as: { agent: "release_manager", how: "dev_autonomy", why: "Decided by Release manager under dev autonomy" },
};
const step = (output: Record<string, unknown>) => ({
  status: "waiting", output, started_at: "2026-12-03T04:32:27Z", decision_id: "dec_d0e3",
  decision_status: "executed",
});

describe("a merge the Release manager decided under dev autonomy", () => {
  it("is never 'waiting on you'", () => {
    const s = step(DECIDED);
    expect(mergeDecided(s)).toBe(true);
    expect(waitsForMerge(s)).toBe(false);
    expect(needsYou(s)).toBe(false);
    expect(personWait(s)).toBeNull();
    expect(stepClock(s, Date.parse("2026-12-03T04:40:00Z"))?.text ?? "").not.toMatch(/waiting on you/);
  });

  it("draws the Release manager on the lane, never 'A person'", () => {
    const lane = laneAgentOf(DECIDED, null, "usr_viewer");
    expect(lane?.variant).toBe("agent");
    expect(lane?.roleKey).toBe("release_manager");
  });

  it("an undecided merge still needs a person", () => {
    const open = step({ await: { kind: "merge", id: "crun_x" }, merge: { state: "open", person_needed: true } });
    expect(waitsForMerge({ ...open, decision_status: "pending" })).toBe(true);
    // An older engine's step (no person_needed) keeps the old behaviour.
    expect(waitsForMerge(step({ await: { kind: "merge", id: "crun_x" } }))).toBe(true);
  });
});
