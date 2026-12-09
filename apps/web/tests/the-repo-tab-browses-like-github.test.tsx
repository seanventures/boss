// @vitest-environment happy-dom
/**
 * THE REPO TAB (BOSSAPP-1577, T14; wireframes W3a-W3d). The operator: "commits, history, blame
 * kind of experience in BOSS too … more or less github or bitbucket kind of experience".
 *
 * Click by click, per view, against the T13 routes (/v1/projects/{p}/repo/*):
 *   Code     the tree, the README, the latest commit; a file's link holds repo, ref and path
 *   picker   branches and tags, find-as-you-type; the ref rides in the link
 *   Blame    lines grouped by commit; a commit opens its diff
 *   Commits  a file's history (removable chip), paged; sha → its diff
 *   Compare  default branch ↔ newest branch; files + diff; Review PR #n when one covers it
 *   G4       one commit (?sha=) compares against its parent
 *   multi    the repository picker names the repo in every read
 *   switch   repo browsing off → the old History list
 * and the acceptance: files, a commit, blame and a diff are each ≤ 2 clicks from the project
 * (the tab is the first).
 */
import React from "react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";

import { RepoTab } from "../app/projects/repo/repo-tab";
import {
  ageBucket, byDay, changeLabel, defaultCompare, headerComment, mergeCommits, prForCompare, prFromMessage, readRepoState, readmeOf,
  relatedTests, repoCommitHref, repoHref, repoPatch, repoTabKey,
} from "../app/projects/repo/repo-state";
import { act } from "react";
import { $, $$, click, mountAs, settle, stubFetch, tid, type, unmount, type Call } from "./_helpers/multirepo-fixtures";
import { FEAT, MAIN, P, SHA, answer, ctx, refs } from "./_helpers/repo-fixtures";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let calls: Call[] = [];
async function open(search: string, opts: { off?: boolean; prOpen?: boolean; scoped?: boolean } = {}) {
  window.history.replaceState(null, "", `/?project_id=${P}&area=project&tab=knowledge${search}`);
  calls = stubFetch((c) => answer(c, opts));
  await mountAs(<RepoTab ctx={ctx()} fallback={<p data-testid="old-history">History</p>} />);
}
const url = () => new URLSearchParams(window.location.search);
const reads = (route: string) => calls.filter((c) => c.path === `/v1/projects/${P}/repo/${route}`);

beforeEach(() => { try { window.localStorage.clear(); } catch { /* none */ } });
afterEach(() => unmount());

