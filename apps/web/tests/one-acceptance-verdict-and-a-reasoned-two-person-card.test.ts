/**
 * ONE ACCEPTANCE VERDICT, A COST PEOPLE READ, A TWO-PERSON CARD THAT SAYS WHY (video 2, run 8).
 *
 * The production card said "Acceptance: Not checked" while the run report said "Not accepted"
 * beside a raw "0.00" cost; a run with no contract must read "Couldn't check: no contract" on
 * both (engine acceptance.report.verdict_banner is the one source). The tier-3 card said only
 * "Needs 2 approvers (not the requester)"; it now carries the engine's reason (tier_reason).
 */
import { describe, expect, it } from "vitest";

import { cardAcceptanceOf, cardLine, costWords, parseBanner, verdictTone, verdictWord } from "../lib/acceptance";
import { parseSeparation } from "../lib/decisions";
import { codeOnly } from "./_helpers/source";

describe("no contract is its own verdict", () => {
  it("reads Couldn't check, amber, never Not accepted", () => {
    const b = parseBanner({ accepted: false, verdict: "no_contract", headline: "VERDICT: ! Couldn't check: no contract" });
    expect(b.verdict).toBe("no_contract");
    expect(verdictWord(b)).toBe("Couldn't check: no contract");
    expect(verdictTone(b)).toBe("amber");
    const card = cardAcceptanceOf({ acceptance: { check_id: "acc_1", verdict: "no_contract", accepted: false, items: [] } });
    expect(card && cardLine(card).lead).toBe("Couldn't check: no contract");
  });
  it("an unknown verdict is still Not checked", () => {
    expect(verdictWord(parseBanner({ verdict: "weird" }))).toBe("Not checked");
  });
});

describe("a check's cost", () => {
  it("is hidden at zero and formatted otherwise", () => {
    expect(costWords(0)).toBe("");
    expect(costWords(null)).toBe("");
    expect(costWords(0.004)).toBe("<$0.01");
    expect(costWords(0.42)).toBe("$0.42");
  });
  it("the report's banner never prints a raw number", () => {
    const src = codeOnly("app/acceptance-report.tsx");
    expect(src).not.toMatch(/money\(check\.cost_usd\)\.slice\(1\)/);
    expect(src).toMatch(/costWords\(check\.cost_usd\)/);
  });
});

describe("the two-person rule says why", () => {
  it("parses the engine's reason and the card draws it", () => {
    const sep = parseSeparation({ rule: "Approved by someone other than the person who asked for it (it changes production)",
      category: "production", kind: "gate:promote_config", progress_words: "Needs 2 approvers (not the requester)",
      why: "Tier 3: it promotes the configuration staging passed (config/tenants/lumen-pay.yaml) to production." });
    expect(sep?.why).toMatch(/^Tier 3: it promotes/);
    expect(parseSeparation({ rule: "x", category: "production", why: "" })?.why).toBeNull();
    expect(codeOnly("app/decision-inbox-ui.tsx")).toMatch(/data-testid="decision-separation-why"/);
  });
});
