import { describe, expect, it, vi } from "vitest";

import { Shell } from "../components/shell";
import { ApiError, httpCaseApi } from "../lib/api/client";
import { mockCaseApi, seedConfig } from "../lib/api/mock";
import { brandStyle } from "../lib/app-context";
import { CaseWorkspace } from "../components/case-workspace";
import { canApprove } from "../lib/rules";
import contract from "./fixtures/case-core-contract.json";
import { button, mount, withOverrides } from "./_render";

function fakeFetch(status: number, body: unknown) {
  return vi.fn(async () => new Response(body === undefined ? "" : JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } }));
}

/** The case-core API's real answers (packs/case-management/tests/test_case_mgmt_web_contract.py
 *  regenerates them), served by path for one signed-in user. */
function caseCore(user: keyof typeof contract.me) {
  const calls: { method: string; url: string; body: unknown }[] = [];
  const f = vi.fn(async (url: string, init?: RequestInit) => {
    const method = init?.method ?? "GET";
    calls.push({ method, url, body: init?.body ? JSON.parse(String(init.body)) : undefined });
    const path = url.replace("/v1/packs/case-mgmt", "").split("?")[0];
    const answer: Record<string, unknown> = {
      "/me": contract.me[user], "/config": contract.config,
      [`/cases/${contract.case_id}`]: contract.case[user], [`/alerts/${contract.alert_id}`]: contract.alert,
      [`/cases/${contract.case_id}/notes`]: contract.notes,
    };
    if (method === "POST") return new Response(JSON.stringify(contract.case[user]), { status: 200 });
    return path in answer
      ? new Response(JSON.stringify(answer[path]), { status: 200 })
      : new Response(JSON.stringify({ detail: "Not Found" }), { status: 404 });
  });
  return { api: httpCaseApi({ fetch: f as unknown as typeof fetch }), calls };
}

describe("the typed client on case-core's real answers", () => {
  it("reads /me and /config into the signed-in user and the overlay's UI config", async () => {
    const { api } = caseCore("investigator-1");
    expect(await api.me()).toEqual({ user_id: "investigator-1", display_name: "Investigator 1",
      roles: ["checker", "investigator"], kind: "user", max_exposure: null });
    const cfg = await api.config();
    expect(cfg.branding).toMatchObject({ org_name: "Northbank (sample)", primary_color: "#2457C5", logo_url: null });
    expect(cfg.reason_codes.map((r) => r.code)).toContain("TP-SAR");
    expect(cfg.outcomes.map((o) => o.id)).toEqual(expect.arrayContaining(["no_action", "sar_filed", "escalate_mlro"]));
    expect(cfg.case_checklist[0]).toMatchObject({ id: "evidence_attached" });
    expect(cfg.qa_checklist[0]).toEqual({ id: "reason_code_correct", label: "Reason code correct" });
    expect(cfg).toMatchObject({ timezone: "UTC", base_currency: "USD", sla_warn_at_pct: 75, ai_enabled: true });
  });

  it("builds the case from its view, the linked alert's subject and the notes", async () => {
    const { api } = caseCore("investigator-1");
    const c = await api.getCase(contract.case_id);
    expect(c).toMatchObject({ case_id: contract.case_id, state: "pending_approval", priority: "P2",
      exposure_amount: 48000, currency: "USD", owner_id: "investigator-1", linked_alert_ids: [contract.alert_id] });
    expect(c.sla.due_at).toBe("2027-01-14T06:00:00+00:00");
    expect(c.sar_deadline).toMatchObject({ due_at: "2027-01-29T06:00:00+00:00" });
    expect(c.customer).toMatchObject({ customer_id: "CUST-A", masked: true });
    expect(c.notes).toHaveLength(1);
    expect(c.decisions[0]).toMatchObject({ maker_id: "investigator-1", proposed_outcome: "sar_filed",
      tiers: ["checker", "mlro"], required_tier: "mlro", final_state: "proposed" });
    expect(c.decisions[0].approvals.map((a) => a.approver_id)).toEqual(["checker-1"]);
  });

  it("applies the four-eyes rule to the real pending decision", async () => {
    const who = async (u: keyof typeof contract.me) => {
      const { api } = caseCore(u);
      const me = await api.me();
      const c = await api.getCase(contract.case_id);
      return canApprove(me, c.decisions[0], c.narrative_editor_ids, c.exposure_amount);
    };
    expect(await who("investigator-1")).toEqual({ ok: false, reason: "You are the maker" });
    expect(await who("checker-1")).toEqual({ ok: false, reason: "You approved an earlier tier" });
    expect(await who("mlro-1")).toEqual({ ok: true, label: "Approve", routesOn: false });
  });

  it("hides the SAR clock from a viewer outside the SAR circle (AT-16)", async () => {
    const c = await caseCore("analyst-2").api.getCase(contract.case_id);
    expect(c.sar_deadline).toBeNull();
  });

  it("sends propose and the verdicts as case transitions", async () => {
    const { api, calls } = caseCore("mlro-1");
    await api.propose(contract.case_id, { proposed_outcome: "no_action", reason_code: "NA-NO-CONCERN", checklist: { evidence_attached: true } });
    await api.verdict(contract.case_id, "return", "Need the statement");
    const posts = calls.filter((c) => c.method === "POST");
    expect(posts.map((p) => [p.url, p.body])).toEqual([
      [`/v1/packs/case-mgmt/cases/${contract.case_id}/transition`, { action: "propose", outcome: "no_action", reason_code: "NA-NO-CONCERN", checklist: { evidence_attached: true } }],
      [`/v1/packs/case-mgmt/cases/${contract.case_id}/transition`, { action: "return", comment: "Need the statement" }],
    ]);
  });

  it("drives the workspace: the MLRO may approve, the maker may not", async () => {
    const mlro = await mount(<CaseWorkspace caseId={contract.case_id} />, caseCore("mlro-1").api);
    expect(button(mlro, "Approve").disabled).toBe(false);
    const maker = await mount(<CaseWorkspace caseId={contract.case_id} />, caseCore("investigator-1").api);
    expect(button(maker, "Approve").disabled).toBe(true);
    expect(maker.textContent).toMatch(/You are the maker/);
  });
});

