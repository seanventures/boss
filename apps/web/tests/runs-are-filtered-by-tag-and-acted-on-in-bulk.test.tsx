// @vitest-environment happy-dom
/**
 * The Runs list's tag chips and bulk actions (BOSSAPP-1519).
 *
 * Runs were found by workflow, status and title only and stopped or removed one at a time, each
 * behind a browser confirm. Now: a chip typed as key=value filters the list (a bad key is said,
 * never sent); Stop / Run again / Purge preview first and confirm IN THE PAGE (never
 * window.confirm), acting only for the count shown; Purge needs a reason; each button is gated
 * on its own permission; and a count that changed in between is shown again, not acted on.
 */
import React, { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { BulkBar, RunTagChips, TagFilter } from "../app/workflows/runs-bulk";
import { IdentityProvider } from "../components/identity/identity-provider";
import type { MePermissionsResponse, MeResponse } from "../lib/identity/contract";
import { ROLE_PERMISSIONS } from "../lib/identity/permissions.gen";
import {
  addTerm, bulkFilter, MAX_FILTER_TERMS, parseTagTerm, previewSentence, resultSentence,
  runFilterQuery, type BulkPreview,
} from "../lib/run-tags";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let root: Root | null = null;
let host: HTMLElement | null = null;
afterEach(() => { act(() => root?.unmount()); host?.remove(); root = null; vi.restoreAllMocks(); });

const ME = {
  principal_id: "usr_x", kind: "user", display_name: "Vee", email: "v@example.com",
  org: { id: "org_1", name: "Org" }, status: "active", access_roles: ["admin"],
  sign_in: { password: true, totp: false, passkeys: 0, recovery_codes_remaining: 0, sso_links: [] },
  mfa_required: false, mfa_at: null, session_id: "s", session_expires_at: null, csrf_token: "c",
  epoch: 1, network_bound: false, banners: [], avatar_seed: null,
} as MeResponse;

function perms(role: keyof typeof ROLE_PERMISSIONS): MePermissionsResponse {
  return { epoch: 1, scope: "org", permissions: [...ROLE_PERMISSIONS[role]],
           step_up_fresh_until: null, catalogue_fingerprint: "x" };
}

async function mount(node: React.ReactElement, role: keyof typeof ROLE_PERMISSIONS = "admin") {
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
  await act(async () => root!.render(<IdentityProvider me={ME} org={perms(role)}>{node}</IdentityProvider>));
  return host;
}

const by = (id: string) => document.querySelector<HTMLElement>(`[data-testid="${id}"]`);
async function press(id: string) {
  const el = by(id);
  if (!el) throw new Error(`missing ${id}`);
  await act(async () => { el.click(); await new Promise((r) => setTimeout(r, 0)); });
}
async function settle(until: () => boolean, what: string) {
  for (let i = 0; i < 40; i += 1) {
    if (until()) return;
    await act(async () => { await new Promise((r) => setTimeout(r, 0)); });
  }
  throw new Error(`${what} did not happen: ${document.body.textContent?.slice(0, 400)}`);
}
function type(el: HTMLInputElement, value: string) {
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!;
  act(() => { setter.call(el, value); el.dispatchEvent(new Event("input", { bubbles: true })); });
}

function preview(count: number, extra: Partial<BulkPreview> = {}): BulkPreview {
  return { action: "cancel", matched: count, count, run_ids: [], remaining: 0, limit: 100,
           selection: `sel${count}`, refused_count: 0, refused: [], ...extra };
}

/** The proxy, recorded: each POST body, answered by `reply(action, body)`. */
function mockProxy(reply: (body: Record<string, unknown>) => [number, unknown]) {
  const sent: Record<string, unknown>[] = [];
  vi.spyOn(globalThis, "fetch").mockImplementation(async (_url, init) => {
    const body = JSON.parse(String((init as RequestInit)?.body ?? "{}"));
    sent.push(body);
    const [status, payload] = reply(body);
    return new Response(JSON.stringify(payload), { status, headers: { "Content-Type": "application/json" } });
  });
  return sent;
}

describe("the rules a chip is held to", () => {
  it("reads key=value and a bare key, and says why a key is refused", () => {
    expect(parseTagTerm("Env=Staging")).toEqual({ term: "env=Staging" });
    expect(parseTagTerm(" nightly ")).toEqual({ term: "nightly" });
    expect(parseTagTerm("1bad=x")).toHaveProperty("error");
    expect(parseTagTerm("")).toHaveProperty("error");
    expect(parseTagTerm(`k=${"x".repeat(257)}`)).toHaveProperty("error");
  });
  it("adds a chip once and never past the API's limit", () => {
    let terms: string[] = [];
    for (let i = 0; i < 12; i += 1) terms = addTerm(terms, `k${i}=v`);
    expect(terms).toHaveLength(MAX_FILTER_TERMS);
    expect(addTerm(["a=1"], "a=1")).toEqual(["a=1"]);
  });
  it("goes to the API as repeated tag= terms", () => {
    const q = runFilterQuery(new URLSearchParams({ tag: "batch=b1\nenv=staging", status: "failed,cancelled" }));
    expect(new URLSearchParams(q.slice(1)).getAll("tag")).toEqual(["batch=b1", "env=staging"]);
    expect(new URLSearchParams(q.slice(1)).getAll("status")).toEqual(["failed", "cancelled"]);
    expect(runFilterQuery(new URLSearchParams())).toBe("");
  });
  it("a selection narrows the chips, and the sentences say counts", () => {
    expect(bulkFilter("p", ["a=1"], ["wfr_1"])).toEqual({ project_id: "p", tag: ["a=1"], run_ids: ["wfr_1"] });
    expect(previewSentence(preview(20, { refused_count: 2, remaining: 5, limit: 20 })))
      .toBe("Stop 20 runs? 2 left out. 5 more after this batch of 20.");
    expect(previewSentence(preview(0, { matched: 3 }))).toContain("none can be stopped");
    expect(resultSentence("purge", { deleted: ["a", "b"], refused: [] }))
      .toBe("Purged 2 runs. Recorded in the audit log.");
  });
});

describe("the tag filter", () => {
  it("adds a typed chip, removes one, and refuses a bad key in words", async () => {
    const changes: string[][] = [];
    await mount(<TagFilter terms={["batch=b1"]} onChange={(t) => changes.push(t)} />);
    type(by("dw-tag-input") as HTMLInputElement, "Env=staging");
    await press("dw-tag-add");
    expect(changes.at(-1)).toEqual(["batch=b1", "env=staging"]);
    await press("dw-tag-chip-remove");
    expect(changes.at(-1)).toEqual([]);
    type(by("dw-tag-input") as HTMLInputElement, "9lives=x");
    await press("dw-tag-add");
    expect(by("dw-tag-error")?.textContent).toContain("starts with a letter");
    expect(changes).toHaveLength(2);
  });
  it("a run's own tag is a chip that filters by it", async () => {
    const picked: string[] = [];
    await mount(<RunTagChips tags={{ ticket: "42" }} onPick={(t) => picked.push(t)} />);
    await press("dw-run-tag");
    expect(picked).toEqual(["ticket=42"]);
  });
});

describe("bulk actions", () => {
  beforeEach(() => { vi.spyOn(window, "confirm").mockImplementation(() => { throw new Error("no browser dialogs"); }); });

  it("is not offered until something narrows the list", async () => {
    await mount(<BulkBar projectId="p" actor="ceo" terms={[]} selected={[]} onClearSelection={() => {}} onDone={() => {}} />);
    expect(by("dw-bulk-bar")).toBeNull();
  });

  it("stops by filter: previews, confirms in the page, acts for the count shown", async () => {
    const sent = mockProxy((b) => b.action === "bulk_preview"
      ? [200, preview(20, { not_applicable: { count: 3, reason: "only running runs can be stopped" } })]
      : [200, { action: "cancel", cancelled: Array.from({ length: 20 }, (_, i) => `wfr_${i}`), refused: [] }]);
    const done = vi.fn();
    await mount(<BulkBar projectId="p" actor="ceo" terms={["batch=b1"]} selected={[]}
                         onClearSelection={() => {}} onDone={done} />);
    await press("dw-bulk-cancel");
    await settle(() => !!by("dw-bulk-confirm"), "the confirm step");
    expect(by("dw-bulk-sentence")?.textContent).toBe("Stop 20 runs?");
    expect(by("dw-bulk-not-applicable")?.textContent).toBe("3 left out: only running runs can be stopped.");
    expect(sent[0]).toMatchObject({ action: "bulk_preview", bulk_action: "cancel", tag: ["batch=b1"], project_id: "p" });
    await press("dw-bulk-go");
    await settle(() => done.mock.calls.length === 1, "the reload");
    // EXACTLY THE RUNS SHOWN: the preview's selection goes back, not a count.
    expect(sent[1]).toMatchObject({ action: "bulk_cancel", selection: "sel20", tag: ["batch=b1"] });
    expect(sent[1]).not.toHaveProperty("expect");
    expect(by("dw-bulk-notice")?.textContent).toBe("Stopped 20 runs.");
    expect(window.confirm).not.toHaveBeenCalled();
  });

  it("purge waits for a reason, and the reason is sent", async () => {
    const sent = mockProxy((b) => b.action === "bulk_preview"
      ? [200, preview(10, { action: "purge" })]
      : [200, { action: "purge", deleted: ["a"], refused: [] }]);
    await mount(<BulkBar projectId="p" actor="ceo" terms={["batch=b1"]} selected={["wfr_1"]}
                         onClearSelection={() => {}} onDone={() => {}} />);
    await press("dw-bulk-purge");
    await settle(() => !!by("dw-bulk-go"), "the confirm step");
    expect((by("dw-bulk-go") as HTMLButtonElement).disabled).toBe(true);
    type(by("dw-bulk-reason") as HTMLInputElement, "test batch clean-up");
    expect((by("dw-bulk-go") as HTMLButtonElement).disabled).toBe(false);
    await press("dw-bulk-go");
    await settle(() => sent.length === 2, "the purge");
    expect(sent[1]).toMatchObject({ action: "bulk_purge", selection: "sel10", reason: "test batch clean-up", run_ids: ["wfr_1"] });
  });

  it("a count that changed is shown again, not acted on", async () => {
    let previews = 0;
    const sent = mockProxy((b) => {
      if (b.action === "bulk_preview") { previews += 1; return [200, preview(previews === 1 ? 20 : 18)]; }
      return [409, { error: "The selection changed since it was shown" }];
    });
    await mount(<BulkBar projectId="p" actor="ceo" terms={["batch=b1"]} selected={[]}
                         onClearSelection={() => {}} onDone={() => {}} />);
    await press("dw-bulk-cancel");
    await settle(() => !!by("dw-bulk-go"), "the confirm step");
    await press("dw-bulk-go");
    await settle(() => by("dw-bulk-confirm")?.dataset.count === "18", "the new count");
    expect(by("dw-bulk-notice")?.textContent).toContain("selection changed");
    expect(sent.filter((b) => b.action === "bulk_cancel")).toHaveLength(1);
  });

  it("run again lists every run it could not start, with why, and sends its press key", async () => {
    const sent = mockProxy((b) => b.action === "bulk_preview"
      ? [200, preview(2, { action: "rerun" })]
      : [200, { action: "rerun", started: [], already: [], refused: [
          { id: "wfr_a", reason: "This workflow needs a deployment target." },
          { id: "wfr_b", reason: "Missing: Model." }] }]);
    await mount(<BulkBar projectId="p" actor="ceo" terms={["batch=b1"]} selected={[]}
                         onClearSelection={() => {}} onDone={() => {}} />);
    await press("dw-bulk-rerun");
    await settle(() => !!by("dw-bulk-go"), "the confirm step");
    await press("dw-bulk-go");
    await settle(() => !!by("dw-bulk-result-refused"), "the refused list");
    expect(by("dw-bulk-notice")?.textContent).toBe("Started again 0 runs. 2 refused, each with why below.");
    const items = [...by("dw-bulk-result-refused")!.querySelectorAll("li")].map((li) => li.textContent);
    expect(items).toEqual(["wfr_a This workflow needs a deployment target.", "wfr_b Missing: Model."]);
    expect(typeof sent[1].request_key).toBe("string");
    expect(String(sent[1].request_key).length).toBeGreaterThan(6);
  });

  it("stop and purge look destructive, like Remove this run; run again does not", async () => {
    await mount(<BulkBar projectId="p" actor="ceo" terms={["batch=b1"]} selected={[]}
                         onClearSelection={() => {}} onDone={() => {}} />);
    expect(by("dw-bulk-cancel")?.className).toBe("cap-btn dw-stop");
    expect(by("dw-bulk-purge")?.className).toBe("cap-btn dw-stop");
    expect(by("dw-bulk-rerun")?.className).toBe("cap-btn");
  });

  it("in the org-wide list it says it acts in this project only", async () => {
    await mount(<BulkBar projectId="p" actor="ceo" terms={["batch=b1"]} selected={[]} otherProjects
                         onClearSelection={() => {}} onDone={() => {}} />);
    expect(by("dw-bulk-this-project")?.textContent).toContain("this project only");
  });

  it("each action is gated on its own permission: an operator may stop, not purge", async () => {
    await mount(<BulkBar projectId="p" actor="ceo" terms={["batch=b1"]} selected={[]}
                         onClearSelection={() => {}} onDone={() => {}} />, "operator");
    expect(by("dw-bulk-cancel")?.getAttribute("aria-disabled")).toBeNull();
    expect(by("dw-bulk-purge")?.getAttribute("aria-disabled")).toBe("true");
    expect(by("dw-bulk-purge")?.getAttribute("data-permission")).toBe("workflow_run:delete");
  });
});
