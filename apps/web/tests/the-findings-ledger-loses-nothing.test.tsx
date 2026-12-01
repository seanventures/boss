// @vitest-environment happy-dom
/**
 * FINDINGS: NOTHING IS LOST (AA-K, BOSSAPP-1226; wireframe W4, approved 2026-12-01).
 *
 * Every gap and every reviewer finding of the project, deduped, with its ticket, on the project's
 * Findings tab. Every control is pressed here: the status tiles, the four filters, search, a row,
 * Waive with reason (refused without a reason), Reopen, File ticket and "File N open gaps". The
 * writes are the same routes the MCP tools call (one agent path).
 */
import React, { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { FINDING_DETAIL, FINDINGS_PAGE, PROJECT_ID } from "./_helpers/acceptance-fixtures";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn(), refresh: vi.fn() }),
  useSearchParams: () => new URLSearchParams(window.location.search),
}));
const writes = vi.hoisted(() => ({ calls: [] as { path: string; body: Record<string, unknown>; method: string }[] }));
vi.mock("../app/observability/obs-write", () => ({
  obsWrite: async (path: string, body: Record<string, unknown>, _press: unknown, method = "POST") => {
    writes.calls.push({ path, body, method });
    if (path.endsWith("/file-open")) return { ok: true, status: 200, body: { ok: true, filed: 2, mode: "filed" }, error: null };
    if (path.endsWith("/file")) return { ok: true, status: 200, body: { ok: true, mode: "boss_work_items_only", said: "No ticket system connected: tracked as a BOSS work item." }, error: null };
    return { ok: true, status: 200, body: { ok: true }, error: null };
  },
}));
vi.mock("../components/identity/identity-provider", () => {
  const allowed = { allowed: true, reason: "", needsStepUp: false };
  return { useIdentity: () => ({ me: null, check: () => allowed }), useCan: () => allowed,
           IdentityProvider: ({ children }: { children: React.ReactNode }) => children };
});

import { FindingsTab } from "../app/projects/tab-findings";
import { parseFindingBody } from "../lib/acceptance";
import type { PxCtx } from "../app/projects/project-page";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let host: HTMLDivElement;
let root: Root;
const fetched: string[] = [];
let detail: Record<string, unknown> = FINDING_DETAIL;

beforeEach(() => {
  writes.calls.length = 0; fetched.length = 0; detail = FINDING_DETAIL;
  window.history.replaceState(null, "", "/?project_id=proj_gateway&area=project&tab=findings");
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    fetched.push(url);
    if (url.startsWith(`/v1/projects/${PROJECT_ID}/findings`)) return new Response(JSON.stringify(FINDINGS_PAGE), { status: 200 });
    if (url.startsWith("/v1/findings/")) return new Response(JSON.stringify(detail), { status: 200 });
    return new Response("{}", { status: 404 });
  }));
});
afterEach(() => { act(() => root.unmount()); host.remove(); vi.unstubAllGlobals(); });

const ctx = { projectId: PROJECT_ID, actor: "usr_1", orgId: null } as unknown as PxCtx;
const flush = async (ms = 0) => { await act(async () => { await new Promise((r) => setTimeout(r, ms)); }); };
const q = (id: string) => host.querySelector<HTMLElement>(`[data-testid="${id}"]`);
const all = (id: string) => [...host.querySelectorAll<HTMLElement>(`[data-testid="${id}"]`)];
const click = async (el: Element | null) => { expect(el).toBeTruthy(); await act(async () => { (el as HTMLElement).click(); }); await flush(); };
const choose = async (id: string, value: string) => {
  const sel = q(id) as HTMLSelectElement;
  await act(async () => { sel.value = value; sel.dispatchEvent(new Event("change", { bubbles: true })); });
  await flush();
};
const last = () => fetched.filter((u) => u.includes("/findings?") || u.endsWith("/findings")).at(-1) ?? "";
const mount = async () => { await act(async () => { root.render(<FindingsTab ctx={ctx} />); }); await flush(); };