describe("the typed client", () => {
  it("turns a refused move into an ApiError with the allowed moves", async () => {
    const api = httpCaseApi({ fetch: fakeFetch(409, { reason: "You are the maker", allowed: ["return", "reject"] }) as unknown as typeof fetch });
    const err = await api.verdict("CASE-2026-0042", "approve", "").catch((e) => e);
    expect(err).toBeInstanceOf(ApiError);
    expect(err).toMatchObject({ status: 409, message: "You are the maker", allowed: ["return", "reject"] });
  });

  it("reads a SAR 404 as no SAR, and a dropped connection in words", async () => {
    expect(await httpCaseApi({ fetch: fakeFetch(404, { detail: "Not Found" }) as unknown as typeof fetch }).sar("CASE-2026-0042")).toBeNull();
    const down = httpCaseApi({ fetch: (async () => { throw new TypeError("fetch failed"); }) as unknown as typeof fetch });
    await expect(down.me()).rejects.toMatchObject({ status: 0, message: "The case service is not answering. Try again shortly." });
  });
});

describe("branding from the overlay", () => {
  it("shows the org name and applies the primary colour as the accent token", async () => {
    const cfg = seedConfig();
    cfg.branding.org_name = "Harbour Savings (sample)";
    cfg.branding.primary_color = "#0F7A4D";
    const el = await mount(<Shell active="/"><p>body</p></Shell>, withOverrides(mockCaseApi(), { config: async () => cfg }));
    expect(el.querySelector(".cm-org")?.textContent).toBe("Harbour Savings (sample)");
    expect((el.querySelector(".cm-app") as HTMLElement).style.getPropertyValue("--accent")).toBe("#0F7A4D");
    expect(el.querySelector('[aria-current="page"]')?.textContent).toBe("Queue");
  });

  it("falls back to the pack default for a colour that is not a hex value", () => {
    const cfg = seedConfig();
    cfg.branding.primary_color = "red; background: url(x)";
    expect(brandStyle(cfg)).toEqual({ "--accent": "#2457C5" });
  });

  it("sends a signed-out viewer to sign in", async () => {
    const el = await mount(<Shell active="/"><p>body</p></Shell>, withOverrides(mockCaseApi(), {
      me: () => Promise.reject(new ApiError({ status: 401, reason: "sign in first" })) }));
    expect(el.textContent).toMatch(/You are signed out/);
    expect(el.querySelector('a[href="/signin"]')).not.toBeNull();
  });
});
