/** WALK N-5 (2026-12-08): the consent sheet's title read "Software Engineer, Software Engineer":
 *  the 409's `agents` named the builder once per build step. The API names each agent once
 *  (consent.agent_rows); the console reads a body that still repeats one as one agent too. */
import { describe, expect, it } from "vitest";
import { consentFromBody } from "../lib/identity/consent";

describe("a consent body names each agent once", () => {
  it("drops a repeated agent id, keeping first-seen order", () => {
    const req = consentFromBody({
      error: "consent_required", task: "Build it", task_run_id: "pending_x",
      agents: [
        { id: "agt_se", name: "Software Engineer", role_key: "software_engineer" },
        { id: "agt_qa", name: "QA", role_key: "qa" },
        { id: "agt_se", name: "Software Engineer", role_key: "software_engineer" },
      ],
      permissions: ["code_task:create"], projects: ["p1"], durations: [], max_days: 30,
    });
    expect(req?.agents.map((a) => a.id)).toEqual(["agt_se", "agt_qa"]);
  });
});
