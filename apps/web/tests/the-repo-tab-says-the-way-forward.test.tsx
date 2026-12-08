// @vitest-environment happy-dom
/**
 * THE REPO TAB, from the independent UI walk of 2026-12-07 (GAPS.md, P-2/P-3, R-2, R-3):
 *
 *   refused   a repository BOSS cannot read says why, with a styled Try again (an icon) and the
 *             way to fix it: Settings › Repos on this project, never a bare full-width bar
 *   R-3       the first commit is compared with git's empty tree, so its diff is every file it
 *             added, never "it has no parent to compare with"
 *   R-2       a long commit message is cut inside the blame gutter (its whole text is the tooltip)
 *   R-6       the picked ref rides through Compare and a commit's diff, and </> in a file's
 *             history opens THAT file at the commit
 *   R-8       Commits: find by message
 *   R-9       one repository bound twice is one repository (no picker)
 *   R-10      Compare's base and compare are the bar's ref picker, not native selects
 *   R-11      an empty Tags list says "No tags yet."
 *   R-12      a search hit is marked, and opens the file at its line
 *   R-13      About this file says plainly when there is no summary
 */
import fs from "node:fs";
import path from "node:path";
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { RepoTab } from "../app/projects/repo/repo-tab";
import { EMPTY_TREE, distinctRepos, filterMessages, markHits, readRepoState, repoPatch } from "../app/projects/repo/repo-state";
import { $, $$, click, mountAs, stubFetch, tid, type, unmount, type Call } from "./_helpers/multirepo-fixtures";
import { P, SHA, answer, ctx } from "./_helpers/repo-fixtures";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let calls: Call[] = [];
async function open(search: string, reply: (c: Call) => { status?: number; body: unknown } | undefined, tab = vi.fn()) {
  window.history.replaceState(null, "", `/?project_id=${P}&area=project&tab=repo${search}`);
  calls = stubFetch(reply);
  await mountAs(<RepoTab ctx={{ ...ctx(), tab }} fallback={<p>History</p>} />);
  return tab;
}

beforeEach(() => { try { window.localStorage.clear(); } catch { /* none */ } });
afterEach(() => unmount());

describe("a repository BOSS cannot read (walk P-2, P-3)", () => {
  const refused = (c: Call) => (c.path === `/v1/projects/${P}/repo/refs`
    ? { status: 403, body: { error: "repository_access_refused",
                             message: "BOSS cannot read acme/web with this project's connection: its saved credential could not be read here." } }
    : answer(c));

  it("says why, with a styled Try again and the way to Settings › Repos", async () => {
    const tab = await open("", refused);
    expect(tid("rp-refused")?.textContent).toContain("cannot read acme/web");
    const retry = tid("rp-retry")!;
    expect(retry.className).toContain("lr-btn");
    expect(retry.className).not.toContain("px-btn");
    expect(retry.querySelector("svg")).not.toBeNull();
    expect(retry.getAttribute("title")).toBeTruthy();
    const before = calls.filter((c) => c.path.endsWith("/repo/refs")).length;
    await click(retry);
    expect(calls.filter((c) => c.path.endsWith("/repo/refs")).length).toBe(before + 1);

    const fix = tid("rp-settings-repos")!;
    expect(fix.className).toContain("lr-btn");
    expect(fix.querySelector("svg")).not.toBeNull();
    expect(fix.getAttribute("title")).toBeTruthy();
    await click(fix);
    expect(tab).toHaveBeenCalledWith("settings", { section: "repos" });
  });

  it("an unknown ref is not a connection problem: no Settings link", async () => {
    await open("", (c) => (c.path === `/v1/projects/${P}/repo/refs`
      ? { status: 404, body: { error: "unknown_ref", message: "There is no branch x." } } : answer(c)));
    expect(tid("rp-retry")).not.toBeNull();
    expect(tid("rp-settings-repos")).toBeNull();
  });
});