describe("the ledger", () => {
  it("counts by status and lists every live row, most severe first, with who found it and its ticket", async () => {
    await mount();
    expect(last()).toContain("status=live");
    expect(last()).toContain("severity=minor");
    expect(q("acc-tile-open")!.textContent).toContain("11");
    expect(q("acc-tile-in_followup")!.textContent).toContain("6");
    expect(q("acc-tile-fixed")!.textContent).toContain("23");
    expect(q("acc-tile-waived")!.textContent).toContain("2");
    const rows = all("acc-row");
    expect(rows.map((r) => r.dataset.key)).toEqual(["F-3", "F-7", "F-9"]);
    expect(rows[0].textContent).toContain("GW-31");
    expect(rows[0].textContent).toContain("In follow-up");
    expect(rows[0].querySelector("[aria-label=Acceptance]")).toBeTruthy();
    expect(q("acc-file-open")!.textContent).toContain("File 2 open gaps");
  });

  it("filters by tile, pull request, status, finder, severity and search", async () => {
    await mount();
    await click(q("acc-tile-open"));
    expect(last()).toContain("status=open");
    expect(q("acc-tile-open")!.getAttribute("aria-pressed")).toBe("true");
    await click(q("acc-tile-open"));
    expect(last()).toContain("status=live");
    await choose("acc-filter-pr", "https://github.com/example/gateway/pull/1");
    expect(decodeURIComponent(last())).toContain("pr=https://github.com/example/gateway/pull/1");
    expect(window.location.search).toContain("fpr=");
    await choose("acc-filter-status", "fixed");
    expect(last()).toContain("status=fixed");
    await choose("acc-filter-finder", "review_code");
    expect(last()).toContain("finder=review_code");
    await choose("acc-filter-severity", "major");
    expect(last()).toContain("severity=major");
    const input = q("acc-search") as HTMLInputElement;
    await act(async () => {
      const set = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!;
      set.call(input, "readyz");
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await flush(350);
    expect(last()).toContain("q=readyz");
  });

  it("files every open gap without a ticket", async () => {
    await mount();
    await click(q("acc-file-open"));
    expect(writes.calls[0]).toMatchObject({ path: `/v1/projects/${PROJECT_ID}/findings/file-open`, method: "POST" });
    expect(q("acc-file-open-said")!.textContent).toContain("2 tickets filed");
  });
});

describe("a row's words", () => {
  it("reads the engine's body under plain labels, never its caps", () => {
    const b = parseFindingBody("THE REQUIREMENT (word for word): make run-staging boots it\n\nWHAT IS WRONG: E4 exit 2\n"
      + "ALSO REPORTED (acceptance_step, MAJOR) Makefile: THE REQUIREMENT (word for word): compose files WHAT IS WRONG: none");
    expect(b.requirement).toBe("make run-staging boots it");
    expect(b.wrong).toBe("E4 exit 2");
    expect(b.also).toEqual([{ by: "Acceptance · major · Makefile", text: "compose files" }]);
    expect(parseFindingBody("plain words").text).toBe("plain words");
  });
});

describe("a row's life and what a person can do with it", () => {
  it("opens the row's life; waive needs a reason, and is sent with it", async () => {
    await mount();
    await click(all("acc-row")[1]);
    expect(fetched).toContain("/v1/findings/fnd_7");
    expect(window.location.search).toContain("finding=fnd_7");
    expect(q("acc-finding-panel")!.textContent).toContain("F-7 · life of a finding");
    expect(["found", "merged", "filed", "followup", "fixed"].every((k) => q(`acc-life-${k}`))).toBe(true);
    await click(q("acc-waive"));
    expect((q("acc-waive-submit") as HTMLButtonElement).disabled).toBe(true);
    await click(q("acc-waive-kind-wontfix"));
    const ta = q("acc-waive-reason") as HTMLTextAreaElement;
    await act(async () => {
      const set = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!;
      set.call(ta, "Not a problem behind the staging proxy");
      ta.dispatchEvent(new Event("input", { bubbles: true }));
    });
    expect((q("acc-waive-submit") as HTMLButtonElement).disabled).toBe(false);
    await click(q("acc-waive-submit"));
    expect(writes.calls[0]).toEqual({ path: "/v1/findings/fnd_7", method: "PATCH",
      body: { status: "wont_fix", reason: "Not a problem behind the staging proxy" } });
    expect(q("acc-finding-said")!.textContent).toContain("won't fix");
  });

  it("cancels a waiver, files a ticket, and closes the panel", async () => {
    await mount();
    await click(all("acc-row")[1]);
    await click(q("acc-waive"));
    await click(q("acc-waive-cancel"));
    expect(q("acc-waive-form")).toBeNull();
    await click(q("acc-file"));
    expect(writes.calls[0]).toMatchObject({ path: "/v1/findings/fnd_7/file", method: "POST" });
    expect(q("acc-finding-said")!.textContent).toContain("BOSS work item");
    await click(q("acc-finding-close"));
    expect(q("acc-finding-panel")).toBeNull();
  });

  it("a waived row can be reopened; a filed row opens its ticket and its follow-up", async () => {
    detail = { ...FINDING_DETAIL, finding: { ...FINDING_DETAIL.finding, status: "waived", waived_by: "usr_1", waive_reason: "later" } };
    await mount();
    await click(all("acc-row")[1]);
    expect(q("acc-waive")).toBeNull();
    expect(q("acc-finding-waived")!.textContent).toContain("later");
    await click(q("acc-reopen"));
    expect(writes.calls[0]).toMatchObject({ path: "/v1/findings/fnd_7", method: "PATCH", body: { status: "open" } });
    detail = { ...FINDING_DETAIL, finding: { ...FINDINGS_PAGE.items[0] } };
    await click(all("acc-row")[0]);
    expect(q("acc-open-ticket")!.getAttribute("href")).toBe("https://tracker.example/GW-31");
    expect(q("acc-open-followup")!.getAttribute("href")).toContain("crun_9a1b2c3d");
  });
});
