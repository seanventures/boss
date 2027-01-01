/** The four-eyes rule in the UI (SPEC §5.3; AT-10 … AT-14). The API enforces it too; here the
 *  button must be disabled with the reason before anyone presses it. */
import { describe, expect, it, vi } from "vitest";

import { CaseWorkspace } from "../components/case-workspace";
import { ApiError } from "../lib/api/client";
import { mockCaseApi, seedCase, USERS } from "../lib/api/mock";
import type { CaseDetail, Decision } from "../lib/api/types";
import { canApprove } from "../lib/rules";
import { button, click, mount } from "./_render";

const ID = "CASE-2026-0042";

function decision(over: Partial<Decision> = {}): Decision {
  return {
    decision_id: "D-1", kind: "case_outcome", proposed_outcome: "no_action", reason_code: "FP-EXPLAINED-BUSINESS",
    maker_id: "u-investigator-1", maker_display: "Investigator 1", made_at: "2026-12-30T09:00:00Z",
    required_tier: "checker", tiers: ["checker"], limit_rule: "Case close, high risk", approvals: [],
    final_state: "proposed", ...over,
  };
}

function pending(d: Decision, over: Partial<CaseDetail> = {}): CaseDetail {
  const c = seedCase();
  c.state = "pending_approval";
  c.screening = c.screening.map((h) => ({ ...h, disposition: "false_match" }));
  c.decisions = [d];
  return { ...c, ...over };
}

describe("canApprove", () => {
  it("refuses the maker, a narrative editor, a second tier by the same person and an admin", () => {
    expect(canApprove(USERS["u-investigator-1"], decision())).toEqual({ ok: false, reason: "You are the maker" });
    expect(canApprove(USERS["u-checker-2"], decision(), ["u-checker-2"]))
      .toEqual({ ok: false, reason: "You are the maker (you edited the narrative)" });
    const second = decision({ tiers: ["checker", "mlro"], required_tier: "mlro",
      approvals: [{ approver_id: "u-mlro-1", approver_display: "MLRO 1", tier: "checker", verdict: "approve", comment: "", at: "" }] });
    expect(canApprove(USERS["u-mlro-1"], second)).toEqual({ ok: false, reason: "You approved an earlier tier" });
    expect(canApprove(USERS["u-admin-1"], decision())).toEqual({ ok: false, reason: "Admins cannot approve" });
    expect(canApprove(USERS["u-analyst-1"], decision())).toEqual({ ok: false, reason: "Needs a checker" });
  });

  it("routes on: the next tier, or the approver's own ceiling (AT-12)", () => {
    expect(canApprove(USERS["u-checker-1"], decision({ tiers: ["checker", "mlro"] })))
      .toEqual({ ok: true, label: "Approve and route to MLRO", routesOn: true });
    expect(canApprove(USERS["u-checker-1"], decision({ tiers: ["checker", "mlro"], required_tier: "mlro" })))
      .toEqual({ ok: false, reason: "Needs the MLRO tier" });
    expect(canApprove(USERS["u-checker-1"], decision(), [], 300_000))
      .toEqual({ ok: true, label: "Approve and route to MLRO", routesOn: true });
    expect(canApprove(USERS["u-checker-1"], decision(), [], 40_000)).toEqual({ ok: true, label: "Approve", routesOn: false });
  });
});

