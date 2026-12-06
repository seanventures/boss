/**
 * A PRODUCTION CARD ACKNOWLEDGES ITS FINDINGS ONLY WHEN TICKED (security review of PR #452).
 *
 * The production bar honours a person's decision on "a person decides" findings only when the
 * approval says so explicitly: `acknowledge_findings: true`, sent by the card's forced approve
 * with the person's reason (the tick plus the words). A plain approve — whatever its note says —
 * sends no acknowledgement, and the engine never reads a note alone as one.
 */
import { beforeEach, describe, expect, it, vi } from "vitest";

const { approveDecision } = vi.hoisted(() => ({ approveDecision: vi.fn(async () => ({})) }));
vi.mock("next/cache", () => ({ revalidatePath: vi.fn() }));
vi.mock("next/headers", () => ({ headers: async () => new Headers() }));
vi.mock("next/navigation", () => ({ redirect: vi.fn() }));
vi.mock("../lib/client", () => ({
  API_URL: "http://api", PROJECT_ID: "p", resolveProjectId: async () => "p",
  authHeaders: async () => ({}), client: { approveDecision },
}));

import { resolveDecisionAction } from "../app/actions";

function form(fields: Record<string, string>): FormData {
  const f = new FormData();
  for (const [k, v] of Object.entries({ decision_id: "dec_prod", action: "approve", ...fields })) {
    f.set(k, v);
  }
  return f;
}

function sent(): Record<string, unknown> {
  const calls = approveDecision.mock.calls as unknown as [string, Record<string, unknown>][];
  return calls[calls.length - 1][1];
}

describe("the approve payload's acknowledge_findings", () => {
  beforeEach(() => approveDecision.mockClear());

  it("is true on the forced approve with a reason", async () => {
    await resolveDecisionAction(form({ force: "true", note: "The partner owns line 26." }));
    expect(sent()).toMatchObject({ force: true, acknowledge_findings: true,
                                   note: "The partner owns line 26." });
  });

  it("is never sent on a plain approve, even with a note", async () => {
    await resolveDecisionAction(form({ note: "looks fine to me" }));
    expect(sent().acknowledge_findings).toBeUndefined();
    expect(sent().force).toBeUndefined();
  });

  it("a forced approve without a reason sends nothing", async () => {
    const out = await resolveDecisionAction(form({ force: "true", note: "  " }));
    expect(out.ok).toBe(false);
    expect(approveDecision).not.toHaveBeenCalled();
  });
});
