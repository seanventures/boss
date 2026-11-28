// @vitest-environment happy-dom
/**
 * OBS-02 (enterprise validation): a workflow run whose builds all wait for a worker is
 * "queued" (agents_live_board.runs_waiting_for_a_worker). Its row says so, never "Working".
 */
import { describe, expect, it } from "vitest";

import { mission } from "./_helpers/live-board-fixture";

const { nowParts } = await import("../app/agents/mission-row");
const { parseMission } = await import("../lib/agents-live-board");

describe("a queued mission", () => {
  it("says it waits for a worker, not Working", () => {
    const texts = nowParts(parseMission(mission({ state: "queued", step_index: 2, step_count: 5 })), 30)
      .map((p) => p.text);
    expect(texts[0]).toBe("Queued, waiting for a worker");
    expect(texts).not.toContain("Working");
  });
});
