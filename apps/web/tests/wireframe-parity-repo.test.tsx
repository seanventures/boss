// @vitest-environment happy-dom
/**
 * WIREFRAME PARITY, THE REPO TAB (audit 2026-12-08, release 1.4.0), pressed against the /repo routes:
 *
 *   P1-5  Compare with no PR: "Open a PR" (repository:push) POSTs …/repo/pulls with base and head,
 *         then its review is one press away; a viewer is held; a tag or a commit is no PR head
 *   P1-7  Blame ↺ opens the file BEFORE that commit: blame at its parent, at the file's path there
 *   P2    Older, This app / Whole repo and the PR state filters carry an icon and a tooltip
 */
import React from "react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";

import { RepoTab } from "../app/projects/repo/repo-tab";
import { $$, click, mountAs, stubFetch, tid, unmount, type Call } from "./_helpers/multirepo-fixtures";
import { FEAT, OLD, P, SHA, answer, ctx } from "./_helpers/repo-fixtures";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let calls: Call[] = [];
let moved = false;
const base = `/v1/projects/${P}/repo`;
const url = () => new URLSearchParams(window.location.search);
async function open(search: string, role: "owner" | "operator" | "viewer" = "owner", opts: { scoped?: boolean } = {}) {
  window.history.replaceState(null, "", `/?project_id=${P}&area=project&tab=repo${search}`);
  calls = stubFetch((c) => {
    if (c.method === "POST" && c.path === `${base}/pulls`) {
      const b = c.body as { base: string; head: string };
      return { body: { source: "local", number: 9, url: "http://boss-local/local_p1/gateway/changes/9", href: `/changes/${P}/9`, base: b.base, head: b.head } };
    }
    const cmp = compareOf(c);
    if (cmp) return cmp;
    if (c.path === `${base}/blame`) {
      const got = answer(c) as { body: { commits: Record<string, Record<string, unknown>> } };
      // The engine's `previous` (git blame --porcelain): b's parent, and the file's path there
      // (`moved`: the file had another name before b, and blame follows it there).
      got.body.commits[SHA("b")] = { ...got.body.commits[SHA("b")], previous_sha: SHA("5"),
                                     previous_path: moved ? "internal/ratelimit/old_bucket.go" : "internal/ratelimit/bucket.go" };
      got.body.commits[SHA("d")] = { ...got.body.commits[SHA("d")], previous_sha: null, previous_path: null };
      return got;
    }
    return answer(c, opts);
  });
  await mountAs(<RepoTab ctx={ctx()} fallback={<p>History</p>} />, role);
}
/** Only the open change's own branch (FEAT) has its head: anything else compared has none. */
function compareOf(c: Call) {
  // The PR list answered (Open a PR is offered only then): BOSS records no PR for these heads.
  if (c.method === "GET" && c.path === `${base}/pulls`) return { body: { repository: "local_p1/gateway", items: [], changes: {}, prs: {} } };
  if (c.path !== `${base}/compare` || new URLSearchParams(c.search).get("head") === FEAT.name) return undefined;
  const got = answer(c) as { body: Record<string, unknown> };
  return { body: { ...got.body, head_sha: OLD.sha } };
}
const pullPosts = () => calls.filter((c) => c.method === "POST" && c.path === `${base}/pulls`);

beforeEach(() => { try { window.localStorage.clear(); } catch { /* none */ } });
afterEach(() => unmount());

describe("P1-5 Compare with no PR: Open a PR", () => {
  it("opens one from the compared branch into the base, then offers its review", async () => {
    await open(`&rv=compare&base=main&head=${encodeURIComponent(OLD.name)}`, "operator");
    expect(tid("rp-review-pr")).toBeNull();
    const btn = tid("rp-open-pr")!;
    expect(btn.getAttribute("data-permission")).toBe("repository:push");
    expect(btn.querySelector("svg")).not.toBeNull();
    expect(btn.title).toContain(`from ${OLD.name} into main`);
    await click(btn);
    expect(pullPosts()).toHaveLength(1);
    expect(pullPosts()[0].body).toEqual({ base: "main", head: OLD.name });
    const review = tid("rp-opened-pr")!;
    expect(review.textContent).toContain("Review PR #9");
    expect(review.getAttribute("href")).toBe(`/changes/${P}/9`);
    expect(tid("rp-open-pr")).toBeNull();
  });

  it("an open PR for the compare is still Review PR #n (no second PR)", async () => {
    await open(`&rv=compare&base=main&head=${encodeURIComponent(FEAT.name)}`);
    expect(tid("rp-review-pr")).not.toBeNull();
    expect(tid("rp-open-pr")).toBeNull();
  });

  it("is held for a viewer and sends nothing", async () => {
    await open(`&rv=compare&base=main&head=${encodeURIComponent(OLD.name)}`, "viewer");
    const btn = tid("rp-open-pr")!;
    expect(btn.getAttribute("aria-disabled")).toBe("true");
    await click(btn);
    expect(pullPosts()).toEqual([]);
  });

  it("a tag is never a PR's head: it says so instead of offering one", async () => {
    await open("&rv=compare&base=main&head=v0.3.0");
    expect(tid("rp-open-pr")).toBeNull();
    expect(tid("rp-no-pr")).not.toBeNull();
  });

  it("the host's refusal is said in its words", async () => {
    window.history.replaceState(null, "", `/?project_id=${P}&area=project&tab=repo&rv=compare&base=main&head=${encodeURIComponent(OLD.name)}`);
    calls = stubFetch((c) => (c.method === "POST" && c.path === `${base}/pulls`
      ? { status: 422, body: { error: "pull_refused", message: "There is no branch fix/old to propose." } } : compareOf(c) ?? answer(c)));
    await mountAs(<RepoTab ctx={ctx()} fallback={<p>History</p>} />, "owner");
    await click(tid("rp-open-pr"));
    expect(tid("rp-open-pr-error")!.textContent).toBe("There is no branch fix/old to propose.");
    expect(tid("rp-opened-pr")).toBeNull();
  });
});

