// @vitest-environment happy-dom
/**
 * A WORKFLOW BOSS DESIGNED IS REVIEWED ON ITS OWN SCREEN (T9, BOSSAPP-1572; wireframe in #466).
 *
 * Click by click, every control: the diff, the meeting and its transcript, Edit (rename, remove,
 * JSON, undo), Start a run, Approve (with an edit that drops a gate refused beside its step, a
 * 409 said in words, and the library and run links after), Reject (a reason is required),
 * Cancel, Back, the permission gate (refused buttons say why and do nothing), the Library's
 * "Designed by BOSS" strip behind the switch, and the Approvals card's link here.
 */
import React, { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const can = { allowed: true, reason: "", needsStepUp: false };
vi.mock("../components/identity/identity-provider", async (original) => ({
  ...(await original<typeof import("../components/identity/identity-provider")>()),
  useCan: () => can,
}));
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const { DesignReview, DesignedByBoss, designHref, readDesignParam } = await import("../app/workflows/design-review");
const { decisionCardLines } = await import("../app/decision-inbox-ui");

const SPEC = {
  steps: [
    { id: "scheduled_ingest", kind: "capability", binding: { agent_work: true }, next: ["reconciliation"] },
    { id: "reconciliation", kind: "capability", binding: { agent_work: true }, next: ["release_approval"] },
    { id: "release_approval", kind: "decision", approval: { approver_role: "ceo" } },
  ],
};
const DRAFT = {
  id: "wdd_1", name: "Nightly vendor ETL", origin: "designed", status: "pending",
  brief: "Ingest three vendors' SFTP drops nightly, reconcile, report.", steps: 3,
  nearest_standard: "minor_feature", fallback: "minor_feature", decision_id: "dec_1", definition_id: "def_1",
  cost_usd_micros: 420000, model_calls: 14, spec: SPEC,
  step_list: [
    { id: "scheduled_ingest", name: "scheduled ingest", what: "agent step", kind: "capability", gate: false,
      skills: [], next: [], proposed_by: "Architect", why: "three SFTP drops nightly" },
    { id: "reconciliation", name: "reconciliation", what: "agent step", kind: "capability", gate: false,
      skills: [], next: [], proposed_by: "Quality", why: "the numbers must agree" },
    { id: "release_approval", name: "release approval", what: "decision", kind: "decision", gate: true,
      skills: [], next: [] },
  ],
  fit: [{ key: "minor_feature", score: 41, words: "Doesn't fit", because: "no ingest step", missing: ["ingest"] },
        { key: "fast_fix", score: 20, words: "Doesn't fit", because: "", missing: [] }],
  diff_vs_nearest: { added: ["scheduled_ingest", "reconciliation"], removed: ["deploy"], reordered: [] },
  dissent: [{ seat: "Security", point: "wanted a PII scan before load" }],
  missing_grants: [{ step_id: "reconciliation", skill: "recon-checks", needs: "a grant" }],
  binding_problems: [], estimate: { minutes: 38 }, risk: [],
  meeting: { run_id: "mtg_1", transcript: {
    participants: ["PM", "Security"],
    rounds: [{ round: "Proposals", turns: [{ seat: "PM", gist: "research first", said: "We should research." },
                                          { seat: "Security", gist: "PII scan", said: "Scan for PII." }] },
             { round: "Critique", turns: [{ seat: "PM", gist: "ok", said: "Agreed." }] }],
    synthesis: "Five steps, one dissent." } },
  decision: { id: "dec_1", status: "pending" }, provenance: null, started_run_id: null,
};

let root: Root | null = null;
let host: HTMLElement | null = null;
let posts: Array<{ url: string; body: Record<string, unknown> }> = [];
let answers: Array<[number, unknown]> = [];
let draft: Record<string, unknown> = DRAFT;
let listEnabled = true;

beforeEach(() => {
  posts = []; answers = []; draft = JSON.parse(JSON.stringify(DRAFT)); listEnabled = true;
  can.allowed = true; can.reason = "";
  window.history.replaceState(null, "", "/?area=delivery_workflows&design=wdd_1");
  vi.stubGlobal("fetch", vi.fn(async (input: unknown, init?: RequestInit) => {
    const url = String(input);
    const json = (b: unknown, status = 200) => new Response(JSON.stringify(b), { status, headers: { "Content-Type": "application/json" } });
    if (init?.method === "POST") {
      posts.push({ url, body: JSON.parse(String(init.body)) });
      const [s, b] = answers.shift() ?? [200, {}];
      return json(b, s);
    }
    if (url.startsWith("/api/delivery-workflows")) return json({ items: [{ definition_id: "def_1", workflow_key: "nightly_vendor_etl" }] });
    if (url.startsWith("/v1/workflow-designs?")) {
      return json({ enabled: listEnabled, items: [{ id: "wdd_1", name: "Nightly vendor ETL", steps: 3, status: "pending",
                                                   best_fit: { words: "Doesn't fit" } }] });
    }
    if (url.startsWith("/v1/workflow-designs/wdd_1")) return json(draft);
    if (url.startsWith("/v1/workflow-designs/wdd_2")) return json({ ...draft, id: "wdd_2", name: "Weekly vendor ETL" });
    return json({}, 404);
  }));
});
afterEach(() => { act(() => root?.unmount()); root = null; host?.remove(); host = null; vi.unstubAllGlobals(); });

const settle = () => act(async () => { for (let i = 0; i < 10; i++) await new Promise((r) => setTimeout(r, 0)); });
const $ = (id: string) => host!.querySelector(`[data-testid="${id}"]`) as HTMLElement | null;
const click = async (el: Element | null) => {
  expect(el).not.toBeNull();
  await act(async () => { (el as HTMLElement).click(); });
  await settle();
};
const type = async (el: Element | null, value: string) => {
  const proto = el instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
  await act(async () => {
    Object.getOwnPropertyDescriptor(proto, "value")!.set!.call(el, value);
    el!.dispatchEvent(new Event("input", { bubbles: true }));
  });
  await settle();
};

async function open(onBack = vi.fn()) {
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
  await act(async () => root!.render(<DesignReview projectId="p1" draftId="wdd_1" onBack={onBack} />));
  await settle();
  return onBack;
}

describe("what the screen shows", () => {
  it("the steps, who proposed each and why, the gate, the fit with its reasons, the cost and the grants", async () => {
    await open();
    expect($("design-name")!.textContent).toBe("Nightly vendor ETL");
    expect($("design-status")!.textContent).toBe("Waiting for you");
    expect($("design-origin")!.textContent).toBe("Designed by BOSS");
    expect($("design-fallback")!.textContent).toBe("Until you answer, minor_feature runs.");
    expect(host!.querySelectorAll('[data-testid^="design-step-"][data-testid$="_ingest"], [data-testid="design-step-reconciliation"], [data-testid="design-step-release_approval"]')).toHaveLength(3);
    expect($("design-step-scheduled_ingest")!.textContent).toContain("by Architect");
    expect($("design-step-scheduled_ingest")!.textContent).toContain("three SFTP drops nightly");
    expect($("design-step-scheduled_ingest")!.textContent).toContain("+added");
    expect($("design-gate-release_approval")).not.toBeNull();
    expect($("design-fit")!.textContent).toContain("Doesn't fit");
    expect($("design-fit-score")!.textContent).toBe("41");
    expect($("design-fit-why")!.getAttribute("data-tip")).toBe("no ingest step; missing: ingest");
    expect($("design-fit-because")!.textContent).toBe("no ingest step. Missing: ingest.");
    expect($("design-cost")!.textContent).toContain("Meeting $0.42 · 14 calls");
    expect($("design-cost")!.textContent).toContain("~38 min");
    expect($("design-grants")!.textContent).toContain("reconciliation → skill recon-checks");
    expect($("design-grants-link")!.getAttribute("href")).toContain("area=workforce");
    expect($("design-meeting-link")!.getAttribute("href")).toBe("/?area=meetings&meeting=mtg_1");
  });

  it("every action and chip has a tooltip", async () => {
    await open();
    for (const id of ["design-back", "design-diff-toggle", "design-edit", "design-approve", "design-reject",
                      "design-meeting-link", "design-status", "design-origin", "design-grants-link"]) {
      expect($(id)!.getAttribute("data-tip"), id).toBeTruthy();
    }
    for (const b of host!.querySelectorAll("button, a.wf-btn")) expect(b.querySelector("svg"), b.textContent!).not.toBeNull();
  });

  it("Diff shows what it adds, removes and reorders against the nearest standard, and hides again", async () => {
    await open();
    expect($("design-diff")).toBeNull();
    await click($("design-diff-toggle"));
    expect($("design-diff-added")!.textContent).toContain("scheduled ingest, reconciliation");
    expect($("design-diff-removed")!.textContent).toContain("deploy");
    expect($("design-diff-toggle")!.getAttribute("aria-pressed")).toBe("true");
    await click($("design-diff-toggle"));
    expect($("design-diff")).toBeNull();
  });

  it("the meeting: who agreed, who dissented, and the transcript round by round", async () => {
    await open();
    expect($("design-flow")!.textContent).toContain("PM→research first");
    expect($("design-flow")!.textContent).toContain("dissent");
    expect($("design-dissent")!.textContent).toContain("Security: “wanted a PII scan before load”");
    const transcript = $("design-transcript") as HTMLDetailsElement;
    expect(transcript.open).toBe(false);
    await click(transcript.querySelector("summary"));
    expect(transcript.open).toBe(true);
    expect(transcript.textContent).toContain("Transcript (2 rounds)");
    expect(transcript.textContent).toContain("Scan for PII.");
    expect(transcript.textContent).toContain("Five steps, one dissent.");
    const meeting = $("design-meeting") as HTMLDetailsElement;
    await click(meeting.querySelector("summary"));
    expect(meeting.open).toBe(false);
  });

  it("below 1024 px the meeting starts folded, and opens on a press", async () => {
    vi.stubGlobal("matchMedia", (q: string) => ({ matches: !/min-width: 1024px/.test(q), media: q,
      addEventListener: () => {}, removeEventListener: () => {} }));
    await open();
    const meeting = $("design-meeting") as HTMLDetailsElement;
    expect(meeting.open).toBe(false);
    await click(meeting.querySelector("summary"));
    expect(meeting.open).toBe(true);
  });

  it("Back returns to the library", async () => {
    const onBack = await open();
    await click($("design-back"));
    expect(onBack).toHaveBeenCalledTimes(1);
  });
});

describe("edit before approving", () => {
  it("rename, then Undo edits drops the change", async () => {
    await open();
    await click($("design-edit"));
    expect($("design-edited")!.textContent).toBe("Editing");
    await type($("design-step-name-reconciliation"), "Reconcile totals");
    expect($("design-edited")!.textContent).toBe("Edited: you approve your version");
    await click($("design-edit-reset"));
    expect($("design-edited")).toBeNull();
    expect($("design-step-name-reconciliation")).toBeNull();
  });

  it("an edit that drops a gate is refused, in the API's words, and nothing is approved", async () => {
    await open();
    await click($("design-edit"));
    expect($("design-step-remove-release_approval")!.getAttribute("data-tip")).toContain("cannot be removed");
    await click($("design-step-remove-release_approval"));
    expect($("design-step-release_approval")).toBeNull();
    answers.push([422, { detail: "Your edit cannot be approved.", problems: [
      { step_id: "release_approval", field: "steps", detail: "Your edit removes the release_approval gate from the draft the meeting agreed." },
    ] }]);
    await click($("design-approve"));
    expect(posts).toHaveLength(1);
    expect(posts[0].url).toBe("/v1/workflow-designs/wdd_1/approve");
    expect((posts[0].body.spec as typeof SPEC).steps.map((s) => s.id)).toEqual(["scheduled_ingest", "reconciliation"]);
    expect(posts[0].body).not.toHaveProperty("actor");
    expect($("design-refusal")!.textContent).toContain("Your edit cannot be approved.");
    expect($("design-problem-general")!.textContent).toContain("removes the release_approval gate");
    expect($("design-status")!.textContent).toBe("Waiting for you");
  });

  it("a problem pinned to a step that is still there shows beside that step", async () => {
    await open();
    await click($("design-edit"));
    await type($("design-step-name-reconciliation"), "Reconcile");
    answers.push([422, { detail: "Your edit cannot be approved.", problems: [
      { step_id: "reconciliation", field: "approval", message: "your edit removes the reconciliation gate." },
    ] }]);
    await click($("design-approve"));
    expect($("design-problem-reconciliation")!.textContent).toContain("removes the reconciliation gate");
    expect($("design-step-reconciliation")!.hasAttribute("data-invalid")).toBe(true);
  });

  it("JSON: a bad spec is refused in words, Cancel closes, a good one becomes the edit", async () => {
    await open();
    await click($("design-edit"));
    await click($("design-edit-json"));
    await type($("design-json-text"), "{ not json");
    await click($("design-json-apply"));
    expect($("design-json-error")!.textContent).toContain("Not valid JSON");
    await type($("design-json-text"), JSON.stringify({ name: "x" }));
    await click($("design-json-apply"));
    expect($("design-json-error")!.textContent).toBe("The spec needs a steps list.");
    await click($("design-json-cancel"));
    expect($("design-json")).toBeNull();
    await click($("design-edit-json"));
    await type($("design-json-text"), JSON.stringify({ steps: [...SPEC.steps, { id: "report", kind: "capability" }] }));
    await click($("design-json-apply"));
    expect($("design-json")).toBeNull();
    expect($("design-step-report")).not.toBeNull();
  });
});

describe("an edit stays with its draft (review fixes)", () => {
  it("JSON whose steps are not objects with ids is refused in words, and the screen stays up", async () => {
    await open();
    await click($("design-edit"));
    for (const steps of [[null, ...SPEC.steps], [...SPEC.steps, 7], [{ kind: "capability" }]]) {
      await click($("design-edit-json"));
      await type($("design-json-text"), JSON.stringify({ steps }));
      await click($("design-json-apply"));
      expect($("design-json-error")!.textContent).toMatch(/^Step \d+ needs to be an object with an id\.$/);
      expect($("design-steps")).not.toBeNull();
      await click($("design-json-cancel"));
    }
    await type($("design-step-name-reconciliation"), "Reconcile");
    expect($("design-step-name-reconciliation")).not.toBeNull();
  });

  it("moving to another draft (Back/Forward) drops the edit: it is never approved as the other draft", async () => {
    await open();
    await click($("design-edit"));
    await click($("design-step-remove-scheduled_ingest"));
    expect($("design-edited")!.textContent).toBe("Edited: you approve your version");
    await act(async () => root!.render(<DesignReview projectId="p1" draftId="wdd_2" onBack={vi.fn()} />));
    await settle();
    expect($("design-name")!.textContent).toBe("Weekly vendor ETL");
    expect($("design-edited")).toBeNull();
    expect($("design-step-scheduled_ingest")).not.toBeNull();
    answers.push([200, { already: false, decision_id: "dec_2" }]);
    await click($("design-approve"));
    expect(posts).toHaveLength(1);
    expect(posts[0].url).toBe("/v1/workflow-designs/wdd_2/approve");
    expect(posts[0].body).not.toHaveProperty("spec");
  });
});

describe("JSON typed but not applied", () => {
  it("Approve waits: disabled with its reason, a press (or Enter) sends nothing; Use it or Cancel frees it", async () => {
    await open();
    await click($("design-edit"));
    await click($("design-edit-json"));
    // Opened, untouched: nothing differs from what is shown, so Approve is free.
    expect($("design-approve")!.getAttribute("aria-disabled")).toBeNull();
    const typed = { steps: SPEC.steps.slice(1) };
    await type($("design-json-text"), JSON.stringify(typed));
    const btn = $("design-approve")!;
    expect(btn.getAttribute("aria-disabled")).toBe("true");
    expect(btn.getAttribute("data-tip")).toBe("Apply or discard your JSON edit first");
    expect(btn.getAttribute("title")).toBe("Apply or discard your JSON edit first");
    await click(btn);
    await act(async () => { btn.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true })); });
    await settle();
    expect(posts).toHaveLength(0);
    // Cancel discards it: Approve is free again and sends no edit of the JSON.
    await click($("design-json-cancel"));
    expect($("design-approve")!.getAttribute("aria-disabled")).toBeNull();
    // Use it applies it: Approve sends exactly that spec.
    await click($("design-edit-json"));
    await type($("design-json-text"), JSON.stringify(typed));
    await click($("design-json-apply"));
    expect($("design-approve")!.getAttribute("aria-disabled")).toBeNull();
    answers.push([200, { already: false, decision_id: "dec_1" }]);
    await click($("design-approve"));
    expect(posts).toHaveLength(1);
    expect(posts[0].body.spec).toEqual(typed);
  });
});

