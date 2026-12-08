// @vitest-environment happy-dom
/**
 * THE REPO TAB, RE-WALKED (2026-12-08: N-1, N-10/P-9, R-8), each held as a class:
 *
 *   N-1   the Pull requests list and its counts draw from ONE fast read (/repo/pulls answers the
 *         rows); a host's live view of each PR only refines rows, in parallel, as it lands — and
 *         while nothing is known the counts say so, never a wrong 0.
 *   N-10  a BOSS build branch (`boss/code/crun_…`) is never a row's words: the build's title or
 *         "BOSS build branch", with the exact branch in the tooltip (branchWords, one rule).
 *   R-8   a GitHub squash merge's subject names its PR ("… (#12)").
 */
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { RepoTab } from "../app/projects/repo/repo-tab";
import { branchWords, mergePrs, parsePulls, prCounts, prFromMessage, type RepoPr } from "../app/projects/repo/repo-state";
import { $$, click, mountAs, settle, tid, unmount, type Call } from "./_helpers/multirepo-fixtures";
import { P, answer, ctx, refs } from "./_helpers/repo-fixtures";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const BUILD = "boss/code/crun_a4364670aa";
const FORGE = { name: "Forge", role_key: "software_engineer", avatar: { kit: "boss-v1", seed: "y" } };
const RUN = { id: "crun_b", title: "Route new tickets to a queue", status: "completed", href: `/?project_id=${P}&area=project&drawer=build:crun_b` };
const PULLS = {
  repository: "local_p1/gateway",
  items: [
    { source: "github", number: 2, title: "Escalate stale tickets", state: "open", branch: BUILD, base_branch: "main",
      head_sha: null, href: "/changes/github/acme/gateway/2", created_at: "2026-12-06T10:00:00Z", run_id: "crun_w" },
    { source: "github", number: 1, title: "Route new tickets to a queue", state: "merged", branch: "boss/code/crun_a", base_branch: "main",
      head_sha: null, href: "/changes/github/acme/gateway/1", created_at: "2026-12-05T10:00:00Z", run_id: "crun_b" },
  ],
  changes: {},
  prs: { 1: { created_at: "2026-12-05T10:00:00Z", checks: { state: "passing", words: "Checks pass" }, agents: [FORGE], run: RUN },
         2: { created_at: "2026-12-06T10:00:00Z", checks: { state: "running", words: "Checks running" }, agents: [], run: null } },
};

let calls: Call[] = [];
let gates: Record<string, (() => void)[]> = {};
let gated: Set<string> = new Set();
let live: Record<string, unknown> = {};

function stub() {
  calls = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const url = new URL(String(input instanceof Request ? input.url : input), "http://console.test");
    const call = { method: "GET", path: url.pathname, search: url.search, body: undefined };
    calls.push(call);
    const respond = (a: { status?: number; body: unknown } | undefined) =>
      new Response(JSON.stringify((a ?? { status: 404, body: { error: "not_found", message: "Not here" } }).body),
                   { status: a?.status ?? (a ? 200 : 404), headers: { "Content-Type": "application/json" } });
    const base = `/v1/projects/${P}/repo`;
    const route = call.path === `${base}/pulls` ? "pulls" : call.path.includes("/github-changes/") ? "github" : null;
    const body = (): { status?: number; body: unknown } | undefined => {
      if (route === "pulls") return { body: PULLS };
      if (route === "github") return live[call.path] ? { body: live[call.path] } : undefined;
      if (call.path === `${base}/refs`) {
        const r = refs(false);
        return { body: { ...r, branches: [...r.branches, { name: BUILD, sha: "9".repeat(40), date: "2026-12-06T10:00:00Z", message: "Escalate", default: false }] } };
      }
      if (call.path === `${base}/links`) {
        const q = new URLSearchParams(call.search);
        return { body: { repository: "local_p1/gateway", commits: {},
                         branches: Object.fromEntries(q.getAll("branch").filter((b) => b === BUILD)
                           .map((b) => [b, { change: { source: "github", number: 2, state: "open", title: "Escalate stale tickets", href: "/changes/github/acme/gateway/2", pr_url: null },
                                             run: { ...RUN, id: "crun_a4364670aa", title: "Escalate stale tickets" } }])) } };
      }
      if (call.path === `/v1/projects/${P}/local-changes`) return { body: { items: [] } };
      return answer(call);
    };
    if (route && gated.has(route)) {
      await new Promise<void>((resolve) => { (gates[route] ??= []).push(resolve); });
    }
    return respond(body());
  }));
}
const release = async (route: string) => { gated.delete(route); for (const r of gates[route] ?? []) r(); gates[route] = []; await settle(); };

