/** Every view renders its loading, error, empty and ready states, with the a11y invariants kept. */
import { describe, expect, it, vi } from "vitest";

import { AttestationInbox } from "../components/attestation-inbox";
import { ControlDetailView } from "../components/control-detail";
import { GapList } from "../components/gap-list";
import { ObligationRegister } from "../components/obligation-register";
import { ReportView } from "../components/report-view";
import { ApiError } from "../lib/api/client";
import { mockRegApi } from "../lib/api/mock";
import { a11yProblems, button, click, mount, never, TODAY, type } from "./_render";

const noop = () => {};

describe("the obligation register", () => {
  it("lists every obligation with its controls and status, and filters", async () => {
    const onOpen = vi.fn();
    const el = await mount(<ObligationRegister api={mockRegApi("lead-1")} onOpenControl={onOpen} />);
    const rows = el.querySelectorAll("tbody tr");
    expect(rows.length).toBe(5);
    expect(el.textContent).toContain("SYN-OPRES 6.1");
    expect(a11yProblems(el)).toEqual([]);
    const gapRow = [...rows].find((r) => r.textContent?.includes("SYN-OPRES 6.1"))!;
    expect(gapRow.textContent).toContain("Gap");
    expect(gapRow.textContent).toContain("None");
    await type(el.querySelector("select")!, "SYN-RECORDS");
    expect(el.querySelectorAll("tbody tr").length).toBe(1);
    await type(el.querySelector("select")!, "");
    const status = [...el.querySelectorAll("select")][2];
    await type(status, "attested");
    expect(el.querySelectorAll("tbody tr").length).toBe(1);
    await click(button(el, "ctl-100"));
    expect(onOpen).toHaveBeenCalledWith("ctl-100");
  });

  it("says when nothing matches, and shows loading and failure", async () => {
    const api = mockRegApi();
    const el = await mount(<ObligationRegister api={api} onOpenControl={noop} />);
    await type([...el.querySelectorAll("select")][2], "unowned");
    expect(el.textContent).toContain("No obligation matches");
    const loading = await mount(<ObligationRegister api={{ ...api, register: never }} onOpenControl={noop} />);
    expect(loading.querySelector("[role=status]")?.textContent).toContain("Loading");
    const failed = await mount(<ObligationRegister api={{ ...api, register: () => Promise.reject(new Error("down")) }} onOpenControl={noop} />);
    expect(failed.querySelector("[role=alert]")?.textContent).toContain("down");
    expect(button(failed, "Retry")).toBeTruthy();
  });
});

describe("the control detail", () => {
  it("shows mapping, implementation, evidence, history with signer and checker, and the audit trail", async () => {
    const el = await mount(<ControlDetailView api={mockRegApi("lead-1")} controlId="ctl-300" canAssign={false} onBack={noop} />);
    const text = el.textContent ?? "";
    for (const s of ["Annual recovery test", "SYN-OPRES 5.3", "repo:resilience-runner/scheduler.py", "Remediation build",
      "2026-Q4", "Awaiting review", "owner-1", "gap-002", "crun_synthetic0001", "Audit trail"]) expect(text).toContain(s);
    expect(el.querySelector("form[aria-label='Assign the owner']")).toBeNull();
    expect(a11yProblems(el)).toEqual([]);
  });

  it("lets the lead assign the owner and refuses an empty name", async () => {
    const el = await mount(<ControlDetailView api={mockRegApi("lead-1")} controlId="ctl-100" canAssign onBack={noop} />);
    await click(button(el, "Assign"));
    expect(el.querySelector("[role=alert]")?.textContent).toContain("Name the owner");
    await type(el.querySelector("input")!, "owner-2");
    await click(button(el, "Assign"));
    expect(el.textContent).toContain("Owner set to owner-2");
    expect(el.querySelector(".ra-facts")?.textContent).toContain("owner-2");
  });

  it("shows the API's refusal in words", async () => {
    const el = await mount(<ControlDetailView api={mockRegApi("owner-1")} controlId="ctl-100" canAssign onBack={noop} />);
    await type(el.querySelector("input")!, "owner-2");
    await click(button(el, "Assign"));
    expect(el.querySelector("[role=alert]")?.textContent).toContain("assigns control owners");
  });
});