describe("approve", () => {
  it("with Start a run: one POST, then the library entry and the started run are linked", async () => {
    await open();
    await click($("design-start-run"));
    expect(($("design-start-run") as HTMLInputElement).checked).toBe(true);
    answers.push([200, { already: false, decision_id: "dec_1",
                         draft: { ...DRAFT, status: "approved", decided_by: "ana", published_version_id: "v1", started_run_id: "wfr_7" } }]);
    await click($("design-approve"));
    expect(posts).toEqual([{ url: "/v1/workflow-designs/wdd_1/approve", body: { project_id: "p1", start_run: true } }]);
    expect($("design-status")!.textContent).toBe("In the library");
    expect($("design-approved")!.textContent).toContain("Approved by ana.");
    expect($("design-library-link")!.getAttribute("href")).toBe("/?area=delivery_workflows&tab=library&wf=nightly_vendor_etl");
    expect($("design-run-link")!.getAttribute("href")).toBe("/?area=delivery_workflows&wfr=wfr_7");
    expect($("design-approve")).toBeNull();
    expect($("design-edit")).toBeNull();
  });

  it("a 409 refusal shows its text", async () => {
    await open();
    answers.push([409, { detail: "Dynamic workflow design is off for this project (Setup › Advanced › Each new project); turn it on to approve a designed workflow." }]);
    await click($("design-approve"));
    expect($("design-refusal")!.textContent).toContain("Dynamic workflow design is off for this project");
  });

  it("the library link opens the workflow in the console", async () => {
    draft = { ...DRAFT, status: "approved", started_run_id: null };
    await open();
    expect($("design-run-link")).toBeNull();
    await click($("design-library-link"));
    expect(window.location.search).toContain("wf=nightly_vendor_etl");
    expect(window.location.search).not.toContain("design=");
  });
});

