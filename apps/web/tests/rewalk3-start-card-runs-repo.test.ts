/**
 * RE-WALK 2 (main f9e5b81c8), the start card, project tabs, Runs and Repo — each gap held as a class:
 *
 *   M-10  Repo › Pull requests: each PR's live check reads the row view (one host read), is bounded
 *         (LIVE_CHECK_MS), and past it the list says "live check slow" quietly, never a spinner.
 *   M-3   a commit's subject ellipsizes in its own column (a `.lr-link` is `all: unset`).
 *   M-4   New agent from template: one scroll, the note above the form, the actions last.
 *   M-11  ten project tabs fit at 1280/800; a start card's step name wraps before it is cut.
 *   M-12  moving to a tab drops every other tab's own URL keys (one registry).
 *   M-13  the repository picker is the styled pop-over, each repository in words.
 *   R-15 / P-10  a sideways-scrolling row (tabs, a run's step lane) fades the end that hides more.
 *   M-5   Start's press says what it waits on and counts.
 */
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it, vi } from "vitest";

import { LIVE_CHECK_MS, liveCue, livePrPath, repoWords, withinDeadline } from "../app/projects/repo/repo-state";
import { leaveTabsUrl, TAB_URL_KEYS } from "../app/projects/tab-url";
import { RUNS_URL_KEYS } from "../app/projects/tab-runs";
import { scrollCue } from "../lib/scroll-cue";
import { startingWords } from "../lib/new-work";

const read = (p: string) => readFileSync(join(__dirname, "..", p), "utf8");

describe("M-10: the live check is the row view, bounded, and quiet when slow", () => {
  it("asks for the row view, never the change page's whole view", () => {
    expect(livePrPath("p 1", "acme", "gate way", 6)).toBe("/v1/projects/p%201/github-changes/acme/gate%20way/6?view=row");
    expect(read("app/projects/repo/repo-tab.tsx")).not.toMatch(/github-changes\/\$\{encodeURIComponent\(owner\)\}/);
  });
  it("answers 'slow' once the deadline passes and the value when it lands first", async () => {
    vi.useFakeTimers();
    try {
      const never = new Promise<number>(() => undefined);
      const slow = withinDeadline(never, 1000);
      vi.advanceTimersByTime(1001);
      await expect(slow).resolves.toBe("slow");
      await expect(withinDeadline(Promise.resolve(7), 1000)).resolves.toEqual({ value: 7 });
      await expect(withinDeadline(Promise.reject(new Error("x")), 1000)).resolves.toBe("failed");
    } finally { vi.useRealTimers(); }
    expect(LIVE_CHECK_MS).toBeLessThanOrEqual(8000);
  });
  it("says checking while any check runs, slow (quietly) once they settled late, else nothing", () => {
    expect(liveCue(2, 0).kind).toBe("checking");
    const slow = liveCue(0, 2);
    expect(slow.kind).toBe("slow");
    expect(slow.words).toBe("live check slow");
    expect(slow.tip).toMatch(/last known state/);
    expect(liveCue(0, 0).kind).toBeNull();
  });
  it("the PR row's base and age read as words, never a code-font 'default' or a raw ISO time", () => {
    const src = read("app/projects/repo/repo-tab.tsx");
    expect(src).not.toContain('{p.base_branch ?? "default"}');
    expect(src).toContain("title={`Opened ${formatDateTime(opened)}`}");
  });
});

describe("M-3: a long commit subject never runs under the numbers and chips", () => {
  it("the row's link ellipsizes as a block in its own clipped column; the full subject is its tooltip", () => {
    const css = read("app/projects/repo/repo.css");
    expect(css).toMatch(/\.rp-crow-t \{ overflow: hidden; \}/);
    expect(css).toMatch(/\.rp-crow-t > \.lr-link\.cs-ell \{ display: block; max-width: 100%; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; \}/);
    // 768 / 400: the subject keeps the row's width, the rest wraps under it.
    expect(css).toMatch(/\.rp-pr, \.rp-commit \{ flex-wrap: wrap; \}/);
    expect(read("app/projects/repo/repo-tab.tsx")).toContain("title={`${c.message}\\n\\nOpen this commit's diff`}");
  });
});

describe("M-4: New agent from template keeps Cancel / Review reachable", () => {
  it("the form is never a second scroll box in the sheet, and the note sits above it", () => {
    expect(read("app/projects/start-card-agents.css")).toMatch(/\.sca-make > \.aw-form \{ flex: none; overflow: visible; \}/);
    const tsx = read("app/projects/start-card-agents.tsx");
    const sheet = tsx.slice(tsx.indexOf("function MakeSheet"));
    expect(sheet.indexOf('data-testid="sca-make-preset"')).toBeGreaterThan(0);
    expect(sheet.indexOf('data-testid="sca-make-preset"')).toBeLessThan(sheet.indexOf("<TemplateAgentForm"));
  });
});