describe("the gap list", () => {
  it("puts open gaps first and links the remediation build", async () => {
    const onOpen = vi.fn();
    const el = await mount(<GapList api={mockRegApi()} onOpenControl={onOpen} />);
    const rows = [...el.querySelectorAll("tbody tr")];
    expect(rows.map((r) => r.querySelector(".ra-mono")?.textContent)).toEqual(["gap-001", "gap-002"]);
    expect(rows[0].textContent).toContain("Missing control");
    expect(rows[0].textContent).toContain("Not started");
    expect(rows[1].textContent).toContain("crun_synthetic0001");
    expect(a11yProblems(el)).toEqual([]);
    await click(button(el, "ctl-300"));
    expect(onOpen).toHaveBeenCalledWith("ctl-300");
    const empty = await mount(<GapList api={{ ...mockRegApi(), gaps: async () => ({ items: [] }) }} onOpenControl={noop} />);
    expect(empty.textContent).toContain("No gaps");
  });
});

describe("the report", () => {
  it("shows the chain, the completeness check and exports what is filtered", async () => {
    const el = await mount(<ReportView api={mockRegApi("auditor-1")} />);
    const text = el.textContent ?? "";
    expect(text).toContain("Not complete");
    expect(text).toContain("Obligations with no control: obl-004");
    expect(text).toContain("Open gaps: gap-001");
    expect(el.querySelectorAll(".ra-report-row").length).toBe(5);
    const chain = el.querySelector(".ra-chain")!.textContent ?? "";
    for (const step of ["Control", "Implementation", "Evidence", "Attestation"]) expect(chain).toContain(step);
    expect(a11yProblems(el)).toEqual([]);
    await type(el.querySelector("select")!, "SYN-OPRES");
    const links = [...el.querySelectorAll("a[download]")].map((a) => a.getAttribute("href"));
    expect(links).toEqual(["/v1/packs/reg-change/report?regulation=SYN-OPRES&download=1",
      "/v1/packs/reg-change/report.pdf?regulation=SYN-OPRES",
      "/v1/packs/reg-change/report.csv?regulation=SYN-OPRES"]);
    expect(el.querySelectorAll(".ra-report-row").length).toBe(4);
  });
});

