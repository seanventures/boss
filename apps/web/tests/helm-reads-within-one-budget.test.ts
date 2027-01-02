/**
 * HELM READS WITHIN ONE BUDGET, SIZED FOR A REAL MODEL (demo run 2027-01-01, laptop install).
 * Add a project's "Helm is reading your brief…" and New work's "Talk it through" timed out on a
 * real model (a CLI engine's brief took up to 43 s on a loaded laptop). Both boxes now count
 * against the engine's one HELM_READ_SECONDS and say the time spent, so a slow read is progress,
 * and its fallback keeps the words with Try again.
 */
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";

import { HELM_WAIT_S, helmReadingWords } from "../lib/add-project";
import { READ_DEADLINE_S } from "../lib/new-work";

const read = (p: string) => readFileSync(join(__dirname, p), "utf8");

describe("Helm's budget", () => {
  it("is one number in the console and the engine", () => {
    expect(HELM_WAIT_S).toBe(READ_DEADLINE_S);
    const py = read("../../../engine/boss_engine/services/project_experience/understanding.py");
    expect(py).toContain(`HELM_READ_SECONDS = ${HELM_WAIT_S}.0`);
    const ap = read("../../../engine/boss_engine/services/project_experience/add_project.py");
    expect(ap).toMatch(new RegExp(`^WAIT_S = ${HELM_WAIT_S}$`, "m"));
  });
  it("Add a project shows the time spent against it, and that the words are enough", () => {
    expect(helmReadingWords(1, 0)).toBe("Helm is reading your 1 line…");
    expect(helmReadingWords(3, 12)).toBe(`Helm is reading your 3 lines… · 12s of ${HELM_WAIT_S}s. You can continue now: your words go as written.`);
    expect(helmReadingWords(3, HELM_WAIT_S)).toMatch(/out of time.*Try again/);
  });
  it("the Add a project card draws that line while Helm reads", () => {
    const tsx = read("../app/start-project/add-project.tsx");
    expect(tsx).toContain("helmReadingWords(n, readSecs)");
  });
});
