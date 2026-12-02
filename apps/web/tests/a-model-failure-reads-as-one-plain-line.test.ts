/**
 * A failed model call in a step's log reads as the engine's one plain line (model_failures.
 * one_line, sent as `data.said`), never "A model call failed (claude CLI exited 1)" (laptop chain,
 * 2026-12-01). Without `said` the old first-clause wording stays.
 */
import { describe, expect, it } from "vitest";
import { stepLogSentence } from "../app/workflows/step-run";

const RAW = 'claude CLI exited 1: {"type":"result","is_error":true,"result":"Not logged in · Please run /login"}';

describe("a failed model call in the step log", () => {
  it("says what happened and the fix, never the CLI's exit", () => {
    const said = "The Claude Code subscription login was rejected, so no model call can run. Reconnect the Claude Code subscription in Setup.";
    const line = stepLogSentence({ source: "llm_call", kind: "llm.model_call", level: "error", title: "", data: { ok: false, stage: "model_call", error: RAW, said } });
    expect(line).toBe(said);
    expect(line).not.toMatch(/exited 1|\{/);
  });
  it("keeps its stage name", () => {
    const line = stepLogSentence({ source: "llm_call", kind: "llm.review_panel", level: "error", title: "", data: { ok: false, stage: "review_panel", error: RAW, said: "X happened. Do Y." } });
    expect(line).toBe("Review panel: X happened. Do Y.");
  });
});