function workCtx() {
  const c = ctx();
  return { ...c, work: { items: [{ links: { pr: { external_url: "https://github.com/acme/gateway/pull/2", number: 2 } } }] } } as unknown as typeof c;
}
async function open(search: string) {
  window.history.replaceState(null, "", `/?project_id=${P}&area=project&tab=knowledge${search}`);
  stub();
  await mountAs(<RepoTab ctx={workCtx()} />);
}
const counts = () => (["open", "merged", "closed"] as const).map((s) => tid(`rp-pulls-${s}`)?.textContent ?? "");

beforeEach(() => {
  gates = {}; gated = new Set(); live = {};
  window.matchMedia = ((q: string) => ({ matches: false, media: q, addEventListener: () => undefined, removeEventListener: () => undefined,
    onchange: null, addListener: () => undefined, removeListener: () => undefined, dispatchEvent: () => false })) as unknown as typeof window.matchMedia;
});
afterEach(async () => {
  // A read left out is answered, so the module's one-request-at-a-time cache forgets it.
  for (const route of Object.keys(gates)) await release(route);
  unmount();
});

describe("N-1: the list draws from one fast read; live views only refine it", () => {
  it("counts say nothing until known, never a wrong 0", async () => {
    gated = new Set(["pulls", "github"]);
    await open("&rv=pulls");
    expect(counts().join(" ")).not.toMatch(/\d/);
    expect(tid("rp-pr")).toBeNull();
    expect(tid("rp-pulls-none")).toBeNull();
    await release("pulls");
    expect(counts()).toEqual(["Open 1", "Merged 1", "Closed 0"]);
  });

  it("rows and counts are drawn while every host read is still out, and those reads run at once", async () => {
    gated = new Set(["github"]);
    await open("&rv=pulls");
    expect(counts()).toEqual(["Open 1", "Merged 1", "Closed 0"]);
    const row = tid("rp-pr")!;
    expect(row.textContent).toContain("Escalate stale tickets");
    expect(row.querySelector("a")?.getAttribute("href")).toBe("/changes/github/acme/gateway/2");
    // The live views were all asked in parallel (the linked PR and the open one are one read).
    const asked = calls.filter((c) => c.path.includes("/github-changes/"));
    expect(asked.map((c) => c.path)).toEqual([`/v1/projects/${P}/github-changes/acme/gateway/2`]);
    expect(tid("rp-pulls-live")).not.toBeNull();
    // A live view that lands refines its row: GitHub says #2 was closed.
    live[`/v1/projects/${P}/github-changes/acme/gateway/2`] = { number: 2, title: "Escalate stale tickets", state: "closed", branch: BUILD, base_branch: "main" };
    await release("github");
    expect(counts()).toEqual(["Open 0", "Merged 1", "Closed 1"]);
    expect(tid("rp-pulls-live")).toBeNull();
  });

  it("a merged PR's facts (checks, agents, build) come with the row", async () => {
    await open("&rv=pulls");
    await click(tid("rp-pulls-merged"));
    const row = tid("rp-pr")!;
    expect(row.querySelector("[data-testid='rp-pr-checks']")?.getAttribute("data-state")).toBe("passing");
    expect(row.querySelector("[data-testid='rp-pr-agents']")?.getAttribute("title")).toBe("Built by Forge");
    expect(row.querySelector("[data-testid='rp-pr-age']")?.getAttribute("title")).toBe("Opened Dec 5, 2026, 10:00 AM UTC"); // words, never ISO (M-10)
  });

  it("the rows merge by where they open; a later read refines but never blanks", () => {
    const row = (x: Partial<RepoPr>): RepoPr => ({ number: 2, title: "#2", state: "open", href: "/changes/github/acme/gateway/2",
                                                   branch: null, base_branch: null, head_sha: null, source: "github", ...x });
    const got = mergePrs([row({ title: "Escalate", branch: BUILD, created_at: "2026-12-06" })],
                         [row({ state: "closed", href: "/changes/github/ACME/gateway/2" })], [null, row({ number: 5, href: "/changes/p1/5", source: "local" })]);
    expect(got.map((p) => [p.number, p.state, p.title, p.branch])).toEqual([[5, "open", "#2", null], [2, "closed", "Escalate", BUILD]]);
    expect(got[1].href).toBe("/changes/github/acme/gateway/2");
    expect(prCounts(got)).toEqual({ open: 1, merged: 0, closed: 1 });
    const parsed = parsePulls({ ...PULLS, items: [...PULLS.items, { number: 9, href: "https://evil.test/x" }, { number: 0, href: "/x" }] });
    expect(parsed.items.map((p) => [p.number, p.source, p.repository])).toEqual([[2, "github", "local_p1/gateway"], [1, "github", "local_p1/gateway"]]);
  });
});

