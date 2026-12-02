/**
 * The start form's Merge line is the server's words (workflow_asks.merge_answer_for, the merge
 * card's own route), never a fixed "Merged automatically when checks pass" (video 2, round 3:
 * the run waited at the card because its checks were red).
 */
import { describe, expect, it } from "vitest";
import { mergeStep, timelineOf, type Ask } from "../app/workflows/compose-plan";

const steps = [{ id: "fix", capability: "build" }, { id: "merge", capability: "merge" }] as never;

describe("the Merge line", () => {
  it("says what the server says, for BOSS and for you", () => {
    const says = "BOSS merges it when its checks pass; a failing check waits for you (local repo)";
    const asks: Ask[] = [{ step_id: "fix", kind: "merge", who: "boss", says }];
    const row = timelineOf({ steps, asks, mode: "new" }).find((s) => s.id === "merge");
    expect(row?.line).toBe(says);
    expect(row?.who).toEqual({ kind: "boss" });
    const mine = timelineOf({ steps, asks: [{ step_id: "fix", kind: "merge", who: "you", says: "You approve the PR before it lands (policy)" }], mode: "new" })
      .find((s) => s.id === "merge");
    expect(mine?.line).toBe("You approve the PR before it lands (policy)");
  });

  it("never promises a merge with no condition when the server gave no words", () => {
    expect(mergeStep("boss").line).toContain("a failing check waits for you");
    expect(mergeStep("boss").line).not.toBe("Merged automatically when checks pass");
  });
});
