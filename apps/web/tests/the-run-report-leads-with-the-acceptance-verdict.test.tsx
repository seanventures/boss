// @vitest-environment happy-dom
/**
 * ONE REPORT, VERDICT FIRST (AA-I, BOSSAPP-1224; wireframes W1 and W2, approved 2026-12-01).
 *
 * The run report used to list the acceptance criteria under "Not verified against the build":
 * nothing had checked them. Once the Acceptance Agent judged the run, the report leads with its
 * verdict, the five-step flow, the must-haves with their proof (missing first) and the open gaps,
 * and the existing report follows under "Details: what was done". The decision card says it in
 * one line, the top five gaps and the tickets, with Send back beside the card's own answers.
 *
 * Never "passed" or "Accepted" while an item is open (LLD invariant I4).
 */
import React, { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { CARD_REC, CHECK_ID, PROJECT_ID, RUN_ACCEPTANCE, RUN_ID } from "./_helpers/acceptance-fixtures";
import { codeOnly } from "./_helpers/source";

const writes = vi.hoisted(() => ({ calls: [] as { path: string; body: unknown; method: string }[] }));
vi.mock("../app/observability/obs-write", () => ({
  obsWrite: async (path: string, body: unknown, _press: unknown, method = "POST") => {
    writes.calls.push({ path, body, method });
    return { ok: true, status: 200, body: path.endsWith("/send-back") ? { ok: true, followup_run_id: "crun_abc123456" } : { ok: true, existing: false }, error: null };
  },
}));
vi.mock("../components/identity/identity-provider", () => {
  const allowed = { allowed: true, reason: "", needsStepUp: false };
  return { useIdentity: () => ({ me: null, check: () => allowed }), useCan: () => allowed,
           IdentityProvider: ({ children }: { children: React.ReactNode }) => children };
});

import { AcceptanceCardSection, AcceptanceReport, RunAcceptanceStrip } from "../app/acceptance-report";
import { cardAcceptanceOf, cardLine, evidenceRefs, parseRunAcceptance, verdictWord } from "../lib/acceptance";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let host: HTMLDivElement;
let root: Root;
const fetched: string[] = [];

beforeEach(() => {
  writes.calls.length = 0; fetched.length = 0;
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    fetched.push(url);
    if (url.startsWith(`/v1/workflow-runs/${RUN_ID}/acceptance`)) return new Response(JSON.stringify(RUN_ACCEPTANCE), { status: 200 });
    if (url.startsWith(`/v1/acceptance-checks/${CHECK_ID}`)) {
      return new Response(JSON.stringify({ ok: true, command: { ...RUN_ACCEPTANCE.check.commands[0],
        stdout: "make: *** No rule to make target 'run-staging'.  Stop." } }), { status: 200 });
    }
    return new Response("{}", { status: 404 });
  }));
});
afterEach(() => { act(() => root.unmount()); host.remove(); vi.unstubAllGlobals(); });

const flush = async () => { await act(async () => { await new Promise((r) => setTimeout(r, 0)); }); };
const q = (id: string) => host.querySelector<HTMLElement>(`[data-testid="${id}"]`);
const all = (id: string) => [...host.querySelectorAll<HTMLElement>(`[data-testid="${id}"]`)];
const click = async (el: HTMLElement | null) => { expect(el).toBeTruthy(); await act(async () => { el!.click(); }); await flush(); };

