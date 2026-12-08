// @vitest-environment happy-dom
/**
 * THE REPO TAB, AS THE MERGE-WAVE WALK FOUND IT (2026-12-07, GAPS.md R-5, R-6, R-8, R-9, R-14),
 * each fixed as a class and held here, click by click against the /repo routes:
 *
 *   R-5   Split reads: an added or deleted file is one column (no blank half), and 768 px and
 *         under is always unified (no Split to pick there).
 *   R-6   the branch picker stays on Compare (picking a branch compares it with the default),
 *         and a commit opened from a file keeps that file: </> browses THAT file at the commit.
 *   R-8   every commit says its size (+31 −4).
 *   R-9   a single-repository project has no repository picker, only its name.
 *   R-14  every pull request says its checks, the agents that built it and its age.
 */
import React from "react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";

import { RepoTab } from "../app/projects/repo/repo-tab";
import { commitSize, defaultCompare, factsFor, parsePulls, repoPatch, shownLayout, type RepoPr } from "../app/projects/repo/repo-state";
import { oneSided } from "../app/changes/[projectId]/[number]/review-panes";
import { parseUnifiedDiff } from "../lib/diff-view";
import { $, $$, click, mountAs, stubFetch, tid, unmount, type Call } from "./_helpers/multirepo-fixtures";
import { FEAT, P, SHA, answer, ctx, refs } from "./_helpers/repo-fixtures";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const HELM = { name: "Helm", role_key: "engineering_captain", avatar: { kit: "boss-v1", seed: "x" } };
const FORGE = { name: "Forge", role_key: "software_engineer", avatar: { kit: "boss-v1", seed: "y" } };

let calls: Call[] = [];
let narrow = false;
async function open(search: string, opts: { single?: boolean } = {}) {
  window.history.replaceState(null, "", `/?project_id=${P}&area=project&tab=knowledge${search}`);
  calls = stubFetch((c) => {
    const base = `/v1/projects/${P}/repo`;
    if (c.path === `${base}/refs` && opts.single) return { body: refs(false) };
    if (c.path === `${base}/commits`) {
      const got = answer(c) as { body: { items: Record<string, unknown>[] } };
      return { body: { ...got.body, items: got.body.items.map((x, i) => ({ ...x, additions: i ? 4 : 31, deletions: i ? 0 : 4, files: i ? 1 : 3 })) } };
    }
    if (c.path === `${base}/pulls`) {
      return { body: { repository: "local_p1/gateway",
                       changes: { 3: { created_at: "2026-12-05T10:00:00Z", checks: { state: "failing", words: "Checks failing" }, agents: [HELM, FORGE],
                                       run: { id: "crun_7a1e", title: "Rate limit per route", status: "completed", href: `/?project_id=${P}&area=project&drawer=build:crun_7a1e` } } },
                       prs: {} } };
    }
    return answer(c);
  });
  await mountAs(<RepoTab ctx={ctx()} fallback={<p data-testid="old-history">History</p>} />);
}
const url = () => new URLSearchParams(window.location.search);
const reads = (route: string) => calls.filter((c) => c.path === `/v1/projects/${P}/repo/${route}`);

beforeEach(() => {
  try { window.localStorage.clear(); } catch { /* none */ }
  narrow = false;
  window.matchMedia = ((q: string) => ({ matches: narrow && q.includes("768"), media: q, addEventListener: () => undefined,
    removeEventListener: () => undefined, onchange: null, addListener: () => undefined, removeListener: () => undefined, dispatchEvent: () => false })) as unknown as typeof window.matchMedia;
});
afterEach(() => unmount());

describe("R-9: the repository picker is for several repositories only", () => {
  it("one repository: its name, no select; two: the picker", async () => {
    await open("", { single: true });
    expect(tid("rp-repo")).toBeNull();
    expect(tid("rp-name")?.textContent).toBe("Gateway"); // in words (M-13): a local repository's name
    unmount();
    await open("");
    expect(tid("rp-repo")).not.toBeNull();
  });
});

describe("R-8: every commit says its size", () => {
  it("the Commits list shows +additions −deletions with a tooltip", async () => {
    await open("&rv=commits");
    const sizes = $$("[data-testid='rp-commit-size']");
    expect(sizes.length).toBe(2);
    expect(sizes[0].textContent).toBe("+31 −4");
    expect(sizes[0].title).toContain("31 lines added, 4 removed in 3 files");
    expect(commitSize({ additions: 2, deletions: 1, files: 1 })).toBe("+2 −1 · 1 file");
    expect(commitSize({})).toBe("");
  });
});