describe("Code: files at any branch or tag (W3a)", () => {
  it("opens on the tree, the README and the latest commit, and a file's link holds its path", async () => {
    await open("");
    expect($$("[data-testid='rp-tree-file']").map((e) => e.dataset.path)).toContain("README.md");
    expect(reads("tree")[0].search).toContain("recursive=true");
    expect(tid("rp-file")?.dataset.path).toBe("README.md");
    expect(tid("rp-latest")?.textContent).toContain("Return 429 on the 11th request");
    await click($("[data-testid='gr-tree-dir'][data-path='internal']") ?? $("[data-testid='gr-tree-dir']"));
    await click($("[data-testid='rp-tree-file'][data-path='internal/ratelimit/bucket.go']"));
    expect(url().get("path")).toBe("internal/ratelimit/bucket.go");
    expect(tid("rp-file")?.dataset.path).toBe("internal/ratelimit/bucket.go");
    expect(tid("rp-file-body")?.textContent).toContain("package ratelimit");
    expect(tid("rp-file-meta")?.textContent).toContain("2 lines");
  });

  it("a shared link restores the file (reload)", async () => {
    await open("&path=go.mod");
    expect(tid("rp-file")?.dataset.path).toBe("go.mod");
    expect(reads("file").at(-1)!.search).toContain("path=go.mod");
  });

  it("Go to file: type, Enter, the file opens", async () => {
    await open("");
    const input = tid("rp-goto") as HTMLInputElement;
    await type(input, "bucket_t");
    await click($("[data-testid='gr-goto-hit']"));
    expect(url().get("path")).toBe("internal/ratelimit/bucket_test.go");
  });

  it("Search code: lines grouped by file, and a file opens at the ref", async () => {
    await open("&ref=v0.3.0");
    const box = tid("rp-search") as HTMLInputElement;
    await type(box, "burst");
    await act(async () => { box.form!.requestSubmit(); });
    await settle();
    expect(url().get("rv")).toBe("search");
    expect(url().get("q")).toBe("burst");
    expect(reads("search").at(-1)!.search).toContain("ref=v0.3.0");
    expect($$("[data-testid='rp-search-hit']").length).toBe(3);
    expect($$("[data-testid='rp-search-file']").map((e) => e.textContent)).toEqual(["internal/ratelimit/bucket.go", "README.md"]);
    await click($("[data-testid='rp-search-file']"));
    expect(url().get("path")).toBe("internal/ratelimit/bucket.go");
    expect(url().get("ref")).toBe("v0.3.0");
  });

  it("T jumps to Go to file, but not while typing", async () => {
    await open("");
    await act(async () => { window.dispatchEvent(new KeyboardEvent("keydown", { key: "t", bubbles: true })); });
    expect(document.activeElement).toBe(tid("rp-goto"));
  });

  it("the picker switches to a tag, and the ref rides in the link", async () => {
    await open("");
    await click(tid("rp-ref"));
    expect($$("[data-testid='rp-ref-item']").length).toBe(3);
    await type(tid("rp-ref-find"), "rate");
    expect($$("[data-testid='rp-ref-item']").map((e) => e.textContent)).toEqual([expect.stringContaining("feat/rate-limit-429")]);
    await type(tid("rp-ref-find"), "");
    await click(tid("rp-ref-tags"));
    await click($("[data-testid='rp-ref-item']"));
    expect(url().get("ref")).toBe("v0.3.0");
    expect(tid("rp-ref-name")?.textContent).toBe("v0.3.0");
    expect(reads("tree").at(-1)!.search).toContain("ref=v0.3.0");
  });
});

describe("Blame (W3b)", () => {
  it("groups lines by commit, and a commit opens its diff", async () => {
    await open("&path=internal/ratelimit/bucket.go");
    await click(tid("rp-mode-blame"));
    expect(url().get("rv")).toBe("blame");
    expect(tid("rp-blame")).not.toBeNull();
    expect($$("[data-testid='rp-blame-commit']").length).toBe(2);
    expect($$(".rp-bl").map((r) => r.dataset.age)).toEqual(["0", "0", "4"]);
    await click($("[data-testid='rp-blame-open']"));
    expect(url().get("rv")).toBe("compare");
    expect(url().get("sha")).toBe(SHA("b"));
  });
});

describe("Commits and a file's history (W3c)", () => {
  it("History filters to the file with a removable chip, pages Older, and a sha opens its diff", async () => {
    await open("&path=internal/ratelimit/bucket.go");
    await click(tid("rp-file-history"));
    expect(url().get("rv")).toBe("commits");
    expect(tid("rp-path-chip")?.textContent).toContain("bucket.go");
    expect(reads("commits").at(-1)!.search).toContain("path=internal%2Fratelimit%2Fbucket.go");
    expect($$("[data-testid='rp-commit']").length).toBe(2);
    expect($$(".rp-day").length).toBe(2);
    await click(tid("rp-older"));
    expect($$("[data-testid='rp-commit']").length).toBe(3);
    await click(tid("rp-author"));
    await click(document.querySelector<HTMLElement>("[data-testid='rp-author-item'][data-value='builder']"));
    expect($$("[data-testid='rp-commit']").length).toBe(1);
    await click(tid("rp-path-clear"));
    expect(url().get("path")).toBeNull();
    await click($("[data-testid='rp-commit-sha']"));
    expect(url().get("rv")).toBe("compare");
  });
});

