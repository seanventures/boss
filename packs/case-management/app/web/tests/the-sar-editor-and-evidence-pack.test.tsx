import { describe, expect, it, vi } from "vitest";

import { EvidencePreview } from "../components/evidence-preview";
import { SarEditor } from "../components/sar-editor";
import { ApiError } from "../lib/api/client";
import { mockCaseApi } from "../lib/api/mock";
import { button, click, field, mount, never, type, withOverrides } from "./_render";

const ID = "CASE-2026-0042";

describe("the SAR editor", () => {
  it("says it is loading, and what failed", async () => {
    const loading = await mount(<SarEditor caseId={ID} />, withOverrides(mockCaseApi({ user: "u-mlro-1" }), { sar: never }));
    expect(loading.textContent).toMatch(/Loading the report/);
    const failed = await mount(<SarEditor caseId={ID} />, withOverrides(mockCaseApi({ user: "u-mlro-1" }), {
      sar: () => Promise.reject(new ApiError({ status: 500, reason: "The case service answered 500." })) }));
    expect(failed.querySelector('[role="alert"]')?.textContent).toMatch(/answered 500/);
  });

  it("answers a viewer off the case with plain not-found (AT-16)", async () => {
    const el = await mount(<SarEditor caseId={ID} />, mockCaseApi({ user: "u-analyst-2" }));
    expect(el.textContent).toBe("Not found.");
  });

  it("lets the MLRO edit, mark ready once every field is filled, and record the filing", async () => {
    const api = mockCaseApi({ user: "u-mlro-1" });
    const move = vi.spyOn(api, "transitionCase");
    const el = await mount(<SarEditor caseId={ID} />, api);
    const ready = button(el, "Ready to file");
    expect(ready.disabled).toBe(true);
    expect(el.textContent).toMatch(/Missing: Narrative/);
    await type(field(el, "Narrative"), "Customer A received 48,000.00 USD and sent it on within 36 hours.");
    expect(ready.disabled).toBe(false);
    await click(ready);
    expect(move).toHaveBeenCalledWith(ID, "mark_ready");
    expect(el.querySelector(".cm-state")?.textContent).toBe("Ready");
    await type(field(el, "External reference"), "TEST-REF-001");
    await type(field(el, "Filed on"), "2026-12-30");
    await click(button(el, "Record filing"));
    expect(move).toHaveBeenLastCalledWith(ID, "record_filing", { external_ref: "TEST-REF-001", filed_at: "2026-12-30" });
    expect(el.textContent).toMatch(/Filed · ref TEST-REF-001/);
  });

  it("is read only for an investigator on the case", async () => {
    const el = await mount(<SarEditor caseId={ID} />, mockCaseApi({ user: "u-investigator-1" }));
    expect(el.textContent).toMatch(/Read only/);
    expect((field(el, "Subject") as HTMLInputElement).readOnly).toBe(true);
    expect(el.textContent).not.toMatch(/Ready to file/);
  });
});

describe("the evidence pack preview", () => {
  it("says it is loading, what failed, and that none exists yet", async () => {
    const base = mockCaseApi({ user: "u-auditor-1" });
    expect((await mount(<EvidencePreview caseId={ID} />, withOverrides(base, { evidencePacks: never }))).textContent).toMatch(/Loading evidence packs/);
    const failed = await mount(<EvidencePreview caseId={ID} />, withOverrides(base, {
      evidencePacks: () => Promise.reject(new ApiError({ status: 0, reason: "The case service is not answering. Try again shortly." })) }));
    expect(failed.querySelector('[role="alert"]')?.textContent).toMatch(/not answering/);
    const empty = await mount(<EvidencePreview caseId={ID} />, withOverrides(base, { evidencePacks: async () => [] }));
    expect(empty.textContent).toMatch(/No evidence pack yet/);
  });

  it("shows the 14 sections and the hash manifest, and verifies", async () => {
    const el = await mount(<EvidencePreview caseId={ID} />, mockCaseApi({ user: "u-auditor-1" }));
    expect(el.querySelectorAll(".cm-ep-sections li").length).toBe(14);
    expect(el.textContent).toMatch(/manifest\.json/);
    await click(button(el, "Verify"));
    expect(el.textContent).toMatch(/✓ valid/);
  });

  it("shows a tampered pack as invalid", async () => {
    const api = withOverrides(mockCaseApi({ user: "u-auditor-1" }), {
      verifyPack: async () => ({ valid: false, detail: "invalid: evidence.json hash mismatch" }) });
    const el = await mount(<EvidencePreview caseId={ID} />, api);
    await click(button(el, "Verify"));
    expect(el.textContent).toMatch(/✕ invalid: evidence.json hash mismatch/);
  });
});
