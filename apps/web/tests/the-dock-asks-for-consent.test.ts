import { describe, expect, it } from "vitest";

import { codeOnly } from "./_helpers/source";

/**
 * The BOSS agent acts on the person's behalf, so a turn that needs a grant answers 409
 * consent_required with the consent request. The dock showed "⚠ HTTP 409" instead (D2: asked to
 * retry a stopped build, twice), because postJsonReturn read only `detail`. The request now
 * reaches the dock, which opens the consent sheet and sends the same turn once more.
 */
const ACTIONS = codeOnly("app/actions.ts");
const DOCK = codeOnly("app/agent-ui.tsx");

describe("the BOSS agent dock asks for consent instead of failing", () => {
  it("returns a consent request from the chat call, not a bare status", () => {
    const fn = ACTIONS.slice(ACTIONS.indexOf("async function postJsonReturn"),
                             ACTIONS.indexOf("async function", ACTIONS.indexOf("async function postJsonReturn") + 10));
    // The 409 body is read by the one consent reader every refusal uses (refusalOf →
    // consentOfThrown, 2d1caede1), not a hand-written `body.error === "consent_required"`.
    expect(fn).toContain("refusalOf(r.status, body)");
    expect(fn).toContain("data: { consent }");
  });

  it("opens the consent sheet and sends the turn again once granted", () => {
    const send = DOCK.slice(DOCK.indexOf("const turn = () =>"), DOCK.indexOf("if (r === stalled)"));
    expect(send).toContain("consentFromBody(");
    expect(send).toMatch(/await askConsent\(asked\)\) r = await turn\(\)/);
  });

  it("asks for consent when a pressed button needs a grant, then presses it once more", () => {
    const accept = DOCK.slice(DOCK.indexOf("const acceptAction = useCallback"),
                              DOCK.indexOf("const payload", DOCK.indexOf("const acceptAction = useCallback")));
    expect(accept).toContain("await withConsentResult(press)");
  });

  it("Ask BOSS on the Command Center presses through the same consent path", () => {
    const HERO = codeOnly("app/ask-boss-hero.tsx");
    const accept = HERO.slice(HERO.indexOf("const accept = useCallback"), HERO.indexOf("const data = r.data", HERO.indexOf("const accept = useCallback")));
    expect(accept).toContain("withConsentResult(");
  });
});