describe("Compare (W3d) and links to PR review", () => {
  it("opens on the default branch against the newest branch, shows files and the diff, and Review PR #3", async () => {
    await open("");
    await click(tid("rp-view-compare"));
    expect(url().get("base")).toBe("main");
    expect(url().get("head")).toBe(FEAT.name);
    expect(tid("rp-cmp-sum")?.textContent).toContain("3 ahead");
    expect(tid("change-set-diff")?.textContent).toContain("var limit = 10");
    expect((tid("rp-review-pr") as HTMLAnchorElement).getAttribute("href")).toBe(`/changes/${P}/3`);
  });

  it("without an open PR it says so, and picking refs rewrites the link", async () => {
    await open("&rv=compare&base=main&head=feat/rate-limit-429", { prOpen: false });
    expect(tid("rp-review-pr")).toBeNull();
    // This fixture never answers the PR list, so nothing is offered blind (#503 review); a
    // branch with no open PR offers Open a PR once it has (wireframe-parity-repo.test).
    expect(tid("rp-open-pr")).toBeNull();
    expect(tid("rp-pr-checking")).not.toBeNull();
    await click(tid("rp-cmp-head"));
    await click($$("[data-testid='rp-ref-item']").find((e) => e.textContent?.includes("fix/old")) ?? null);
    expect(url().get("head")).toBe("fix/old");
    await click(tid("rp-cmp-swap"));
    expect(url().get("base")).toBe("fix/old");
  });

  it("G4: one commit compares against its parent", async () => {
    await open(`&rv=compare&sha=${SHA("b")}`);
    const parentRead = reads("commits").find((c) => c.search.includes(`ref=${SHA("b")}`) && c.search.includes("limit=1"));
    expect(parentRead).toBeTruthy();
    const cmp = reads("compare").at(-1)!;
    expect(new URLSearchParams(cmp.search).get("base")).toBe(SHA("5"));
    expect(new URLSearchParams(cmp.search).get("head")).toBe(SHA("b"));
    expect(tid("rp-onecommit")?.textContent).toContain(SHA("b").slice(0, 7));
  });
});

describe("Branches and Pull requests", () => {
  it("branches open Compare; pull requests link to the change page", async () => {
    await open("");
    await click(tid("rp-view-branches"));
    expect($$("[data-testid='rp-branch']").length).toBe(3);
    await click($("[data-testid='rp-branch-compare']"));
    expect(url().get("rv")).toBe("compare");
    await click(tid("rp-view-pulls"));
    expect((tid("rp-pr-review") as HTMLAnchorElement).getAttribute("href")).toBe(`/changes/${P}/3`);
  });
});

describe("multi-repo and the switch", () => {
  it("the repository picker names the repo in every read and in the link", async () => {
    await open("");
    // The styled picker (re-walk 2, M-13), never a native select.
    await click(tid("rp-repo"));
    await click(document.querySelector<HTMLElement>("[data-testid='rp-repo-item'][data-repo='rb_2']"));
    expect(url().get("repo")).toBe("rb_2");
    expect(reads("refs").at(-1)!.search).toContain("repo=rb_2");
    expect(reads("tree").at(-1)!.search).toContain("repo=rb_2");
  });

  it("repo browsing turned off shows the old History list", async () => {
    await open("", { off: true });
    expect(tid("old-history")).not.toBeNull();
    expect(tid("rp")).toBeNull();
  });
});

describe("acceptance: each job ≤ 2 clicks from the project (the tab is click 1)", () => {
  it("files 1 · a commit 2 · blame 2 · a diff between two refs 2", async () => {
    await open("");                                       // click 1: the tab
    expect($$("[data-testid='rp-tree-file']").length).toBeGreaterThan(0);          // files: 1
    await click(tid("rp-latest-sha"));                    // click 2
    expect(url().get("sha")).toBe(SHA("b"));              // a commit: 2
    unmount();
    await open("");
    await click(tid("rp-mode-blame"));                    // click 2
    expect(tid("rp-blame-body")).not.toBeNull();          // blame (README): 2
    unmount();
    await open("");
    await type(tid("rp-goto"), "bucket.go");              // typing is not a click
    await click($("[data-testid='rp-goto-blame']"));      // click 2
    expect(tid("rp-blame")?.dataset.path).toBe("internal/ratelimit/bucket.go");   // blame for any file: 2
    unmount();
    await open("");
    await click(tid("rp-view-compare"));                  // click 2
    expect(tid("change-set-diff")?.textContent).toContain("var burst = 10");      // a diff: 2
  });
});