describe("R-6: the ref and the file stay", () => {
  it("Compare keeps the branch picker; picking a branch compares it with the default", async () => {
    await open("&rv=compare");
    expect(tid("rp-ref")).not.toBeNull();
    await click(tid("rp-ref"));
    const feat = $$("[data-testid='rp-ref-item']").find((e) => e.textContent?.includes(FEAT.name))!;
    await click(feat);
    expect(url().get("rv")).toBe("compare");
    expect(url().get("ref")).toBe(FEAT.name);
    expect(url().get("base")).toBe("main");
    expect(url().get("head")).toBe(FEAT.name);
    expect(reads("compare").at(-1)!.search).toContain(`head=${encodeURIComponent(FEAT.name)}`);
    // Commits after it is still on that branch.
    await click(tid("rp-view-commits"));
    expect(url().get("ref")).toBe(FEAT.name);
    expect(reads("commits").at(-1)!.search).toContain(`ref=${encodeURIComponent(FEAT.name)}`);
  });

  it("the Compare button opens on the picked branch", () => {
    expect(defaultCompare(refs(), FEAT.name)).toEqual({ base: "main", head: FEAT.name });
    expect(defaultCompare(refs(), "main")).toEqual({ base: "main", head: FEAT.name });
  });

  it("a commit opened from a file's history keeps the file; </> opens THAT file at the commit", async () => {
    await open("&rv=commits&path=go.mod");
    await click($("[data-testid='rp-commit-sha']"));
    expect(url().get("rv")).toBe("compare");
    expect(url().get("sha")).toBe(SHA("b"));
    expect(url().get("path")).toBe("go.mod");
    await click(tid("rp-onecommit-browse"));
    expect(url().get("rv")).toBeNull();
    expect(url().get("ref")).toBe(SHA("b"));
    expect(url().get("path")).toBe("go.mod");
    expect(reads("file").at(-1)!.search).toContain("path=go.mod");
    expect(repoPatch({ view: "compare", base: "main", head: "x", path: "go.mod" }).path).toBeNull();
  });
});

describe("R-14: a pull request says its checks, agents and age", () => {
  it("the row has a checks chip, the builders' faces, its age and its build", async () => {
    await open("&rv=pulls");
    expect(reads("pulls").length).toBe(1);
    const row = tid("rp-pr")!;
    expect(row.querySelector("[data-testid='rp-pr-checks']")?.getAttribute("data-state")).toBe("failing");
    expect(row.querySelector("[data-testid='rp-pr-checks']")?.getAttribute("title")).toBe("Checks failing");
    expect(row.querySelector("[data-testid='rp-pr-checks'] svg")).not.toBeNull();
    expect(row.querySelector("[data-testid='rp-pr-agents']")?.getAttribute("title")).toBe("Built by Helm, Forge");
    expect(row.querySelector("[data-testid='rp-pr-age']")?.textContent).toMatch(/opened \d+\w+ ago/);
    expect(row.querySelector("[data-testid='rp-pr-build']")?.getAttribute("href")).toContain("drawer=build%3Acrun_7a1e");
    expect(row.querySelector("[data-testid='rp-pr-review'] svg")).not.toBeNull();
  });

  it("facts are keyed by source: a change by its number, a GitHub PR by its PR number", () => {
    const pulls = parsePulls({ changes: { 3: { checks: { state: "passing", words: "Checks pass" } } }, prs: { 7: { checks: { state: "bogus" } } } });
    const pr = (n: number, source: "local" | "github") => ({ number: n, source } as RepoPr);
    expect(factsFor(pr(3, "local"), pulls)?.checks.state).toBe("passing");
    expect(factsFor(pr(7, "github"), pulls)?.checks).toEqual({ state: "none", words: "No checks recorded" });
    expect(factsFor(pr(3, "github"), pulls)).toBeNull();
  });
});

describe("R-5: Split reads, and narrow screens are unified", () => {
  const added = parseUnifiedDiff(["diff --git a/n.txt b/n.txt", "new file mode 100644", "--- /dev/null", "+++ b/n.txt", "@@ -0,0 +1,2 @@", "+one", "+two", ""].join("\n"))[0];
  const changed = parseUnifiedDiff(["diff --git a/m.txt b/m.txt", "--- a/m.txt", "+++ b/m.txt", "@@ -1,2 +1,2 @@", " keep", "-old", "+new", ""].join("\n"))[0];

  it("an added file is one-sided; a modified one is not", () => {
    expect(oneSided(added)).toBe(true);
    expect(oneSided(changed)).toBe(false);
  });

  it("768 px and under is unified whatever was picked", () => {
    expect(shownLayout("split", true)).toBe("unified");
    expect(shownLayout("split", false)).toBe("split");
  });

  it("at 768 the diff is unified and offers no Split; wider it does", async () => {
    window.localStorage.setItem("boss.review.layout", "split");
    narrow = true;
    await open("&rv=compare");
    expect(tid("gr-split")).toBeNull();
    expect($("[data-layout='split']")).toBeNull();
    unmount();
    narrow = false;
    await open("&rv=compare");
    expect(tid("gr-split")).not.toBeNull();
  });
});
