import { describe, expect, it, vi } from "vitest";

import { CaseWorkspace } from "../components/case-workspace";
import { ApiError } from "../lib/api/client";
import { mockCaseApi, seedCase } from "../lib/api/mock";
import { button, click, field, mount, never, type, withOverrides } from "./_render";

const ID = "CASE-2026-0042";

describe("the case workspace", () => {
  it("says it is loading", async () => {
    const el = await mount(<CaseWorkspace caseId={ID} />, withOverrides(mockCaseApi(), { getCase: never }));
    expect(el.textContent).toMatch(/Loading the case/);
  });

  it("says what failed", async () => {
    const el = await mount(<CaseWorkspace caseId="CASE-2026-9999" />, mockCaseApi({ user: "u-investigator-1" }));
    expect(el.querySelector('[role="alert"]')?.textContent).toMatch(/No case CASE-2026-9999/);
  });

  it("shows the case with every panel, the overdue SLA and the SAR clock in red (AT-09)", async () => {
    const el = await mount(<CaseWorkspace caseId={ID} />, mockCaseApi({ user: "u-investigator-1" }));
    for (const t of ["Narrative", "Transactions", "Profile", "Linked entities", "Screening", "Notes & files", "Decision"]) {
      expect([...el.querySelectorAll(".cm-panel-title")].map((h) => h.textContent)).toContain(t);
    }
    const clocks = [...el.querySelectorAll(".cm-clock")];
    expect(clocks[0].textContent).toMatch(/overdue/);
    expect(clocks[1].textContent).toMatch(/4 days left/);
    expect(clocks[1].className).toMatch(/cm-clock-red/);
    // Flagged transactions are highlighted; the injected memo is shown as quoted data (AT-19).
    expect(el.querySelectorAll(".cm-timeline .cm-flagged").length).toBe(4);
    expect(el.querySelector(".cm-memo")?.tagName).toBe("Q");
  });

  it("hides every SAR trace from a viewer off the case (tipping-off, AT-16)", async () => {
    const el = await mount(<CaseWorkspace caseId={ID} />, mockCaseApi({ user: "u-analyst-2" }));
    expect(el.textContent).not.toMatch(/SAR deadline/);
    expect([...el.querySelectorAll("a")].some((a) => a.getAttribute("href")?.endsWith("/sar"))).toBe(false);
  });

  it("marks the AI draft, counts its support and marks the unsupported sentence", async () => {
    const el = await mount(<CaseWorkspace caseId={ID} />, mockCaseApi({ user: "u-investigator-1" }));
    expect(el.textContent).toMatch(/AI draft, not reviewed/);
    expect(el.querySelector('[role="meter"]')?.textContent).toBe("3 of 4 sentences cited");
    expect(el.querySelectorAll(".cm-unsupported").length).toBe(1);
    await click(button(el, "Accept"));
    expect(el.textContent).toMatch(/AI draft, reviewed/);
  });

  it("opens and focuses the cited record when a citation is pressed", async () => {
    const el = await mount(<CaseWorkspace caseId={ID} />, mockCaseApi({ user: "u-investigator-1" }));
    const cite = el.querySelector('.cm-narrative button[aria-label^="Source 1"]') as HTMLButtonElement;
    await click(cite);
    const txn = document.getElementById("src-txn-T-9001")!;
    expect(document.activeElement).toBe(txn);
    expect(txn.className).toMatch(/cm-cited/);
    expect(el.querySelector('[role="tab"][aria-selected="true"]')?.textContent).toBe("Transactions");
  });

  it("keeps the manual path when the model is unavailable", async () => {
    const c = seedCase(); c.narrative = null;
    const api = withOverrides(mockCaseApi({ user: "u-investigator-1", caseDetail: c }), {
      draftNarrative: () => Promise.reject(new ApiError({ status: 503, reason: "The assistant is unavailable." })),
    });
    const el = await mount(<CaseWorkspace caseId={ID} />, api);
    expect(el.textContent).toMatch(/No narrative yet/);
    await click(button(el, "Draft with AI"));
    expect(el.textContent).toMatch(/assistant is unavailable.*write the narrative by hand/);
    await click(button(el, "Write it"));
    expect(el.querySelector(".cm-panel-narrative textarea")).not.toBeNull();
  });

  it("records a screening disposition with its reason", async () => {
    const api = mockCaseApi({ user: "u-investigator-1" });
    const spy = vi.spyOn(api, "disposition");
    const el = await mount(<CaseWorkspace caseId={ID} />, api);
    const hit = document.getElementById("src-hit-H-1")!;
    await type(field(hit, "Disposition"), "false_match");
    await type(field(hit, "Reason"), "Different date of birth");
    await click(button(hit, "Save"));
    expect(spy).toHaveBeenCalledWith("H-1", "false_match", "Different date of birth");
    expect(document.getElementById("src-hit-H-1")?.textContent).toMatch(/False match: Different date of birth/);
  });

  it("offers unmask to case roles only (AT-26)", async () => {
    const inv = await mount(<CaseWorkspace caseId={ID} />, mockCaseApi({ user: "u-investigator-1" }));
    expect(inv.textContent).toMatch(/Unmask/);
    const qa = await mount(<CaseWorkspace caseId={ID} />, mockCaseApi({ user: "u-qa-1" }));
    expect(qa.textContent).not.toMatch(/Unmask/);
  });
});
