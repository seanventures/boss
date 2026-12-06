/**
 * WHO CAN APPROVE, BEFORE ANYONE TRIES (Demo video 2 practice run): a new Admin outside the
 * CEO/CAO seat learned only from the refusal after pressing Approve that a tier-3 card was not
 * theirs. The engine now puts the seats and "not the requester" on the card's separation rule
 * (`approvers_words`), and the card shows it under the rule, before any approval.
 */
import { describe, expect, it } from "vitest";

import { parseSeparation } from "../lib/decisions";
import { codeOnly } from "./_helpers/source";

describe("the approval card's seats line", () => {
  it("is read from the engine's separation rule", () => {
    const sep = parseSeparation({ rule: "Approved by someone other than the person who asked for it (it changes production)",
      category: "production", kind: "promote_config",
      progress_words: "Needs 2 approvers (not the requester)",
      approvers_words: "Who can approve: the CEO or CAO seat (Ana Diaz, Raj Patel), not the requester" });
    expect(sep?.approversWords).toBe("Who can approve: the CEO or CAO seat (Ana Diaz, Raj Patel), not the requester");
    expect(parseSeparation({ rule: "x", category: "production", approvers_words: "" })?.approversWords).toBeNull();
    expect(parseSeparation({ rule: "x", category: "production" })?.approversWords).toBeNull();
  });

  it("is drawn on the card whenever present and not waived, independent of progress", () => {
    const src = codeOnly("app/decision-inbox-ui.tsx");
    expect(src).toMatch(/const who = waived \? null : separation\.approversWords \?\? null;/);
    expect(src).toMatch(/\{who \? <ApproversWho words=\{who\}/);
    expect(src).toMatch(/<span className="dq-sod-who" data-testid="decision-separation-who"/);
    expect(codeOnly("app/command-center.css")).toMatch(/\.dq-sod-who \{[^}]*var\(--ink-soft\)/);
  });
});
