// @vitest-environment happy-dom
/**
 * UI RE-WALK 2026-12-08 (main 6470228cf) on the project page and Runs:
 *   N-3  ONE COST RULE: a Done run read "≈ $14.95 plan" in its Runs row, "no cost on record" on
 *        the Last good run card and "no cost recorded yet" in the footer. All three say costWords.
 *   N-7  the header chip says Working only while a run moves (overview.status_label_of), and its
 *        tone follows: a wait or a stall amber, nothing moving idle.
 *   P-9  a step note's raw `crun_…` ids read "build ad50ce9f" (tidyIds, the engine's plain_ids);
 *        the raw text stays in the tooltip.
 */
import React, { act } from "react";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ refresh: vi.fn(), push: vi.fn(), replace: vi.fn() }),
  useSearchParams: () => new URLSearchParams(window.location.search),
  usePathname: () => "/",
}));

import { ProjectPage, statusTone } from "../app/projects/project-page";
import { runsFoot } from "../app/projects/tab-runs";
import { tidyIds } from "../lib/work-links";
import { costWords, parseRuns } from "../lib/project-experience";
import {
  FX_DEPLOYMENTS, FX_HEALTH, FX_KNOWLEDGE, FX_ONBOARDING, FX_OVERVIEW, FX_RUNS, FX_SETTINGS, FX_WORK,
} from "../lib/project-experience-fixtures";
import { mountAs, stubFetch, tid, unmount } from "./_helpers/multirepo-fixtures";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
const P = "helpdesk-ai-demo";
const settle = async (n = 12) => { for (let i = 0; i < n; i++) await act(async () => { await new Promise((r) => setTimeout(r, 0)); }); };

beforeEach(() => { window.history.replaceState(null, "", "/"); try { window.localStorage.clear(); } catch { /* none */ } });
afterEach(() => { unmount(); vi.unstubAllGlobals(); });

describe("N-3: one cost rule", () => {
  it("the footer says the list price when the runs ran on a subscription", () => {
    expect(runsFoot(6, 0, 21.8)).toBe("6 runs · ≈ $21.80 at list price in total");
    expect(runsFoot(6, 4.29, 21.8)).toBe("6 runs · $4.29 in total");
    expect(runsFoot(6, 0, 0)).toBe("6 runs · no cost recorded yet");
    expect(parseRuns({ ...FX_RUNS, list_usd: 21.8 }).list_usd).toBe(21.8);
  });

  it("the Last good run card says what its Runs row says", async () => {
    const good = { ...FX_RUNS.last_good, cost_usd: 0, list_usd: 14.95 };
    stubFetch((c) => {
      if (c.path === `/v1/projects/${P}/runs`) return { body: { ...FX_RUNS, last_good: good } };
      const m = c.path.match(/^\/v1\/projects\/([^/]+)\/(overview|work|knowledge|deployments|onboarding|settings|health)$/);
      if (m) return { body: ({ overview: FX_OVERVIEW, work: FX_WORK, knowledge: FX_KNOWLEDGE, deployments: FX_DEPLOYMENTS,
                               onboarding: { ...FX_ONBOARDING, state: "ready" }, settings: FX_SETTINGS, health: FX_HEALTH } as Record<string, unknown>)[m[2]] };
      return undefined;
    });
    window.history.replaceState(null, "", `/?org=org_1&project_id=${P}&area=project`);
    await mountAs(<ProjectPage projectId={P} actor="ceo" orgId="org_1" />, "owner");
    await settle();
    const cost = tid("px-ov-lastgood-cost")!;
    expect(cost.textContent).toContain(costWords(0, 14.95)!.text);
    expect(cost.textContent).not.toContain("no cost on record");
  });
});

describe("N-7: the header's status follows the runs", () => {
  it("is green only while work moves", () => {
    expect(statusTone("Working")).toBe("green");
    expect(statusTone("Waiting on you")).toBe("amber");
    expect(statusTone("Stalled")).toBe("amber");
    expect(statusTone("Idle")).toBe("idle");
  });
});

describe("P-9: no raw run id in a sentence", () => {
  const NOTE = "Pilot: no_authority: build crun_ad50ce9f01e14534b230 and its entire lineage back to crun_de5396b5a6b04224a158";
  it("reads build ids and error codes as words, the same rule as the engine", () => {
    expect(tidyIds(NOTE)).toBe("Pilot: no authority: build ad50ce9f and its entire lineage back to build de5396b5");
    // A link or a branch keeps its id.
    expect(tidyIds("open ?build=crun_ad50ce9f01e14534b230")).toContain("crun_ad50ce9f01e14534b230");
    expect(tidyIds("on boss/code/crun_ad50ce9f01e1")).toContain("boss/code/crun_ad50ce9f01e1");
  });
  it("the run view's step note is tidied, with the raw note in its tooltip", () => {
    const ui = readFileSync(join(__dirname, "../app/delivery-workflows-ui.tsx"), "utf8");
    const note = ui.slice(ui.indexOf('className="dw-step-note"'), ui.indexOf('data-testid="dw-step-note"') + 200);
    expect(note).toContain("{tidyIds(String(step.output.note))}");
    expect(note).toContain("title=");
  });
});