describe("the inbox", () => {
  it("shows each person what to attest, review or chase", async () => {
    const owner = await mount(<AttestationInbox api={mockRegApi("owner-2")} onOpenControl={noop} today={TODAY} />);
    const whys = [...owner.querySelectorAll(".ra-why")].map((n) => n.textContent);
    expect(whys).toEqual(["To attest", "To review"]);
    expect(owner.textContent).toContain("overdue");
    expect(a11yProblems(owner)).toEqual([]);
    const lead = await mount(<AttestationInbox api={mockRegApi("lead-1")} onOpenControl={noop} today={TODAY} />);
    expect([...lead.querySelectorAll(".ra-why")].every((n) => n.textContent === "Escalated to you")).toBe(true);
    expect(lead.textContent).toContain("Compliance lead");
    const none = await mount(<AttestationInbox api={mockRegApi("owner-1")} onOpenControl={noop} today={TODAY} />);
    expect(none.textContent).toContain("Nothing waiting on you");
  });

  it("refuses a missing statement or evidence before sending, then signs", async () => {
    const api = mockRegApi("owner-3");
    const submit = vi.spyOn(api, "submit");
    const el = await mount(<AttestationInbox api={api} onOpenControl={noop} today={TODAY} />);
    await click(button(el, /Sign attestation/));
    expect(el.querySelector("[role=alert]")?.textContent).toContain("statement");
    await type(el.querySelector("textarea")!, "Retention held all period.");
    await click(button(el, /Sign attestation/));
    expect(el.querySelector("[role=alert]")?.textContent).toContain("evidence");
    expect(submit).not.toHaveBeenCalled();
    await click(el.querySelector("input[type=checkbox]")!);
    await click(button(el, /Sign attestation/));
    expect(submit).toHaveBeenCalledWith(expect.stringMatching(/^att_/), "Retention held all period.", ["ev-500-a"], "effective");
    expect(el.querySelector("[role=status].ra-ok")?.textContent).toContain("ctl-500 attested");
    expect(el.textContent).toContain("Nothing waiting on you");
  });

  it("an exception needs no evidence, and someone else closes it with the fix's evidence", async () => {
    const api = mockRegApi("owner-3");
    const el = await mount(<AttestationInbox api={api} onOpenControl={noop} today={TODAY} />);
    await click(el.querySelectorAll("input[type=radio]")[1]);
    await type(el.querySelector("textarea")!, "The retention job failed in November.");
    await click(button(el, "Raise exception"));
    expect(el.textContent).toContain("exception raised; the compliance lead is told");
    const id = (await api.control("ctl-500")).history[0].id;
    await expect(api.closeException(id, "fixed", ["ev-500-a"])).rejects.toThrow(/cannot close it/);
  });

  it("the close form asks for a note and evidence", async () => {
    const base = mockRegApi("lead-1");
    const inbox = await base.inbox();
    const item = { ...inbox.items[0], why: "close_exception" as const,
      attestation: { ...inbox.items[0].attestation, status: "exception" as const, exception_raised_by: "owner-2", statement: "Sign-off skipped." } };
    const closeException = vi.fn(async () => ({ ...item.attestation, status: "attested" as const }));
    const api = { ...base, inbox: async () => ({ ...inbox, items: [item] }), closeException };
    const el = await mount(<AttestationInbox api={api} onOpenControl={noop} today={TODAY} />);
    expect(el.textContent).toContain("Exception to close");
    expect(a11yProblems(el)).toEqual([]);
    await click(button(el, "Close exception"));
    expect(el.querySelector("[role=alert]")?.textContent).toContain("how the control was fixed");
    const [note, links] = [...el.querySelectorAll("textarea")];
    await type(note, "Committee met; tolerance signed.");
    await click(button(el, "Close exception"));
    expect(el.querySelector("[role=alert]")?.textContent).toContain("evidence of the fix");
    await type(links, "ev-200-a");
    await click(button(el, "Close exception"));
    expect(closeException).toHaveBeenCalledWith(item.attestation.id, "Committee met; tolerance signed.", ["ev-200-a"]);
  });

  it("shows the server's refusal of an unsafe link", async () => {
    const el = await mount(<AttestationInbox api={mockRegApi("owner-3")} onOpenControl={noop} today={TODAY} />);
    const [statement, links] = [...el.querySelectorAll("textarea")];
    await type(statement, "ok");
    await type(links, "javascript:alert(1)");
    await click(button(el, /Sign attestation/));
    expect(el.querySelector("[role=alert]")?.textContent).toContain("https://");
  });

  it("maker-checker: a high-risk control goes for review, a return needs a reason", async () => {
    const api = mockRegApi("owner-2");
    const el = await mount(<AttestationInbox api={api} onOpenControl={noop} today={TODAY} />);
    expect(button(el, "Sign and send for review")).toBeTruthy();
    await click(button(el, "Return"));
    expect(el.querySelector("[role=alert]")?.textContent).toContain("Say why");
    const review = vi.spyOn(api, "review");
    await type([...el.querySelectorAll("textarea")].at(-1)!, "Attach the test log.");
    await click(button(el, "Return"));
    expect(review).toHaveBeenCalledWith(expect.any(String), false, "Attach the test log.");
    expect(el.textContent).toContain("ctl-300 returned to owner-1");
  });

  it("four-eyes: the signer is refused as the checker", async () => {
    const api = mockRegApi("owner-2");
    const id = (await api.inbox()).items.find((i) => i.attestation.control_id === "ctl-200")!.attestation.id;
    const el = await mount(<AttestationInbox api={api} onOpenControl={noop} today={TODAY} />);
    await type(el.querySelector("textarea")!, "Tolerances approved.");
    await click(el.querySelector("input[type=checkbox]")!);
    await click(button(el, "Sign and send for review"));
    expect(el.textContent).toContain("ctl-200 signed; sent for review.");
    // owner-2 signed ctl-200 and holds the reviewer role: it is not offered to them for review,
    // and reviewing it anyway is refused
    expect((await api.inbox()).items.map((i) => i.attestation.control_id)).toEqual(["ctl-300"]);
    await expect(api.review(id, true, "")).rejects.toBeInstanceOf(ApiError);
    await expect(api.review(id, true, "")).rejects.toThrow(/own attestation/);
  });
});