describe("the words", () => {
  it("never says Accepted unless the banner says every item is met and nothing major is open", () => {
    expect(verdictWord({ accepted: false, verdict: "met" })).toBe("Not accepted");
    expect(verdictWord({ accepted: true, verdict: "met" })).toBe("Accepted");
    expect(verdictWord({ accepted: false, verdict: "not_run" })).toBe("Not checked");
  });

  it("orders the must-haves missing first, met last", () => {
    const run = parseRunAcceptance(RUN_ACCEPTANCE);
    expect(run.check!.items.map((i) => i.status)).toEqual(["missing", "missing", "partial", "human", "met"]);
  });

  it("names only the commands the check really ran as evidence", () => {
    expect(evidenceRefs("E4 make run-staging; E99 invented", new Set(["E4"]))).toEqual(["E4"]);
  });

  it("says the card in one line: how many missing, who ran it, where, how long, what it cost", () => {
    const c = cardAcceptanceOf(CARD_REC)!;
    const line = cardLine(c);
    expect(line.lead).toBe("9 of 21 must-haves missing");
    expect(line.rest).toBe(", 4 partial, 2 need a person. Assay ran it at 92f7785 (11 min, $0.92).");
    expect(cardAcceptanceOf({ acceptance: { verdict: "not_met", items: [] } })).toBeNull();   // #136's older record
  });
});

describe("W1: the report's top block", () => {
  it("leads with the verdict, the flow, the must-haves with proof and the open gaps", async () => {
    await act(async () => { root.render(<AcceptanceReport runId={RUN_ID} projectId={PROJECT_ID} />); });
    await flush();
    expect(q("acc-verdict")!.textContent).toBe("Not accepted");
    expect(q("acc-counts")!.textContent).toContain("9 missing");
    expect(q("acc-ran-line")!.textContent).toContain("92f7785");
    expect(q("acc-ran-line")!.textContent).toContain("GW-142");
    expect(q("acc-ran-line")!.textContent).toContain("+3 met since last check");
    expect(q("acc-ran-line")!.textContent).toContain("1 regressed");
    expect(all("acc-flow").length).toBe(1);
    expect(["contract", "ran", "verdict", "tickets", "followup"].every((k) => q(`acc-flow-${k}`))).toBe(true);
    const rows = all("acc-musthaves-row");
    expect(rows[0].dataset.status).toBe("missing");
    expect(rows.at(-1)!.dataset.status).toBe("met");
    expect(all("acc-gap").length).toBe(2);
    expect(q("acc-gaps-ledger")!.getAttribute("href")).toContain("tab=findings");
    expect(host.textContent).not.toMatch(/passed/i);
  });

  it("opens the command an E-id names, as BOSS recorded it, and closes it", async () => {
    await act(async () => { root.render(<AcceptanceReport runId={RUN_ID} projectId={PROJECT_ID} />); });
    await flush();
    await click(q("acc-eref-E4"));
    expect(fetched).toContain(`/v1/acceptance-checks/${CHECK_ID}?command=E4`);
    expect(q("acc-exec-out")!.textContent).toContain("No rule to make target");
    expect(q("acc-exec")!.textContent).toContain("exit 2");
    await click(q("acc-exec-close"));
    expect(q("acc-exec")).toBeNull();
  });

  it("lists every command from the flow's Ran it, and checks again on a press", async () => {
    await act(async () => { root.render(<AcceptanceReport runId={RUN_ID} projectId={PROJECT_ID} />); });
    await flush();
    await click(host.querySelector<HTMLElement>("[data-testid=acc-flow-ran] button"));
    expect(q("acc-commands")!.textContent).toContain("GET http://localhost:8081/payments");
    await click(q("acc-musthaves-commands"));
    expect(q("acc-commands")).toBeNull();
    await click(q("acc-recheck"));
    expect(writes.calls[0]).toMatchObject({ path: `/v1/workflow-runs/${RUN_ID}/acceptance/recheck`, method: "POST" });
    expect(q("acc-recheck-said")!.textContent).toContain("Checking again");
    expect(q("acc-open-pr")!.textContent).toContain("Open PR #1");
  });
});

