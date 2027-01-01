// The four screens against a fake API: what each shows, and that a button appears only when the
// server says this person may press it. The server enforces every rule regardless.
import { readFileSync, readdirSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

globalThis.window.__CLAIMS_TEST__ = true;
const here = dirname(fileURLToPath(import.meta.url));
const web = join(here, "..");

const { route } = await import("../app.js");
const { renderQueue } = await import("../queue.js");
const { renderFnol, precheckFile } = await import("../fnol.js");
const { renderWorkspace } = await import("../workspace.js");
const { renderApprovals } = await import("../approvals.js");
const { apiUrl, money, toMinor } = await import("../lib.js");

const CONFIG = {
  branding: { product_name: "Claims Desk", accent_color: "#1f5fbf" },
  forms: { fnol_title: "Report a claim", fnol_intro: "Tell us what happened." },
  fields: { fnol_extra_fields: [] }, causes: ["storm", "theft", "water_damage"],
  document_kinds: ["photo", "invoice", "other"],
  allowed_document_types: ["application/pdf", "image/jpeg", "image/png"],
  max_document_mb: 10, currency: "USD", queues: [], decline_reasons: ["not_covered", "other"],
  ai_assessment_enabled: true, sandbox: true, sandbox_date: "2024-02-25T12:00:00Z",
  limits: { adjuster: { reserve_minor: 2500000, payout_minor: 1000000 },
    senior_adjuster: { reserve_minor: 10000000, payout_minor: 5000000 } },
};

const SLA = { overall: "at_risk",
  first_contact: { status: "met", due_at: "2024-02-25T16:00:00Z" },
  decision: { status: "at_risk", due_at: "2024-02-27T12:00:00Z" } };

const ALL = ["claim.read", "claim.assign", "claim.contact", "claim.request_documents",
  "claim.note", "flag.disposition", "claim.refer_siu", "siu.clear", "coverage.confirm",
  "reserve.set", "payout.request", "approval.decide", "claim.decline", "claim.withdraw",
  "ai.assess", "audit.read", "document.add", "document.read", "fnol.submit"];

function allowed(keys) {
  return Object.fromEntries(ALL.map((k) => [k, keys.includes(k)]));
}

function workspace(over = {}) {
  return {
    claim: {
      id: "claim_000001", number: "CLM-2024-000001", holder_name: "Avery Testerman",
      policy_id: "pol_1", currency: "USD", state: "in_progress", queue: "standard",
      triage: { severity: "medium", reasons: ["clean coverage with flags to review"] },
      reported_at: "2024-02-25T09:00:00Z", channel: "agent",
      reporter: { name: "Avery Testerman", email: "a@example.com", phone: "", relationship: "policyholder" },
      loss: { date: "2024-02-23", cause: "storm", description: "Roof tiles blown off.",
        amount_claimed_minor: 120037, injury: false, location: "1 Example Street" },
      coverage: { product: "home", policy_status: "active", period_start: "2024-01-01",
        period_end: "2024-12-31", sum_insured_minor: 50000000, excess_minor: 25000,
        in_force: true, cause_covered: true, clean: true, notes: [], confirmed_by: null },
      fraud: { flags: [{ id: "claim_000001-F1", code: "FR-EARLY-LOSS", label: "Loss soon after cover started",
        weight: 25, explanation: "The loss happened 4 day(s) after the policy started.",
        evidence: [{ ref: "policy:pol_1.start_at", label: "Policy start", value: "2024-02-19" }],
        disposition: null }] },
      documents_requested: [], sla: { first_contact_at: "2024-02-25T10:00:00Z",
        first_contact_due_at: "2024-02-25T13:00:00Z" },
      assignee_name: "Lane Mockworth", payee: { name: "Avery Testerman", account: "ZZ001111" },
      siu: null, decision: null,
    },
    sla: SLA, fraud_score: { score: 25, band: "low", raised: 1, open: 1, confirmed: 0 },
    documents: [], reserves: [], payouts: [], approvals: [], notes: [], ai_assessments: [],
    financials: { currency: "USD", reserve_minor: 0, paid_minor: 0, committed_minor: 0,
      available_minor: 0, excess_minor: 25000 },
    suggested_assignee: null, payout_blockers: ["fraud flag FR-EARLY-LOSS waits for a disposition"],
    allowed: allowed(["claim.read", "claim.contact", "claim.note", "flag.disposition",
      "reserve.set", "payout.request", "ai.assess", "document.add", "document.read"]),
    customer_view: { stage_label: "We are reviewing your claim", next_step: "We will tell you." },
    ...over,
  };
}

let routes;
beforeEach(() => {
  routes = {};
  globalThis.fetch = vi.fn(async (path, init = {}) => {
    const key = `${init.method || "GET"} ${String(path).split("?")[0]}`;
    const handler = routes[key];
    if (!handler) return new Response(JSON.stringify({ error: "not_found", message: key }), { status: 404 });
    const [status, body] = handler(init);
    return new Response(JSON.stringify(body), { status });
  });
});
afterEach(() => { document.body.innerHTML = ""; });

const ctx = (role = "adjuster", extra = {}) => ({
  config: CONFIG, me: { id: "stf_adjuster_1", name: "Lane Mockworth", role, kind: "user",
    allowed: allowed(["fnol.submit"]) },
  navigate: vi.fn(), refreshBadge: vi.fn(), ...extra,
});

describe("routing and formatting", () => {
  it("routes every screen", () => {
    expect(route("#/claims/claim_000001")).toEqual({ name: "workspace", id: "claim_000001" });
    expect(route("#/fnol").name).toBe("fnol");
    expect(route("#/approvals").name).toBe("approvals");
    expect(route("").name).toBe("queue");
    expect(route("#/claims/../../x").name).toBe("queue");
  });
  it("only ever calls this app's own API", () => {
    expect(apiUrl("/api/claims/claim_1?x=1")).toBe("/api/claims/claim_1?x=1");
    expect(() => apiUrl("https://elsewhere.example.com/api/claims")).toThrow();
    expect(() => apiUrl("//elsewhere.example.com/api/claims")).toThrow();
    expect(() => apiUrl("/web/app.js")).toThrow();
  });
  it("parses money exactly, never by float rounding", () => {
    expect(toMinor("1,250.5")).toBe(125050);
    expect(toMinor("0.29")).toBe(29);
    expect(toMinor("12.345")).toBeNull();
    expect(toMinor("-3")).toBeNull();
    expect(money(120037, "USD")).toBe("$1,200.37");
  });
});

describe("the claims queue", () => {
  it("lists claims with queue, fraud and SLA, and opens one", async () => {
    routes["GET /api/claims"] = () => [200, [{ id: "claim_000001", number: "CLM-2024-000001",
      state: "assigned", queue: "siu_review", severity: "high", holder_name: "Avery Testerman",
      product: "home", cause: "storm", loss_date: "2024-02-23", amount_claimed_minor: 120037,
      currency: "USD", fraud: { score: 65, band: "high", raised: 3, open: 3 },
      assignee_name: null, sla: SLA }]];
    const c = ctx();
    const view = await renderQueue(c);
    document.body.append(view);
    const row = view.querySelector("[data-claim=claim_000001]");
    expect(row.textContent).toContain("CLM-2024-000001");
    expect(row.textContent).toContain("SIU review");
    expect(row.textContent).toContain("65 · 3 open");
    expect(row.textContent).toContain("At risk");
    expect(row.textContent).toContain("Unassigned");
    row.click();
    expect(c.navigate).toHaveBeenCalledWith("#/claims/claim_000001");
  });
  it("says so when a view is empty", async () => {
    routes["GET /api/claims"] = () => [200, []];
    const view = await renderQueue(ctx(), { mine: true });
    expect(view.textContent).toContain("Nothing is assigned to you here.");
  });
});

describe("the FNOL form", () => {
  it("pre-checks a file's type and size before upload", () => {
    expect(precheckFile({ name: "a.pdf", type: "application/pdf", size: 10 }, CONFIG)).toBeNull();
    expect(precheckFile({ name: "a.exe", type: "application/x-msdownload", size: 10 }, CONFIG))
      .toContain("not accepted");
    expect(precheckFile({ name: "a.jpg", type: "image/jpeg", size: 11 * 1024 * 1024 }, CONFIG))
      .toContain("larger than 10 MB");
    expect(precheckFile({ name: "a.jpg", type: "image/jpeg", size: 0 }, CONFIG)).toContain("empty");
  });
  it("refuses to submit without a policy and an amount", async () => {
    const view = await renderFnol(ctx());
    document.body.append(view);
    view.querySelector("form").dispatchEvent(new Event("submit", { cancelable: true }));
    const alert = view.querySelector("[role=alert]");
    expect(alert.hidden).toBe(false);
    expect(alert.textContent).toContain("choose the policy");
    expect(alert.textContent).toContain("amount claimed");
    expect(fetch).not.toHaveBeenCalledWith("/api/claims", expect.anything());
  });
  it("finds a policy and offers its causes", async () => {
    vi.useFakeTimers();
    routes["GET /api/policies"] = () => [200, [{ id: "pol_1", holder_name: "Avery Testerman",
      product: "home", status: "active" }]];
    routes["GET /api/policies/pol_1"] = () => [200, { policy: { id: "pol_1",
      holder_name: "Avery Testerman", product: "home", status: "active",
      start_at: "2024-01-01T00:00:00Z", end_at: "2024-12-31T00:00:00Z" },
    covered_causes: ["storm", "theft"] }];
    const view = await renderFnol(ctx());
    document.body.append(view);
    const search = view.querySelector("input[name=policy_query]");
    search.value = "Testerman";
    search.dispatchEvent(new Event("input"));
    await vi.advanceTimersByTimeAsync(250);
    vi.useRealTimers();
    await new Promise((r) => setTimeout(r, 0));
    view.querySelector("[data-policy=pol_1]").click();
    await new Promise((r) => setTimeout(r, 0));
    const options = [...view.querySelectorAll("select[name=cause] option")].map((o) => o.textContent);
    expect(options).toContain("Storm");
    expect(options).toContain("Water damage (not usually covered)");
  });
});

describe("the claim workspace", () => {
  it("shows flags with their evidence and the payout blockers", async () => {
    routes["GET /api/claims/claim_000001"] = () => [200, workspace()];
    const view = await renderWorkspace(ctx(), "claim_000001");
    const flag = view.querySelector("[data-flag='claim_000001-F1']");
    expect(flag.textContent).toContain("4 day(s) after the policy started");
    expect(flag.textContent).toContain("policy:pol_1.start_at");
    expect(flag.querySelector("form[aria-label='Decide FR-EARLY-LOSS']")).not.toBeNull();
    const blockers = view.querySelector("[data-blockers]");
    expect(blockers.textContent).toContain("waits for a disposition");
    expect(view.querySelector("form[aria-label='Request a payout']")).toBeNull();
  });
  it("offers only what this person may do", async () => {
    routes["GET /api/claims/claim_000001"] = () => [200, workspace({
      allowed: allowed(["claim.read"]), payout_blockers: [] })];
    const view = await renderWorkspace(ctx("auditor"), "claim_000001");
    expect(view.querySelector("form[aria-label='Set the reserve']")).toBeNull();
    expect(view.querySelector("form[aria-label='Request a payout']")).toBeNull();
    expect(view.querySelector("form[aria-label='Decline the claim']")).toBeNull();
    expect(view.querySelector("form[aria-label^='Decide']")).toBeNull();
  });
  it("sends a reserve in exact minor units", async () => {
    let sent;
    routes["GET /api/claims/claim_000001"] = () => [200, workspace()];
    routes["POST /api/claims/claim_000001/reserve"] = (init) => {
      sent = JSON.parse(init.body);
      return [200, { status: "applied" }];
    };
    const view = await renderWorkspace(ctx(), "claim_000001");
    document.body.append(view);
    const form = view.querySelector("form[aria-label='Set the reserve']");
    form.querySelector("input[name=amount_minor]").value = "1,500.10";
    form.querySelector("textarea[name=reason]").value = "Roofer's estimate.";
    form.dispatchEvent(new Event("submit", { cancelable: true }));
    await new Promise((r) => setTimeout(r, 10));
    expect(sent).toEqual({ amount_minor: 150010, reason: "Roofer's estimate." });
  });
  it("labels the AI assessment and marks an unsupported sentence", async () => {
    routes["GET /api/claims/claim_000001"] = () => [200, workspace({ ai_assessments: [{
      id: "ai_1", kind: "ai_assessment", assessment: { available: true, model: "scripted",
        label: "AI assessment, not a decision", recommendation: "needs_information",
        supported: 1, total: 2, sentences: [
          { text: "The loss is early.", citations: ["policy:pol_1.start_at"], supported: true },
          { text: "The holder seems nervous.", citations: [], supported: false }] } }] })];
    const view = await renderWorkspace(ctx(), "claim_000001");
    expect(view.textContent).toContain("AI assessment, not a decision");
    expect(view.textContent).toContain("1 of 2 sentences cited");
    expect(view.querySelector(".unsupported").textContent).toContain("Unsupported");
  });
  it("renders claim text as text, never markup", async () => {
    const ws = workspace();
    ws.claim.loss.description = "<img src=x onerror=alert(1)>";
    routes["GET /api/claims/claim_000001"] = () => [200, ws];
    const view = await renderWorkspace(ctx(), "claim_000001");
    expect(view.querySelector("img")).toBeNull();
    expect(view.textContent).toContain("<img src=x onerror=alert(1)>");
  });
});

describe("approvals", () => {
  it("splits what you may decide from what waits for someone else", async () => {
    routes["GET /api/approvals"] = () => [200, [
      { id: "apv_1", kind: "payout", amount_minor: 120037, currency: "USD", claim_id: "claim_000001",
        claim_number: "CLM-2024-000001", holder_name: "Avery Testerman", reason: "Repair.",
        requested_by: "stf_adjuster_1", requested_at: "2024-02-25T10:00:00Z",
        required_role: "adjuster", can_decide: true, why_not: null },
      { id: "apv_2", kind: "payout", amount_minor: 9000000, currency: "USD", claim_id: "claim_000002",
        claim_number: "CLM-2024-000002", holder_name: "Blake Mockridge", reason: "Rebuild.",
        requested_by: "stf_adjuster_2", requested_at: "2024-02-25T10:00:00Z",
        required_role: "claims_manager", can_decide: false,
        why_not: "above your payout authority ($50,000.00); needs a claims manager" }]];
    let decided;
    routes["POST /api/approvals/apv_1/decision"] = (init) => {
      decided = JSON.parse(init.body);
      return [200, {}];
    };
    const view = await renderApprovals(ctx("senior_adjuster"));
    expect(view.textContent).toContain("For you (1)");
    expect(view.textContent).toContain("Waiting for someone else (1)");
    const other = view.querySelector("[data-approval=apv_2]");
    expect(other.querySelector("button")).toBeNull();
    expect(other.textContent).toContain("needs a claims manager");
    view.querySelector("[data-approval=apv_1] .btn-primary").click();
    await new Promise((r) => setTimeout(r, 10));
    expect(decided.decision).toBe("approve");
  });
});

describe("the screens' source", () => {
  it("never writes markup from strings", () => {
    for (const name of readdirSync(web).filter((f) => f.endsWith(".js"))) {
      const text = readFileSync(join(web, name), "utf8");
      expect(text, name).not.toMatch(/\.innerHTML\s*=|insertAdjacentHTML|document\.write/);
    }
  });
});