describe("N-10: a build branch is named, never printed raw", () => {
  it("branchWords: the build's title, else 'BOSS build branch'; the exact branch in the tooltip", () => {
    expect(branchWords(BUILD, "Escalate stale tickets")).toEqual({ words: "Build: Escalate stale tickets", tip: `BOSS build branch ${BUILD}`, machine: true });
    expect(branchWords(BUILD).words).toBe("BOSS build branch");
    expect(branchWords("feat/rate-limit-429", "ignored")).toEqual({ words: "feat/rate-limit-429", tip: "feat/rate-limit-429", machine: false });
    expect(branchWords(BUILD, "x".repeat(80)).words.length).toBeLessThanOrEqual(56);
  });

  it("a PR row and a branch row say the words; the raw branch is only in the title", async () => {
    await open("&rv=pulls");
    const br = tid("rp-pr-branch")!;
    expect(br.textContent).toBe("BOSS build branch → main");
    expect(br.getAttribute("title")).toContain(BUILD);
    await click(tid("rp-pulls-merged"));
    expect(tid("rp-pr-branch")!.textContent).toBe("Build: Route new tickets to a queue → main");
    unmount();
    await open("&rv=branches");
    const names = $$("[data-testid='rp-branch-name']");
    const build = names.find((n) => n.getAttribute("title")?.includes(BUILD))!;
    expect(build.textContent).toBe("Build: Escalate stale tickets");
    expect(names.some((n) => n.textContent === "feat/rate-limit-429")).toBe(true);
    expect($$("[data-testid='rp-branches'] .rp-crow").some((r) => r.textContent?.includes("crun_"))).toBe(false);
  });
});

describe("R-8: a squash merge names its PR", () => {
  it("'Subject (#12)' and 'Merge pull request #12' both carry PR #12", () => {
    expect(prFromMessage(P, "acme/gateway", "Route new tickets to a queue (#1)\n\nbody")?.number).toBe(1);
    expect(prFromMessage(P, "acme/gateway", "Merge pull request #12 from acme/x")?.number).toBe(12);
    expect(prFromMessage(P, "acme/gateway", "Fix (#3) in the middle of words")).toBeNull();
  });
});