describe("the first commit shows the files it added (walk R-3)", () => {
  const ROOT = SHA("1");
  const rootAware = (c: Call) => {
    const q = new URLSearchParams(c.search);
    if (c.path === `/v1/projects/${P}/repo/commits` && q.get("limit") === "1" && q.get("ref") === ROOT) {
      return { body: { repository: { id: "rb_1", full_name: "local_p1/gateway" }, stale: false, ref: ROOT, sha: ROOT, path: "", skip: 0,
                       has_more: false, next_skip: null,
                       items: [{ sha: ROOT, short: "1111111", parents: [], author: "Param G", date: "2026-11-01T10:00:00Z", message: "Initial commit (BOSS)" }] } };
    }
    return answer(c);
  };

  it("compares it with the empty tree, says it is the first, and offers no parent", async () => {
    await open(`&rv=compare&sha=${ROOT}`, rootAware);
    const cmp = calls.filter((c) => c.path === `/v1/projects/${P}/repo/compare`);
    expect(cmp.length).toBeGreaterThan(0);
    const q = new URLSearchParams(cmp.at(-1)!.search);
    expect(q.get("base")).toBe(EMPTY_TREE);
    expect(q.get("head")).toBe(ROOT);
    expect(tid("rp-root-commit")?.textContent).toContain("first commit");
    expect(tid("rp-parent")).toBeNull();
    expect(document.body.textContent).not.toContain("no parent to compare with");
    expect($("[data-testid='rp-cmp-sum']")?.textContent).toContain("1 file");
  });
});

describe("a long commit message stays in the blame gutter (walk R-2)", () => {
  it("the gutter has a fixed width and the message ellipsizes, at every width", () => {
    const css = fs.readFileSync(path.join(__dirname, "../app/projects/repo/repo.css"), "utf8");
    expect(css).toMatch(/\.rp-blame-b td\.rp-bl-c \{ overflow: hidden; \}/);
    expect(css).toMatch(/\.rp-bl-who \{ width: calc\(16rem - 16px\); max-width: calc\(16rem - 16px\); overflow: hidden; \}/);
    expect(css).toMatch(/\.rp-bl-who \.lr-link \{[^}]*text-overflow: ellipsis;[^}]*white-space: nowrap;/);
    expect(css).toMatch(/\.rp-bl-who \{ width: calc\(3\.25rem - 16px\)/);
  });
});

const url = () => new URLSearchParams(window.location.search);

