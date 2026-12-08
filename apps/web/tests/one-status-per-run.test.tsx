// @vitest-environment happy-dom
/**
 * ONE STATUS PER RUN (UI walk 2026-12-07, P-6 still open; R-15; P-4; P-5).
 *
 *   P-6   The Overview's Latest activity and the Runs tab say the SAME status for the same run,
 *         from one function (lib runStatus over the engine's `shown`, work.status_of). The rows
 *         come from engine/tests/fixtures/one_status_per_run.json, the fixture the engine's own
 *         test settles (engine/tests/test_one_status_per_run.py): four runs quiet for 8+ days
 *         read Stalled · Stalled · Waiting on you · Stalled, never Running.
 *   R-15  At 768 a run row's step lane is one line that scrolls sideways, never a vertical stack.
 *   P-5   The last good run always says its cost, and Code at <sha> opens Repo at that commit.
 *   P-4   The composer's heading never shows a raw boss/code/crun_… branch.
 */
import React, { act } from "react";
import { readFileSync } from "node:fs";
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ refresh: vi.fn(), push: vi.fn(), replace: vi.fn() }),
  useSearchParams: () => new URLSearchParams(window.location.search),
  usePathname: () => "/",
}));

import { ProjectPage } from "../app/projects/project-page";
import { activityWord } from "../app/projects/tab-overview";
import { composerOnto } from "../lib/new-work";
import { parseRuns, parseWorkItem, runStatus } from "../lib/project-experience";
import {
  FX_DEPLOYMENTS, FX_HEALTH, FX_KNOWLEDGE, FX_ONBOARDING, FX_OVERVIEW, FX_RUNS, FX_SETTINGS, FX_WORK,
} from "../lib/project-experience-fixtures";
import { mountAs, stubFetch, tid, unmount } from "./_helpers/multirepo-fixtures";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

type Fx = { runs: { raw: Record<string, unknown>; shown: { key: string; word: string; since: string | null; title: string } }[] };
const FX: Fx = JSON.parse(readFileSync("../../engine/tests/fixtures/one_status_per_run.json", "utf8"));
const P = "helpdesk-ai-demo";
const settle = async (n = 10) => { for (let i = 0; i < n; i++) await act(async () => { await new Promise((r) => setTimeout(r, 0)); }); };

/** A row as the engine serves it after work.settle: the Work tab's row, its state settled, `shown`. */
const SETTLED_STATE: Record<string, string> = { stalled: "stalled", waiting: "needs_you", running: "running", done: "done", failed: "failed", stopped: "done" };
type Row = Record<string, unknown> & { id: string; shown: Fx["runs"][number]["shown"] };
const rows: Row[] = FX.runs.map(({ raw, shown }) => ({ id: String(raw.id),
  ...(FX_WORK.items[0] as Record<string, unknown>), ...raw, state: SETTLED_STATE[shown.key],
  stalled_since: shown.key === "stalled" ? shown.since : null, shown, agents: [], links: { ...(FX_WORK.items[0] as { links: object }).links, pr: null },
}));

afterEach(() => { unmount(); vi.unstubAllGlobals(); });

function engine(extra: Record<string, unknown> = {}, recent: Row[] = rows.slice(0, 5)) {
  return stubFetch((c) => {
    if (c.path === `/v1/projects/${P}/runs`) {
      return { body: { ...FX_RUNS, items: rows.map((r) => ({ ...r, bucket: r.shown.key, actions: [] })), last_good: null, ...extra } };
    }
    const m = c.path.match(/^\/v1\/projects\/([^/]+)\/(overview|work|knowledge|deployments|onboarding|settings|health)$/);
    if (m) {
      return { body: ({ overview: { ...FX_OVERVIEW, recent_work: recent }, work: { ...FX_WORK, items: rows }, knowledge: FX_KNOWLEDGE,
                        deployments: FX_DEPLOYMENTS, onboarding: { ...FX_ONBOARDING, state: "ready" }, settings: FX_SETTINGS, health: FX_HEALTH } as Record<string, unknown>)[m[2]] };
    }
    return undefined;
  });
}