describe("reject", () => {
  it("needs a reason: an empty one sends nothing; with one it is kept and shown", async () => {
    await open();
    await click($("design-reject"));
    expect($("design-reject-form")).not.toBeNull();
    await click($("design-reject-send"));
    expect(posts).toHaveLength(0);
    expect($("design-reject-send")!.getAttribute("aria-disabled")).toBe("true");
    expect($("design-reject-send")!.getAttribute("title")).toContain("reason is required");
    await type($("design-reject-reason"), "We already run this by hand");
    answers.push([200, { already: false, draft: { ...DRAFT, status: "rejected", decided_by: "ana", reject_reason: "We already run this by hand" } }]);
    await click($("design-reject-send"));
    expect(posts).toEqual([{ url: "/v1/workflow-designs/wdd_1/reject", body: { project_id: "p1", reason: "We already run this by hand" } }]);
    expect($("design-rejected")!.textContent).toContain("“We already run this by hand”");
    expect($("design-rejected")!.textContent).toContain("minor_feature keeps running.");
  });

  it("Cancel closes the form and keeps it waiting", async () => {
    await open();
    await click($("design-reject"));
    await type($("design-reject-reason"), "no");
    await click($("design-reject-cancel"));
    expect($("design-reject-form")).toBeNull();
    expect($("design-reject")).not.toBeNull();
    expect(posts).toHaveLength(0);
  });
});