describe("the P2s of the walk (R-6, R-8 … R-13)", () => {
  it("R-12: a hit's match is marked and the hit opens the file at its line, marked", async () => {
    await open("&rv=search&q=burst&ref=v0.3.0", answer);
    const hits = $$("[data-testid='rp-search-open']");
    expect(hits.length).toBe(3);
    expect(hits[0].querySelector("mark")?.textContent).toBe("burst");
    await click(hits[0]);
    expect(url().get("path")).toBe("internal/ratelimit/bucket.go");
    expect(url().get("line")).toBe("2");
    expect(url().get("ref")).toBe("v0.3.0");
    expect($("tr#L2")?.getAttribute("data-hit")).toBe("true");
    expect(markHits("a+b a+b", "a+b").filter((p) => p.hit).length).toBe(0);   // a regex: "a+b" matches "ab"…
    expect(markHits("aab", "a+b")).toEqual([{ t: "aab", hit: true }]);
    expect(markHits("x(y", "(").filter((p) => p.hit).map((p) => p.t)).toEqual(["("]);   // not a regex: literal
  });

  it("R-11: an empty Tags list says No tags yet", async () => {
    await open("", (c) => (c.path === `/v1/projects/${P}/repo/refs`
      ? { body: { ...(answer(c)!.body as object), tags: [] } } : answer(c)));
    await click(tid("rp-ref"));
    await click(tid("rp-ref-tags"));
    expect(tid("rp-ref-none")?.textContent).toBe("No tags yet.");
    await type(tid("rp-ref-find"), "zzz");
    expect(tid("rp-ref-none")?.textContent).toBe("Nothing matches.");
  });

  it("R-10: Compare's base and compare are ref pickers with find-as-you-type", async () => {
    await open("&rv=compare&base=main&head=feat/rate-limit-429", answer);
    expect(document.querySelector("select[data-testid^='rp-cmp-']")).toBeNull();
    expect(tid("rp-cmp-base-name")?.textContent).toBe("main");
    await click(tid("rp-cmp-head"));
    await type(tid("rp-ref-find"), "old");
    await click($$("[data-testid='rp-ref-item']")[0]);
    expect(url().get("head")).toBe("fix/old");
    expect(url().get("base")).toBe("main");
  });

  it("R-6: the ref rides into a commit's diff and back to Commits; </> in a file's history keeps the file", async () => {
    await open("&rv=commits&ref=feat/rate-limit-429&path=go.mod", answer);
    await click($$("[data-testid='rp-commit-browse']")[0]);
    expect(url().get("path")).toBe("go.mod");
    expect(url().get("ref")).toBe(SHA("b"));
    unmount();
    await open("&rv=blame&ref=feat/rate-limit-429&path=go.mod", answer);
    await click($("[data-testid='rp-blame-open']"));
    expect(url().get("rv")).toBe("compare");
    expect(url().get("ref")).toBe("feat/rate-limit-429");
    await click(tid("rp-view-commits"));
    expect(url().get("ref")).toBe("feat/rate-limit-429");
    expect(repoPatch({ view: "compare", base: "a", head: "b", ref: "x" }).ref).toBe("x");
  });

  it("R-8: Search messages narrows the commits", async () => {
    await open("&rv=commits", answer);
    expect($$("[data-testid='rp-commit']").length).toBe(2);
    await type(tid("rp-msg-find"), "bucket");
    expect($$("[data-testid='rp-commit']").map((e) => e.textContent)).toEqual([expect.stringContaining("Token bucket per tenant")]);
    expect(filterMessages([{ message: "Fix A" }, { message: "b" }], "fix")).toEqual([{ message: "Fix A" }]);
  });

  it("R-9: one repository bound twice is one choice, so no picker", () => {
    expect(distinctRepos([{ full_name: "local_x/app" }, { full_name: "LOCAL_X/app" }]).length).toBe(1);
    expect(readRepoState("?line=17").line).toBe(17);
    expect(readRepoState("?line=-1").line).toBeNull();
  });

  it("R-13: About this file says plainly when its opening comment has no summary", async () => {
    await open("&path=go.mod", answer);
    expect(tid("rp-about-said")?.textContent).toBe("No summary in its opening comment.");
  });
});

describe("review of #476", () => {
  it("switching repository starts on its default branch: the old repo's ref is dropped", async () => {
    await open("&ref=feat/rate-limit-429&path=go.mod", answer);
    expect(url().get("ref")).toBe("feat/rate-limit-429");
    // The styled picker (re-walk 2, M-13), never a native select.
    await click(tid("rp-repo"));
    await click(document.querySelector<HTMLElement>("[data-testid='rp-repo-item'][data-repo='rb_2']"));
    expect(url().get("repo")).toBe("rb_2");
    expect(url().get("ref")).toBeNull();
    expect(url().get("path")).toBeNull();
  });

  it("a copy read with the build credential says so, quietly, with why in its tooltip (the kind only)", async () => {
    await open("", (c) => (c.path === `/v1/projects/${P}/repo/refs`
      ? { body: { ...(answer(c)!.body as object), credential_kind: "build" } } : answer(c)));
    const note = tid("rp-cred-build")!;
    expect(note.textContent).toBe("read with the build credential");
    expect(note.className).toContain("cs-faint");
    expect(note.getAttribute("title")).toContain("Settings › Repos");
    expect(note.querySelector("svg")).not.toBeNull();
    unmount();
    await open("", answer);
    expect(tid("rp-cred-build")).toBeNull();
  });
});