describe("P1-5 (#503 review): never offered blind, never a refresh", () => {
  it("is not offered until the PR list has answered; a failed list offers nothing", async () => {
    window.history.replaceState(null, "", `/?project_id=${P}&area=project&tab=repo&rv=compare&base=main&head=${encodeURIComponent(OLD.name)}`);
    calls = stubFetch((c) => (c.path === `${base}/pulls` && c.method === "GET" ? { status: 503, body: { error: "down", message: "down" } }
      : compareOf(c) ?? answer(c)));
    await mountAs(<RepoTab ctx={ctx()} fallback={<p>History</p>} />, "owner");
    expect(tid("rp-open-pr")).toBeNull();
    expect(tid("rp-pr-checking")).not.toBeNull();
    expect(pullPosts()).toEqual([]);
  });

  it("an open PR for this branch into another base is linked, not replaced", async () => {
    window.history.replaceState(null, "", `/?project_id=${P}&area=project&tab=repo&rv=compare&base=main&head=${encodeURIComponent(OLD.name)}`);
    calls = stubFetch((c) => (c.method === "POST" && c.path === `${base}/pulls`
      ? { status: 409, body: { error: "pull_open_elsewhere", number: 4, href: `/changes/${P}/4`, message: "fix/old already has an open PR #4 into develop." } }
      : compareOf(c) ?? answer(c)));
    await mountAs(<RepoTab ctx={ctx()} fallback={<p>History</p>} />, "owner");
    await click(tid("rp-open-pr"));
    expect(tid("rp-open-pr-error")!.textContent).toContain("open PR #4 into develop");
    expect(tid("rp-open-pr-elsewhere")!.getAttribute("href")).toBe(`/changes/${P}/4`);
    expect(tid("rp-opened-pr")).toBeNull();
  });
});

describe("P1-7 Blame ↺: the file before that commit", () => {
  it("opens blame at the commit's parent, at the file's path there; the first commit has none", async () => {
    await open("&rv=blame&path=internal/ratelimit/bucket.go");
    const before = $$("[data-testid='rp-blame-at']");
    expect(before).toHaveLength(1);   // b has a parent; d (no previous) has no "before"
    expect(before[0].title).toContain("before this commit");
    expect(before[0].title).not.toContain("Blame at this commit");
    await click(before[0]);
    expect(url().get("ref")).toBe(SHA("5"));
    expect(url().get("path")).toBe("internal/ratelimit/bucket.go");
    expect(url().get("rv")).toBe("blame");
    const read = calls.filter((c) => c.path === `${base}/blame`).at(-1)!;
    expect(new URLSearchParams(read.search).get("ref")).toBe(SHA("5"));
    expect(new URLSearchParams(read.search).get("path")).toBe("internal/ratelimit/bucket.go");
  });

  it("a renamed file opens at its old name in the parent", async () => {
    moved = true;
    try {
      await open("&rv=blame&path=internal/ratelimit/bucket.go");
      await click($$("[data-testid='rp-blame-at']")[0]);
      expect(url().get("ref")).toBe(SHA("5"));
      expect(url().get("path")).toBe("internal/ratelimit/old_bucket.go");
    } finally { moved = false; }
  });
});

describe("P2 every Repo action has an icon and a tooltip", () => {
  it("Older, This app / Whole repo", async () => {
    await open("&rv=commits", "owner", { scoped: true });
    const older = tid("rp-older")!;
    expect(older.title).toContain("older commits");
    expect(older.querySelector("svg")).not.toBeNull();
    for (const id of ["rp-scope-app", "rp-scope-repo"]) {
      expect(tid(id)!.title).toMatch(/\S/);
      expect(tid(id)!.querySelector("svg")).not.toBeNull();
    }
  });

  it("the pull request state filters", async () => {
    await open("&rv=pulls");
    for (const s of ["open", "merged", "closed"]) {
      const b = tid(`rp-pulls-${s}`)!;
      expect(b.title).toMatch(/\S/);
      expect(b.querySelector("svg")).not.toBeNull();
    }
  });
});
