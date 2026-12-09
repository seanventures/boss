// @vitest-environment happy-dom
/**
 * RE-WALK 5, Repo › Compare.
 *
 *   R5-5  the picker showed five rows reading "BOSS build branch" alike, the branch name only in
 *         the tooltip. Each row now reads its branch name; a BOSS branch's words follow, quieter.
 *   R5-6  Compare opened on PR #6's branch though PR #6 had MERGED, and offered "Open a PR" — a
 *         duplicate for work that landed. The default head is a branch whose work is still open;
 *         a merged PR's branch says "Merged in PR #n" instead of offering a new PR.
 */
import React from "react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";

import { RepoTab } from "../app/projects/repo/repo-tab";
import { defaultCompare, mergedPrFor, type RepoPr } from "../app/projects/repo/repo-state";
import { $$, click, mountAs, stubFetch, tid, unmount } from "./_helpers/multirepo-fixtures";
import { FEAT, MAIN, OLD, P, SHA, answer, ctx, refs } from "./_helpers/repo-fixtures";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const BUILD = (n: number) => ({ name: `boss/code/crun_de5396${n}0000000000000`, sha: SHA(String(n)), date: `2026-11-0${n}T10:00:00Z`, message: "BOSS proposal update", default: false });
const pr = (over: Partial<RepoPr>): RepoPr => ({ number: 6, title: "Proposal", state: "merged", href: `/changes/${P}/6`, branch: FEAT.name, base_branch: "main", head_sha: null, ...over });

beforeEach(() => { try { window.localStorage.clear(); } catch { /* none */ } });
afterEach(() => unmount());

describe("R5-6: the default compare is work still open", () => {
  const r = { default_branch: "main", branches: [MAIN, FEAT, OLD] };
  it("passes over the newest branch when its PR merged", () => {
    expect(defaultCompare(r, null, [pr({})])).toEqual({ base: "main", head: OLD.name });
  });
  it("keeps a branch that has an open PR, even if an older PR from it merged", () => {
    expect(defaultCompare(r, null, [pr({}), pr({ number: 7, state: "open" })])).toEqual({ base: "main", head: FEAT.name });
  });
  it("with every other branch merged, the newest (and Compare then says it merged)", () => {
    expect(defaultCompare(r, null, [pr({}), pr({ number: 2, branch: OLD.name })])).toEqual({ base: "main", head: FEAT.name });
  });
  it("without the PR list, the newest as before; a picked branch always wins", () => {
    expect(defaultCompare(r)).toEqual({ base: "main", head: FEAT.name });
    expect(defaultCompare(r, FEAT.name, [pr({})])).toEqual({ base: "main", head: FEAT.name });
  });
  it("mergedPrFor finds the merged PR that carried the head into the base", () => {
    expect(mergedPrFor([pr({})], "main", FEAT.name)?.number).toBe(6);
    expect(mergedPrFor([pr({ state: "open" })], "main", FEAT.name)).toBeNull();
    expect(mergedPrFor([pr({ base_branch: "release" })], "main", FEAT.name)).toBeNull();
  });

  it("opened without a head, Compare lands on the open branch; on the merged one it says Merged in PR #n, never Open a PR", async () => {
    window.history.replaceState(null, "", `/?project_id=${P}&area=project&tab=repo&rv=compare`);
    stubFetch((c) => answer(c, { prOpen: false }));
    await mountAs(<RepoTab ctx={ctx()} fallback={null} />);
    // PR #3 on feat/rate-limit-429 merged: the default head is fix/old.
    expect(tid("rp-cmp-head-name")?.textContent).toBe(OLD.name);
    // Picking the merged branch: the PR that carried it, no Open a PR.
    await click(tid("rp-cmp-head"));
    await click($$("[data-testid='rp-ref-item']").find((e) => e.textContent?.includes(FEAT.name)) ?? null);
    expect(tid("rp-merged-pr")?.textContent).toContain("Merged in PR #3");
    expect(tid("rp-open-pr")).toBeNull();
  });
});

describe("R5-5: each picker row reads its branch name", () => {
  it("five BOSS build branches read as five names, their words quieter beside them", async () => {
    window.history.replaceState(null, "", `/?project_id=${P}&area=project&tab=repo&rv=compare&base=main&head=${FEAT.name}`);
    const builds = [1, 2, 3, 4, 5].map(BUILD);
    stubFetch((c) => (c.path === `/v1/projects/${P}/repo/refs` ? { body: { ...refs(true), branches: [MAIN, FEAT, ...builds] } } : answer(c, {})));
    await mountAs(<RepoTab ctx={ctx()} fallback={null} />);
    await click(tid("rp-cmp-head"));
    const names = $$("[data-testid='rp-ref-item-name']").map((e) => e.textContent);
    expect(names).toEqual(expect.arrayContaining(builds.map((b) => b.name)));
    expect(new Set(names).size).toBe(names.length);
    const words = $$("[data-testid='rp-ref-item-words']");
    expect(words).toHaveLength(5);
    expect(words.every((w) => w.className.includes("cs-faint"))).toBe(true);
    // The name comes first in each row.
    const row = $$("[data-testid='rp-ref-item']").find((e) => e.textContent?.includes(builds[0].name))!;
    expect(row.firstElementChild?.getAttribute("data-testid")).toBe("rp-ref-item-name");
  });
});