describe("the run page", () => {
  it("shows the verdict and the flow, and opens the report", async () => {
    const open = vi.fn();
    await act(async () => { root.render(<RunAcceptanceStrip runId={RUN_ID} projectId={PROJECT_ID} onOpenReport={open} />); });
    await flush();
    expect(q("acc-strip-verdict")!.textContent).toBe("Not accepted");
    expect(q("acc-strip-flow-followup")!.querySelector("a")!.getAttribute("href")).toContain("crun_9a1b2c3d");
    await click(q("acc-strip-report"));
    expect(open).toHaveBeenCalled();
    expect(q("acc-strip-ledger")!.getAttribute("href")).toContain("fpr=");
  });
});

describe("W2: the decision card's section", () => {
  it("shows the top five gaps, the tickets under the source ticket, and sends back", async () => {
    await act(async () => { root.render(<AcceptanceCardSection recommendation={CARD_REC} decisionId="dec_1" projectId={PROJECT_ID} runHref="/?area=delivery_workflows" />); });
    expect(q("acc-card-line")!.textContent).toContain("9 of 21 must-haves missing");
    expect(q("acc-card-line")!.textContent).not.toMatch(/passed/i);
    expect(all("acc-card-table-row").length).toBe(5);
    expect(host.textContent).toContain("+ 3 more");
    expect(q("acc-card-tickets")!.textContent).toContain("2 tickets filed");
    expect(q("acc-card-tickets")!.textContent).toContain("GW-142");
    expect(q("acc-card-tickets")!.textContent).toContain("follow-up already ran once");
    await click(q("acc-send-back"));
    expect(writes.calls[0]).toMatchObject({ path: "/v1/decisions/dec_1/acceptance/send-back" });
    expect(q("acc-send-back-said")!.textContent).toContain("follow-up crun_abc…");
  });

  it("a met card is accepted and folds its table; a lean card is labelled and has no Send back", async () => {
    const met = { acceptance: { ...CARD_REC.acceptance, accepted: true, verdict: "met", items_total: 14,
      counts: { met: 14, partial: 0, missing: 0, human: 1, unjudged: 0 }, items: [CARD_REC.acceptance.items[0]] } };
    await act(async () => { root.render(<AcceptanceCardSection recommendation={met} projectId={PROJECT_ID} />); });
    expect(q("acc-card-verdict")!.textContent).toBe("Accepted");
    expect(q("acc-card-line")!.textContent).toContain("All 14 must-haves met");
    expect(q("acc-send-back")).toBeNull();
    // "A follow-up is queued; the run did not wait" only when a follow-up really exists.
    const lean = { acceptance: CARD_REC.acceptance, followup_run_id: "crun_fu1" };
    await act(async () => { root.render(<AcceptanceCardSection recommendation={lean} projectId={PROJECT_ID} />); });
    expect(q("acc-card-lean")!.textContent).toContain("acceptance: not met");
    const noFollowUp = { acceptance: { ...CARD_REC.acceptance, open_tickets: [] } };
    await act(async () => { root.render(<AcceptanceCardSection recommendation={noFollowUp} projectId={PROJECT_ID} />); });
    expect(q("acc-card-lean")).toBeNull();
    expect(q("acc-send-back")).toBeNull();
  });
});

describe("the report keeps one report", () => {
  const UI = codeOnly("app/run-report-ui.tsx");
  it("puts the acceptance block before the details divider, and the old 'not verified' list only on unchecked runs", () => {
    expect(UI.indexOf("<AcceptanceReport")).toBeLessThan(UI.indexOf("Details: what was done"));
    expect(UI.indexOf("Details: what was done")).toBeLessThan(UI.indexOf("What was built"));
    expect(UI).toContain("How it was checked");
    expect(UI).toContain("{!v2 && product.acceptance?.length ? (");
  });
  it("a checked run lists its ledger rows once: What to do next keeps only what the gaps do not say", () => {
    expect(UI).toContain('!(checked && n.source === "ledger")');
  });
  it("the run page and the decision card use the same components", () => {
    expect(codeOnly("app/delivery-workflows-ui.tsx")).toContain("<RunAcceptanceStrip");
    expect(codeOnly("app/decision-inbox-ui.tsx")).toContain("<AcceptanceCardSection");
  });
});