describe("the wireframe's whole bar and file panel (W3a, W3c)", () => {
  it("About this file: what it says, where it changed, the open PR that changes it, its tests", async () => {
    await open("&path=internal/ratelimit/bucket.go");
    const about = tid("rp-about")!;
    expect(tid("rp-about-said")?.textContent).toBe("Token bucket per tenant and route. The 11th request gets 429.");
    expect($$("[data-testid='rp-about-commit']").length).toBe(2);
    expect((tid("rp-about-pr") as HTMLAnchorElement).getAttribute("href")).toBe(`/changes/${P}/3`);
    expect($$("[data-testid='rp-about-test']").map((e) => e.textContent)).toEqual(["bucket_test.go"]);
    expect(reads("file").filter((c) => c.search.includes("bucket.go")).length).toBe(1);   // one read for the pane and the panel
    await click(tid("rp-about-test"));
    expect(url().get("path")).toBe("internal/ratelimit/bucket_test.go");
    expect(about).toBeTruthy();
  });

  it("Clone shows the URL and the command, each copyable", async () => {
    await open("");
    await click(tid("rp-clone"));
    expect(tid("rp-clone-url")?.textContent).toBe("http://console.test/git/p1.git");
    expect(tid("rp-clone-cmd")?.textContent).toBe("git clone http://console.test/git/p1.git --branch main");
    expect(tid("rp-clone-copy")).not.toBeNull();
  });

  it("commit rows carry their change and build; a merge names its PR", async () => {
    await open("&rv=commits", { scoped: true });
    const first = $("[data-testid='rp-commit']")!;
    expect(first.querySelector("[data-testid='rp-chip-change']")?.getAttribute("href")).toBe(`/changes/${P}/3`);
    expect(first.querySelector("[data-testid='rp-chip-run']")?.getAttribute("href")).toContain("drawer=build%3Acrun_7a1e");
    const merge = $$("[data-testid='rp-commit']").find((r) => r.textContent?.includes("Merge pull request #12"))!;
    expect(merge.querySelector("[data-testid='rp-chip-change']")?.textContent).toBe("PR #12");
    expect(merge.querySelector("[data-testid='rp-chip-change']")?.getAttribute("href")).toBe(`/changes/${P}/12?repo=local_p1%2Fgateway`);
  });

  it("This app · Whole repo: the app's own folders by default, the whole repo on a click", async () => {
    await open("&rv=commits", { scoped: true });
    const asked = reads("commits").map((c) => new URLSearchParams(c.search).get("path"));
    expect(asked).toEqual(expect.arrayContaining(["internal", "cmd"]));
    expect(tid("rp-scope-app")?.getAttribute("aria-checked")).toBe("true");
    expect(tid("rp-scope-roots")?.textContent).toBe("internal/, cmd/");
    const before = reads("commits").length;
    await click(tid("rp-scope-repo"));
    expect(url().get("rscope")).toBe("repo");
    expect(reads("commits").slice(before).map((c) => new URLSearchParams(c.search).get("path"))).toEqual([null]);   // no path: the whole repository
    expect(tid("rp-scope-repo")?.getAttribute("aria-checked")).toBe("true");
  });

  it("a project that is the whole repository shows no scope switch", async () => {
    await open("&rv=commits");
    expect(tid("rp-scope-app")).toBeNull();
  });

  it("the branch picker and Branches say what made each branch", async () => {
    await open("");
    await click(tid("rp-ref"));
    const row = $$("[data-testid='rp-ref-item']").find((r) => r.textContent?.includes(FEAT.name))!;
    expect(row.querySelector("[data-testid='rp-chip-change']")?.textContent).toBe("Change #3");
    expect(row.querySelector("[data-testid='rp-chip-run']")).not.toBeNull();
    await click(tid("rp-view-branches"));
    const b = $$("[data-testid='rp-branch']").find((r) => r.textContent?.includes(FEAT.name))!;
    expect(b.querySelector("a[data-testid='rp-chip-change']")?.getAttribute("href")).toBe(`/changes/${P}/3`);
  });

  it("Blame for any file: beside its row in the tree, or beside it in Go to file", async () => {
    await open("");
    await click($("[data-testid='rp-tree-blame']"));
    expect(url().get("rv")).toBe("blame");
    expect(tid("rp-blame-body")).not.toBeNull();
    unmount();
    await open("");
    await type(tid("rp-goto"), "bucket_t");
    await click($("[data-testid='rp-goto-blame']"));
    expect(url().get("rv")).toBe("blame");
    expect(url().get("path")).toBe("internal/ratelimit/bucket_test.go");
  });
});

