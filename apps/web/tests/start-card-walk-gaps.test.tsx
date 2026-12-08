// @vitest-environment happy-dom
/**
 * THE START CARD'S UI WALK, 2026-12-07 (A-3, A-4): the rows not covered by start-card-agents.test.tsx.
 *   - A-3: the consent sheet Start opens has a way to decline ("Not now", and Esc), which grants
 *     nothing; the composer behind it leaves Esc to the sheet above it;
 *   - A-4: the composer's title is "Change HelpDesk onto main", never a raw `boss/code/crun_…` branch.
 */
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { ConsentSheet } from "../components/identity/consent-sheet";
import { aboveComposer } from "../app/projects/new-work";
import { consentFromBody } from "../lib/identity/consent";
import { ontoWords, type Anchor } from "../lib/new-work";
import { mountAs, settle, stubFetch, unmount } from "./_helpers/multirepo-fixtures";

vi.mock("next/navigation", () => ({ useRouter: () => ({ refresh: vi.fn(), push: vi.fn(), replace: vi.fn() }), useSearchParams: () => new URLSearchParams(), usePathname: () => "/" }));

afterEach(unmount);

const ASK = {
  error: "consent_required", task: "Change HelpDesk", task_run_id: "pending:x",
  agents: [{ id: "agt_forge", name: "Software Engineer", role_key: "forge" }, { id: "agt_vera", name: "QA", role_key: "vera" }],
  permissions: ["code_task:read", "repository:read"], projects: ["prj_h"], github: null, local: null,
  durations: [{ kind: "task", label: "For this run only", days: null }, { kind: "standing", label: "For 30 days", days: 30 }],
  max_days: 90,
};
const tid = (id: string) => document.querySelector(`[data-testid='${id}']`) as HTMLElement | null;

describe("A-3: Start's consent sheet can be declined", () => {
  it("Not now closes it, grants nothing and tells the caller no", async () => {
    const calls = stubFetch(() => ({ body: { id: "dlg_x" } }));
    const decided = vi.fn();
    const closed = vi.fn();
    const req = { ...consentFromBody(ASK)!, onDecided: decided };
    await mountAs(<ConsentSheet request={req} onClose={closed} />, "admin");
    const no = tid("consent-decline");
    expect(no?.textContent).toContain("Not now");
    expect(no?.querySelector("svg")).not.toBeNull();
    expect(no?.getAttribute("title")).toContain("Grant nothing");
    await React.act(async () => { no!.click(); });
    await settle();
    expect(decided).toHaveBeenCalledWith(null);
    expect(closed).toHaveBeenCalled();
    expect(calls.some((c) => c.path === "/v1/identity/me/delegations")).toBe(false);
  });

  it("Esc answers the sheet, not the composer behind it", async () => {
    stubFetch(() => ({ body: {} }));
    const decided = vi.fn();
    const closed = vi.fn();
    expect(aboveComposer(document)).toBe(false);
    await mountAs(<ConsentSheet request={{ ...consentFromBody(ASK)!, onDecided: decided }} onClose={closed} />, "admin");
    expect(aboveComposer(document)).toBe(true); // the composer's key handler stands aside
    await React.act(async () => { document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true })); });
    await settle();
    expect(decided).toHaveBeenCalledWith(null);
    expect(closed).toHaveBeenCalled();
  });
});

describe("A-4: the composer's title says where Start builds in a person's words", () => {
  const anchor = (over: Partial<Anchor>): Anchor => ({ runId: "wfr_1", app: "Checks Failing", branch: "boss/code/crun_db8299feecc449fcbe60",
                                                       prNumber: null, prUrl: null, prState: null, mode: "continue", ...over });
  it("never a raw run-id branch", () => {
    expect(ontoWords(null, "main")).toBe("main");
    expect(ontoWords(undefined, null)).toBe("main");
    expect(ontoWords(anchor({}), "main")).toBe("its build branch");
    expect(ontoWords(anchor({ prNumber: 1, prUrl: "https://github.com/a/b/pull/1", prState: "open" }), "main")).toBe("PR #1");
    expect(ontoWords(anchor({ mode: "new_change", branch: "main", prNumber: 1, prState: "merged" }), "dev")).toBe("main");
    expect(ontoWords(anchor({ branch: "release-1.3" }), "main")).toBe("release-1.3");
  });
});