describe("who may answer", () => {
  it("without workflow:publish the buttons say why and do nothing", async () => {
    can.allowed = false; can.reason = "Needs “Publish workflows”, ask an Admin";
    await open();
    for (const id of ["design-approve", "design-reject"]) {
      expect($(id)!.getAttribute("aria-disabled"), id).toBe("true");
      expect($(id)!.getAttribute("title"), id).toContain("Needs “Publish workflows”");
      expect($(id)!.getAttribute("data-tip"), id).toContain("workflow_manage");
      await click($(id));
    }
    expect(posts).toHaveLength(0);
    expect($("design-reject-form")).toBeNull();
    expect(($("design-start-run") as HTMLInputElement).disabled).toBe(true);
  });
});

describe("where it is reached from", () => {
  it("Library › Designed by BOSS lists what waits and opens it", async () => {
    const onOpen = vi.fn();
    host = document.createElement("div");
    document.body.appendChild(host);
    root = createRoot(host);
    await act(async () => root!.render(<DesignedByBoss projectId="p1" onOpen={onOpen} />));
    await settle();
    expect($("designed-by-boss")!.textContent).toContain("waiting for you (1)");
    await click($("designed-open-wdd_1"));
    expect(onOpen).toHaveBeenCalledWith("wdd_1");
  });

  it("with the switch off, the Library shows nothing", async () => {
    listEnabled = false;
    host = document.createElement("div");
    document.body.appendChild(host);
    root = createRoot(host);
    await act(async () => root!.render(<DesignedByBoss projectId="p1" onOpen={vi.fn()} />));
    await settle();
    expect($("designed-by-boss")).toBeNull();
  });

  it("the Approvals card links to this screen", () => {
    const lines = decisionCardLines({
      id: "dec_1", status: "pending", question: "New workflow: Nightly vendor ETL", riskTier: 2,
      recommendation: { action: "approve_designed_workflow", draft_id: "wdd_1", name: "Nightly vendor ETL" },
      allowedActions: [],
    } as never, "p1", "org1");
    const link = lines.links.find((l) => l.testid === "decision-link-design");
    expect(link?.href).toBe("/?org=org1&area=delivery_workflows&design=wdd_1");
    expect(designHref("wdd_1")).toBe("/?area=delivery_workflows&design=wdd_1");
  });

  it("the URL opens it only inside Workflows", () => {
    expect(readDesignParam("?area=delivery_workflows&design=wdd_1")).toBe("wdd_1");
    expect(readDesignParam("?area=govern&design=wdd_1")).toBeNull();
  });
});
