/**
 * UI RE-WALK 3 (main de8495457): the start form's rail.
 *
 * M-2: Incident Response drew `investigate_incident`, `wait_for_ci`, `release_approval`,
 * `verify_recovery`, `incident_report`: the step outline's `label` falls back to the capability
 * key, and only an unlabelled step was said in words. Every row of every shipped workflow, on
 * every path the rail takes (no asks, the server's asks, add mode), now shows words.
 *
 * Q-10: the header said "9 steps" over ten rows (one an unnumbered "PR"). The card, the header
 * and the footer all say the rail's own count.
 */
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";

import {
  counts, isRawKey, railName, stepsWord, timelineOf, type Ask, type InstalledStep,
} from "../app/workflows/compose-plan";

type SpecStep = { id: string; kind?: string; title?: string; captain?: string;
                  binding?: { capability?: string; custom_step?: string };
                  approval?: { mode?: string } };
const fixture = JSON.parse(readFileSync(join(__dirname, "fixtures/catalogue-specs.json"), "utf8")) as {
  catalogue: { workflow_key: string; spec: { steps: SpecStep[] } }[];
};

/** The step outline as the server sends it (workflows._step_outline) at its worst: the label
 *  falls back to the capability key and no readable title came with it. */
function outline(steps: SpecStep[]): InstalledStep[] {
  return steps.map((s) => ({
    id: s.id, kind: s.kind, captain: s.captain, approval: s.approval?.mode ?? "auto",
    capability: s.binding?.capability ?? null,
    label: s.title || s.binding?.custom_step || s.binding?.capability || s.id,
  }));
}

/** The asks the server would raise: a gate on each manual step, a merge after the last build. */
function asksOf(steps: InstalledStep[]): Ask[] {
  const out: Ask[] = steps.filter((s) => s.approval === "manual")
    .map((s) => ({ step_id: s.id, kind: "gate" as const, who: "you" as const }));
  const build = [...steps].reverse().find((s) => s.capability === "build");
  if (build) out.push({ step_id: build.id, kind: "merge", who: "you",
                        says: "You approve the PR before it lands. This project's policy." });
  return out;
}

describe("M-2 · no rail row is a raw step key, on any shipped workflow", () => {
  it("covers the shipped catalogue (Incident Response included)", () => {
    const keys = fixture.catalogue.map((w) => w.workflow_key);
    expect(keys).toContain("incident_response");
    expect(keys.length).toBeGreaterThan(20);
  });

  for (const wf of fixture.catalogue) {
    it(wf.workflow_key, () => {
      const steps = outline(wf.spec.steps);
      const paths = [
        timelineOf({ steps, mode: "new" }),
        timelineOf({ steps, mode: "new", asks: asksOf(steps) }),
        timelineOf({ steps, mode: "add", app: "helpdesk", asks: asksOf(steps) }),
      ];
      for (const rail of paths) {
        const raw = rail.filter((row) => isRawKey(row.name) || row.name.includes("_")).map((r) => r.name);
        expect(raw, wf.workflow_key).toEqual([]);
      }
    });
  }

  it("Incident Response reads in words; the server's readable title wins over a key label", () => {
    const steps = outline(fixture.catalogue.find((w) => w.workflow_key === "incident_response")!.spec.steps);
    const names = timelineOf({ steps, mode: "new" }).map((r) => r.name);
    expect(names).toEqual(expect.arrayContaining(["Investigate incident", "Wait for ci", "Release approval",
                                                  "Verify recovery", "Incident report"]));
    expect(railName("investigate_incident", { id: "investigate", title: "Investigate the incident" }))
      .toBe("Investigate the incident");
    expect(railName("Page the on-call", { id: "page" })).toBe("Page the on-call");
    expect(railName("", { id: "wait_for_ci" })).toBe("Wait for ci");
  });
});

describe("Q-10 · one count for the plan: the rail's own rows", () => {
  it("says the PR row the rail draws, so '9 steps' never sits over ten rows", () => {
    expect(stepsWord({ steps: 9, prs: 1 })).toBe("9 steps + PR");
    expect(stepsWord({ steps: 4, prs: 0 })).toBe("4 steps");
    expect(stepsWord({ steps: 12, prs: 2 })).toBe("12 steps + 2 PRs");
    expect(stepsWord({ steps: 1 })).toBe("1 step");
  });

  for (const wf of fixture.catalogue) {
    it(`${wf.workflow_key}: every drawn row is counted as a step, the PR, or part of the build`, () => {
      const steps = outline(wf.spec.steps);
      const rail = timelineOf({ steps, mode: "new", asks: asksOf(steps) });
      const c = counts(rail);
      const keep = rail.filter((r) => r.keep).length;
      const asked = rail.filter((r) => r.ask).length;
      expect(c.steps + c.prs + keep + asked).toBe(rail.length);
    });
  }

  it("the composer's header, card and footer read stepsWord, never the catalogue's step_count", () => {
    const src = readFileSync(join(__dirname, "../app/workflows/new-project-composer.tsx"), "utf8");
    expect(src).not.toMatch(/\{total\.steps\} steps/);
    expect(src).not.toMatch(/`\$\{n\} steps`/);
    expect(src).not.toMatch(/total\.steps\} steps/);
    expect(src.match(/stepsWord\(/g)?.length ?? 0).toBeGreaterThanOrEqual(4);
  });
});