describe("M-11: the tabs and a start card's step names read whole", () => {
  it("under 1100 px a tab is its word (the open tab keeps its icon), so ten fit at 800", () => {
    expect(read("app/projects/px.css")).toMatch(/@media \(max-width: 1100px\) \{ \.px-tab:not\(\[aria-selected="true"\]\) > svg \{ display: none; \}/);
  });
  it("a step name wraps to two lines in a wider column and carries its whole name in the tooltip", () => {
    const css = read("app/projects/start-card-agents.css");
    expect(css).toMatch(/\.sca-step \{[^}]*-webkit-line-clamp: 2;/);
    expect(css).not.toMatch(/\.sca-step \{[^}]*white-space: nowrap/);
    expect(css).toMatch(/minmax\(5\.625rem, 9\.375rem\)/);
    expect(read("app/projects/start-card-agents.tsx")).toMatch(/className="sca-step" title=\{s\.label\}/);
  });
});

describe("M-12: a tab's own URL keys stay on that tab", () => {
  it("moving to Runs drops Repo's view, ref and path", () => {
    const out = leaveTabsUrl("runs");
    for (const k of ["rv", "ref", "path", "sha", "base", "head"]) expect(out[k]).toBeNull();
    for (const k of RUNS_URL_KEYS) expect(k in out).toBe(false);
  });
  it("moving to Repo drops Runs' filters; any other tab drops both", () => {
    const repo = leaveTabsUrl("repo");
    for (const k of RUNS_URL_KEYS) expect(repo[k]).toBeNull();
    expect("rv" in repo).toBe(false);
    const work = leaveTabsUrl("work");
    expect(Object.keys(work).sort()).toEqual([...new Set(Object.values(TAB_URL_KEYS).flat())].sort());
  });
  it("the page's tab switch uses the registry, not one tab's own rule", () => {
    const src = read("app/projects/project-page.tsx");
    expect(src).toContain("...leaveTabsUrl(t)");
    expect(src).not.toContain("leaveRunsUrl()");
  });
});

describe("M-13: the repository picker", () => {
  it("names a repository in words, its slug in the tooltip", () => {
    expect(repoWords("local_helpdesk-laptop/helpdesk-laptop", "primary")).toEqual({
      name: "Helpdesk laptop", where: "on this machine", tip: "local_helpdesk-laptop/helpdesk-laptop · primary" });
    expect(repoWords("acme/gateway")).toEqual({ name: "gateway", where: "acme", tip: "acme/gateway" });
  });
  it("is the styled pop-over, never a native select", () => {
    const src = read("app/projects/repo/repo-tab.tsx");
    expect(src).not.toMatch(/<select[^>]*aria-label="Repository"/);
    expect(src).toContain("<RepoPicker repos={distinctRepos(r.repositories)}");
  });
});

describe("R-15 / P-10: a row that scrolls sideways says which end hides more", () => {
  it("marks nothing when everything fits, the hidden end(s) otherwise", () => {
    expect(scrollCue(0, 500, 500)).toBe("");
    expect(scrollCue(0, 500, 946)).toBe("end");
    expect(scrollCue(446, 500, 946)).toBe("start");
    expect(scrollCue(200, 500, 946)).toBe("start end");
  });
  it("every flow strip and the project tabs are watched, and the CSS fades the marked ends", () => {
    expect(read("lib/wrap-flow.ts")).toContain("watchScrollCue(box)");
    expect(read("app/projects/project-page.tsx")).toMatch(/data-testid="px-tabs" ref=\{tabsCue\}/);
    const css = read("app/projects/px.css");
    expect(css).toMatch(/\[data-cue="end"\] \{ -webkit-mask-image/);
    expect(css).toMatch(/\[data-cue="start"\] \{ -webkit-mask-image/);
    expect(css).toMatch(/\[data-cue="start end"\] \{ -webkit-mask-image/);
  });
});

describe("M-5: Start's press says what it waits on", () => {
  it("plain first, then what it checks, counting", () => {
    expect(startingWords(0).label).toBe("Starting…");
    expect(startingWords(4).label).toBe("Checking agents · 4s");
    expect(startingWords(11).label).toBe("Still picking agents · 11s");
    expect(startingWords(4).title).toMatch(/consent/);
  });
});