describe("P-6: the Overview and Runs say one status for one run", () => {
  it("runStatus reads the engine's status, and an older engine's row maps the same way", () => {
    for (const r of rows) {
      const w = parseWorkItem(r);
      expect(runStatus(w).key).toBe(r.shown.key);
      expect(runStatus(w).word).toBe(r.shown.word);
      // Without `shown` (an older engine) the row's settled state gives the same key.
      expect(runStatus({ ...w, shown: null }).key).toBe(r.shown.key);
    }
    const quiet = parseWorkItem(rows[0]);
    expect(runStatus(quiet).line).toMatch(/^Stalled · since /);
    expect(activityWord(quiet)).toBe(runStatus(quiet).line);
  });

  it("the same fixture on both surfaces: every run's status agrees, and none of the quiet runs reads Running", async () => {
    // Latest activity shows five at a time: every fixture row passes through it, five by five.
    const overview: Record<string, string> = {};
    for (let i = 0; i < rows.length; i += 5) {
      engine({}, rows.slice(i, i + 5));
      window.history.replaceState(null, "", `/?org=org_1&project_id=${P}&area=project`);
      await mountAs(<ProjectPage projectId={P} actor="ceo" orgId="org_1" />, "owner");
      await settle(14);
      for (const r of rows.slice(i, i + 5)) {
        const el = tid(`px-ov-activity-word-${r.id}`);
        expect(el, r.id).not.toBeNull();
        overview[r.id] = el!.getAttribute("data-status") ?? "";
        if (r.shown.key === "running") expect(el!.textContent, r.id).toBe(r.shown.word);
      }
      unmount();
    }
    engine();
    window.history.replaceState(null, "", `/?org=org_1&project_id=${P}&area=project&tab=runs`);
    await mountAs(<ProjectPage projectId={P} actor="ceo" orgId="org_1" />, "owner");
    await settle(14);
    for (const r of rows) {
      const tag = tid(`px-runs-status-${r.id}`);
      expect(tag, r.id as string).not.toBeNull();
      expect(tag!.getAttribute("data-status")).toBe(overview[r.id as string]);
      expect(tag!.getAttribute("data-status")).toBe(r.shown.key);
      expect(tag!.textContent).toBe(r.shown.word);
    }
    for (const id of ["wfr_quiet_a", "wfr_quiet_b", "wfr_stalled", "wfr_lost_lease"]) expect(tid(`px-runs-status-${id}`)!.textContent).toBe("Stalled");
    expect(tid("px-runs-status-wfr_wait")!.textContent).toBe("Waiting on you");
    // Legitimate waits keep their own words past the stall horizon (review of #489).
    expect(tid("px-runs-status-wfr_queued")!.textContent).toBe("Queued");
    expect(tid("px-runs-status-wfr_timer")!.textContent).toBe("Timer");
    expect(tid("px-runs-status-wfr_retry")!.textContent).toBe("Retrying");
    // The counts the filters show are the same statuses.
    const counts = parseRuns({ ...FX_RUNS, items: rows.map((r) => ({ ...r, bucket: r.shown.key })) }).items
      .reduce<Record<string, number>>((m, r) => ({ ...m, [r.bucket]: (m[r.bucket] ?? 0) + 1 }), {});
    expect(counts).toMatchObject({ stalled: 4, waiting: 1, running: 5, done: 1 });
  });
});

describe("R-15: a run row fits at 768", () => {
  const css = readFileSync("app/projects/px.css", "utf8").replace(/\s+/g, " ");
  it("the lane is one line that scrolls sideways inside the row", () => {
    expect(css).toMatch(/\.px-runs-row \.px-fl \{ flex-wrap: nowrap; overflow-x: auto;/);
  });
  it("under 1100px the meta moves to the second line, so the name and lane keep the width", () => {
    const at1100 = css.slice(css.indexOf("@media (max-width: 1100px) { .px-runs-row"));
    expect(at1100).toMatch(/^@media \(max-width: 1100px\) \{ \.px-runs-row, \.px-runs-head \{ grid-template-columns: 5\.4rem minmax\(0, 1fr\) auto minmax\(3\.6rem, max-content\); \}/);
    expect(at1100).toMatch(/\.px-runs-row > :nth-child\(3\) \{ grid-column: 2 \/ -1; grid-row: 2;/);
  });
  it("every row keeps five cells and its lane, even when a run offers no action", async () => {
    engine();
    window.history.replaceState(null, "", `/?org=org_1&project_id=${P}&area=project&tab=runs`);
    await mountAs(<ProjectPage projectId={P} actor="ceo" orgId="org_1" />, "owner");
    await settle(14);
    // Five cells over the header's columns, then the lane on its own line (re-walk 3, Q-5).
    const row = tid("px-runs-row-wfr_quiet_a")!;
    expect(row.children.length).toBe(6);
    expect(row.children[5].classList.contains("px-runs-lane")).toBe(true);
  });
});

describe("P-5: the last good run's cost and code", () => {
  it("says its cost even when none is on record; Code at opens Repo at that commit", async () => {
    const good = { ...rows.find((r) => r.id === "wfr_done")!, bucket: "done", actions: [], cost_usd: 0, code_sha: "011527a9f00d", code_at: "built", tests: null,
                   steps: [{ id: "plan", name: "Plan", state: "done", agent: { name: "Helm", role_key: "engineering_captain", avatar: {} } }] };
    engine({ last_good: good });
    window.history.replaceState(null, "", `/?org=org_1&project_id=${P}&area=project`);
    await mountAs(<ProjectPage projectId={P} actor="ceo" orgId="org_1" />, "owner");
    await settle(14);
    expect(tid("px-ov-lastgood-cost")!.textContent).toContain("no cost on record");
    expect(tid("px-ov-lastgood-lane-who-plan")).not.toBeNull();
    const sha = tid("px-ov-lastgood-sha")!;
    expect(sha.tagName).toBe("BUTTON");
    expect(sha.getAttribute("title")).toContain("built");
    await act(async () => { sha.click(); });
    await settle();
    const q = new URLSearchParams(window.location.search);
    expect(q.get("tab")).toBe("repo");
    expect(q.get("ref")).toBe("011527a9f00d");
  });
});

describe("P-4: the composer's heading", () => {
  it("a BOSS build branch reads as its change or 'its build branch'; a real branch stays", () => {
    const a = { runId: "crun_1", app: "HelpDesk", branch: "boss/code/crun_db8299feecc449fcbe60", prNumber: null, prUrl: null, prState: null, mode: "continue" as const };
    expect(composerOnto(a, "HelpDesk").words).toBe("HelpDesk onto its build branch");
    expect(composerOnto(a, "HelpDesk").title).toContain("boss/code/crun_db8299feecc449fcbe60");
    expect(composerOnto(null, "HelpDesk", "main").words).toBe("HelpDesk onto main");
    expect(composerOnto({ ...a, branch: "release-1.3" }, "HelpDesk").words).toBe("HelpDesk onto release-1.3");
  });
});