describe("the link rules (repo-state)", () => {
  it("reads and writes every view's link, dropping what the view does not use", () => {
    expect(readRepoState("?rv=blame&ref=v1&path=/a/b.go/").path).toBe("a/b.go");
    expect(readRepoState("?rv=nope").view).toBe("code");
    // The ref rides through Compare (walk R-6: Commits after a compare stays on the picked branch).
    // One commit's diff keeps the file it came from (</> there opens that file, walk R-6); two refs drop it.
    expect(repoPatch({ view: "compare", sha: "abc1234", path: "x", ref: "feat" })).toMatchObject({ rv: "compare", sha: "abc1234", path: "x", ref: "feat", base: null });
    expect(repoPatch({ view: "compare", base: "main", head: "feat", path: "x" })).toMatchObject({ rv: "compare", path: null, base: "main", head: "feat" });
    expect(repoHref(P, { view: "blame", ref: "main", path: "a.go" })).toBe(`/?project_id=${P}&area=project&tab=${repoTabKey()}&rv=blame&ref=main&path=a.go`);
    expect(repoCommitHref(P, "abc1234", "rb_2")).toContain("rv=compare");
    expect(repoCommitHref(P, "abc1234", "rb_2")).toContain("sha=abc1234");
  });

  it("a file's own words, its tests, merged folders and PR words", () => {
    expect(headerComment('"""Reads the tenants.\n\nOne per file."""\nimport os')).toBe("Reads the tenants. One per file.");
    expect(headerComment("/**\n * The bucket.\n */\nexport const x = 1;")).toBe("The bucket.");
    expect(headerComment("package main\n\n// Main runs it.\nfunc main() {}")).toBe("Main runs it.");
    expect(headerComment("const x = 1;")).toBeNull();
    expect(relatedTests(["a/bucket.go", "a/bucket_test.go", "web/Cart.test.tsx", "tests/test_cart.py", "web/Cart.tsx"], "web/Cart.tsx")).toEqual(["web/Cart.test.tsx"]);
    expect(relatedTests(["a/bucket_test.go"], "a/bucket_test.go")).toEqual([]);
    expect(mergeCommits([[{ sha: "1", date: "2026-01-01" }], [{ sha: "2", date: "2026-02-01" }, { sha: "1", date: "2026-01-01" }]]).map((c) => c.sha)).toEqual(["2", "1"]);
    expect(changeLabel({ source: "local", number: 3, state: "open", title: "", href: "", pr_url: "https://github.com/a/b/pull/9" })).toBe("PR #9");
    expect(prFromMessage("p1", "acme/web", "Merge pull request #12 from acme/x")?.href).toBe("/changes/p1/12?repo=acme%2Fweb");
  });

  it("defaults, README, days, ages and PR matching", () => {
    expect(defaultCompare(refs())).toEqual({ base: "main", head: FEAT.name });
    expect(defaultCompare({ default_branch: "main", branches: [MAIN] })).toBeNull();
    expect(readmeOf(["docs/README.md", "README.md", "a.go"], "")).toBe("README.md");
    expect(readmeOf(["docs/readme.md"], "docs")).toBe("docs/readme.md");
    expect(byDay([{ date: "2026-12-06T08:00:00Z" }, { date: "2026-12-06T09:00:00Z" }, { date: null }]).length).toBe(2);
    expect(ageBucket("2026-01-01", ["2026-01-01", "2026-12-01"])).toBe(4);
    const pr = { number: 3, title: "x", state: "open", href: "/changes/p1/3", branch: "feat", base_branch: "main", head_sha: "f" };
    expect(prForCompare([pr], "main", "feat")?.number).toBe(3);
    expect(prForCompare([pr], "develop", "feat")).toBeNull();
    expect(prForCompare([{ ...pr, state: "merged" }], "main", "feat")).toBeNull();
  });
});