describe("the approve button", () => {
  it("is disabled for the maker, who also holds the checker role, and the API refuses too (AT-10)", async () => {
    const api = mockCaseApi({ user: "u-investigator-1", caseDetail: pending(decision()) });
    const el = await mount(<CaseWorkspace caseId={ID} />, api);
    const approve = button(el, "Approve");
    expect(approve.disabled).toBe(true);
    expect(el.querySelector(`#${approve.getAttribute("aria-describedby")}`)?.textContent).toBe("You are the maker");
    await expect(api.verdict("CASE-2026-0042", "approve", "")).rejects.toMatchObject({ status: 409, message: "You are the maker" });
  });

  it("is disabled for a checker who edited the narrative (AT-11)", async () => {
    const c = pending(decision());
    c.narrative_editor_ids = ["u-checker-2"];
    const el = await mount(<CaseWorkspace caseId={ID} />, mockCaseApi({ user: "u-checker-2", caseDetail: c }));
    expect(button(el, "Approve").disabled).toBe(true);
    expect(el.textContent).toMatch(/You are the maker \(you edited the narrative\)/);
  });

  it("says it routes on to the MLRO and the case stays pending (AT-12)", async () => {
    const c = pending(decision({ tiers: ["checker", "mlro"] }), { exposure_amount: 120_000 });
    const api = mockCaseApi({ user: "u-checker-1", caseDetail: c });
    const el = await mount(<CaseWorkspace caseId={ID} />, api);
    await click(button(el, "Approve and route to MLRO"));
    expect(el.textContent).toMatch(/Proposal waiting on MLRO/);
    expect(el.querySelector(".cm-state")?.textContent).toBe("Pending approval");
  });

  it("needs a comment to return, and shows the API's refusal in words", async () => {
    const api = mockCaseApi({ user: "u-checker-1", caseDetail: pending(decision()) });
    const spy = vi.spyOn(api, "verdict");
    const el = await mount(<CaseWorkspace caseId={ID} />, api);
    await click(button(el, "Return"));
    expect(spy).not.toHaveBeenCalled();
    expect(el.textContent).toMatch(/A comment is required/);
    spy.mockRejectedValueOnce(new ApiError({ status: 409, reason: "Already decided by another checker" }));
    await click(button(el, "Approve"));
    expect(el.querySelector('.cm-approval [role="alert"]')?.textContent).toBe("Already decided by another checker");
  });
});

describe("the proposal dialog", () => {
  it("refuses while screening hits wait for a disposition (AT-13)", async () => {
    const el = await mount(<CaseWorkspace caseId={ID} />, mockCaseApi({ user: "u-investigator-1" }));
    await click(button(el, "Propose decision"));
    const dialog = el.querySelector('[role="dialog"]') as HTMLElement;
    expect(dialog.querySelector(".cm-blockers")?.textContent).toMatch(/2 screening hits need a disposition/);
    expect(button(dialog, "Propose").disabled).toBe(true);
  });

  it("leaves only escalate, SAR or exit after a sanctions true match (AT-14)", async () => {
    const c = seedCase();
    c.screening = c.screening.map((h) => ({ ...h, disposition: h.list_name === "sanctions" ? "true_match" : "false_match" }));
    c.narrative!.sentences = c.narrative!.sentences.filter((s) => !s.unsupported);
    const el = await mount(<CaseWorkspace caseId={ID} />, mockCaseApi({ user: "u-investigator-1", caseDetail: c }));
    await click(button(el, "Propose decision"));
    const radios = [...el.querySelectorAll<HTMLInputElement>('[role="dialog"] input[name="outcome"]')];
    const enabled = radios.filter((r) => !r.disabled).map((r) => r.value).sort();
    expect(enabled).toEqual(["escalate_mlro", "exit_relationship", "sar_filed", "str_filed"]);
    expect(el.textContent).toMatch(/Sanctions true match: escalate, SAR or exit only/);
  });

  it("proposes once the checklist is done, and the maker then sees the approve button disabled", async () => {
    const c = seedCase();
    c.screening = c.screening.map((h) => ({ ...h, disposition: "false_match" }));
    c.narrative!.sentences = c.narrative!.sentences.filter((s) => !s.unsupported);
    const api = mockCaseApi({ user: "u-investigator-1", caseDetail: c });
    const el = await mount(<CaseWorkspace caseId={ID} />, api);
    await click(button(el, "Propose decision"));
    const dialog = el.querySelector('[role="dialog"]') as HTMLElement;
    await click(dialog.querySelector('input[value="no_action"]')!);
    const reason = dialog.querySelector("select") as HTMLSelectElement;
    const { type } = await import("./_render");
    await type(reason, "FP-EXPLAINED-BUSINESS");
    const propose = button(dialog, "Propose");
    expect(propose.disabled).toBe(true); // checklist not ticked
    for (const box of dialog.querySelectorAll<HTMLInputElement>('input[type="checkbox"]')) await click(box);
    expect(propose.disabled).toBe(false);
    await click(propose);
    expect(el.querySelector('[role="dialog"]')).toBeNull();
    expect(button(el, /^Approve/).disabled).toBe(true);
  });
});
