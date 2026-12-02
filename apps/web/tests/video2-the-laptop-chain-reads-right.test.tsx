/**
 * Video 2 on the laptop (Onboard a config file, wfr_a2053065 / wfr_b48aba1f, 2026-12-01): what
 * the run page said that it should not have.
 *
 *   6. a step's "pull request #27" opened http://boss-local/… — every PR link goes through the
 *      one builder (repo-links prLink): a local change set opens BOSS's change page;
 *   8. cost read three ways ("$0.69 included", "$0.69 ($0.69 included)", "$0.00 ($0.44
 *      included)") — one formatter (lib/money spendLabel) on every surface;
 *   5. a notify node read "You" and Skipped while its log said "Step succeeded" — BOSS owns
 *      built-in work, and a step that stood aside says "skipped" in its log too;
 *  11. "Started wfr_…" names the run; "gwlint 0 → 1 open" says what it means.
 */
import { describe, expect, it } from "vitest";

import { prLink } from "../lib/repo-links";
import { spendLabel } from "../lib/money";
import { spendLabel as chainSpend } from "../app/agents/chain-model";
import { stepView } from "../lib/step-view";
import type { SpecStep } from "../lib/workflow-editor-types";
import { PALETTE } from "./_helpers/workflow-fixtures";

const LOCAL = "http://boss-local/local_northgate-gateway/northgate-gateway/pull/27";

describe("6. one PR link", () => {
  it("a local change set opens BOSS's change page and is named a change", () => {
    const l = prLink(LOCAL, 27);
    expect(l.href).toBe("/changes/northgate-gateway/27");
    expect(l.href).not.toContain("boss-local");
    expect(l.external).toBe(false);
    expect(l.label).toBe("change #27");
    // The number is read from the URL when the output carries none.
    expect(prLink(LOCAL).label).toBe("change #27");
  });

  it("no view draws a PR href from the raw recorded URL", async () => {
    const fs = await import("node:fs");
    const ui = fs.readFileSync(new URL("../app/delivery-workflows-ui.tsx", import.meta.url), "utf8");
    expect(ui).not.toMatch(/href:\s*pr\b/);
    expect(ui).toContain("prLink(pr,");
    const autonomy = fs.readFileSync(new URL("../lib/autonomy.ts", import.meta.url), "utf8");
    expect(autonomy).not.toMatch(/return \{ href: pr, external: true \}/);
  });
});

describe("8. one cost wording", () => {
  it("money and what a subscription covered, never '$x ($x included)'", () => {
    expect(spendLabel(0, 0.68727)).toBe("$0.69 included");
    expect(spendLabel(0.1, 0.44)).toBe("$0.10 + $0.44 included");
    expect(spendLabel(0.1, 0)).toBe("$0.10");
    expect(chainSpend(0, 0.44)).toBe(spendLabel(0, 0.44));
  });

  it("the run report header and Run facts use it", async () => {
    const fs = await import("node:fs");
    const src = fs.readFileSync(new URL("../app/run-report-ui.tsx", import.meta.url), "utf8");
    expect(src).not.toMatch(/included\)`/);
    expect(src).toContain("spendLabel(billed, included)");
    expect(src).toContain("spendLabel(c.usd, c.included_usd ?? 0)");
  });
});

describe("5. status, log and owner agree", () => {
  const view = (step: Partial<SpecStep>) =>
    stepView({ id: "s", kind: "capability", next: [], ...step } as SpecStep, PALETTE);

  it("a notify, a merge and a report are BOSS's; a step you approve is yours", () => {
    expect(view({ id: "not_passing", binding: { capability: "notify" } }).agent.label).toBe("BOSS");
    expect(view({ id: "merge", binding: { capability: "merge" } }).agent.label).toBe("BOSS");
    expect(view({ id: "production", binding: { capability: "promote_config" },
                  approval: { mode: "manual" } }).agent.label).toBe("You");
  });

  it("a step that stood aside says 'skipped' in its log, as its node does", async () => {
    const fs = await import("node:fs");
    const src = fs.readFileSync(new URL("../app/workflows/step-run.tsx", import.meta.url), "utf8");
    expect(src).toMatch(/status === "succeeded" && data\.not_applicable === true/);
    expect(src).toContain("skipped — ");
  });
});

describe("11. words a person can read", () => {
  it("'Started <the run's name>.', never its id", async () => {
    const { startedNotice } = await import("../app/delivery-workflows-ui");
    expect(startedNotice("Lumen Pay tenant onboarding", "Onboard a config file"))
      .toBe("Started Lumen Pay tenant onboarding.");
    expect(startedNotice("", "Onboard a config file")).toBe("Started Onboard a config file.");
    expect(startedNotice(null, null)).toBe("Started.");
  });

  it("the checker line says what it found and what is left, or that it could not run", async () => {
    const { checkerWords } = await import("../app/workflows/run-work-line");
    const row = (x: Record<string, unknown>) => ({ packet: { validators: [{ id: "gwlint", ruleset: "r",
      before: 0, after_open: 0, after_waived: 0, exit: 0, evidence: "", ...x }] } }) as never;
    expect(checkerWords(row({ before: 9, after_open: 1 }))).toEqual(["gwlint: 9 found, 1 left open"]);
    expect(checkerWords(row({ before: 0, after_open: 1, error: "the validator's output is not a report" })))
      .toEqual(["gwlint couldn't run here"]);
    expect(checkerWords(row({ before: 0, after_open: 1 }))).toEqual(["gwlint: 1 open, none in the file as sent"]);
    expect(checkerWords(row({}))).toEqual(["gwlint: no findings"]);
  });
});
