// @vitest-environment happy-dom
/**
 * A FINISHED RUN READS RIGHT ON CAMERA (the config-onboarding run that ended rejected, recorded for
 * the second demo video). Each rule is a class, said once in lib and held here:
 *
 *   1. an ended run (rejected, failed, cancelled) asks nobody for anything: its still-open change
 *      is never "Your move: Merge change #26";
 *   3. no verdict is "Not checked", never "Not accepted";
 *   4. the step log is sentences: no "Model call: model call failed", "Turn Tool Result Bash", "Db";
 *   6. a finding's title is what it says: no "FINDING: HIGH Makefile:40", no count line.
 */
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { $, mount, unmount } from "./_helpers/live-render";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ refresh: vi.fn(), push: vi.fn(), replace: vi.fn() }),
  useSearchParams: () => new URLSearchParams(window.location.search),
  usePathname: () => "/",
}));
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
beforeEach(() => { vi.stubGlobal("fetch", vi.fn(async () => new Response("{}", { status: 404 }))); });
afterEach(() => { unmount(); vi.unstubAllGlobals(); });

const PR = "http://boss-local/local_ng/gateway/pull/26";
const RAW = {
  id: "wfr_lumen", label: "Lumen Pay tenant onboarding", kind: "feature", age: "5m", agents: [], stages: [], cost_usd: 0,
  attempts: [], state: "needs_you", action_label: "Merge", status: "rejected",
  links: { decision: "?project_id=ng&area=decisions&decision=dec_7", workflow_run: "", build: "", deploy: "", preview: "",
           pr: { number: 26, external_url: PR }, merge_pr: { number: 26, external_url: PR }, merged_pr: null },
};

describe("1. an ended run asks nobody for anything", () => {
  it("rejected, failed, cancelled: no next step, no 'Your move' on the run screen", async () => {
    const { parseWorkItem } = await import("../lib/project-experience");
    const { workNextStep } = await import("../lib/work-next-step");
    const { RunWorkLineView } = await import("../app/workflows/run-work-line");
    for (const status of ["rejected", "failed", "cancelled"]) {
      const w = parseWorkItem({ ...RAW, status });
      expect(workNextStep(w)).toBeNull();
      await mount(<RunWorkLineView w={w} deployments={null} />);
      expect($('[data-testid="rwl-move"]')).toBeNull();
      unmount();
    }
    // The same change on a run still waiting is the person's merge.
    const live = parseWorkItem({ ...RAW, status: "waiting" });
    expect(workNextStep(live)?.label).toBe("Merge change #26");
  });
});

describe("3. no verdict is Not checked", () => {
  it("a banner with no verdict, or a skipped one, reads Not checked in amber", async () => {
    const { parseBanner, verdictWord, verdictTone } = await import("../lib/acceptance");
    for (const verdict of ["", "skipped", "not_run", undefined]) {
      const b = parseBanner({ verdict, accepted: false });
      expect(verdictWord(b)).toBe("Not checked");
      expect(verdictTone(b)).toBe("amber");
    }
    expect(verdictWord(parseBanner({ verdict: "not_met", accepted: false }))).toBe("Not accepted");
    expect(verdictWord(parseBanner({ verdict: "met", accepted: true }))).toBe("Accepted");
  });
});

describe("4. the step log is sentences", () => {
  it("the real rows of the onboarding run's Fix step", async () => {
    const { stepLogSentence } = await import("../app/workflows/step-run");
    const failedCall = stepLogSentence({ source: "llm_call", kind: "llm.model_call", level: "error", title: "Llm Model Call",
      data: { stage: "model_call", ok: false, error: "claude CLI exited 1: {\"type\":\"result\",\"is_error\":true}" } });
    expect(failedCall).toBe("A model call failed (claude CLI exited 1)");
    const tool = stepLogSentence({ source: "agent_turn", kind: "turn.tool_result.Bash", level: "error", title: "Turn Tool Result Bash",
      body: "Exit code 5\ncurl: (5) Could not resolve proxy: egress\n000", data: { stage: "implement", tool: "Bash" } });
    expect(tool).toBe("Implement: a shell command failed — curl: (5) Could not resolve proxy: egress");
    const db = stepLogSentence({ source: "app_log", kind: "log.db", level: "warn", title: "Log Db",
      data: { logger: "db", message: "model_routing.create_embeddings cannot run inside a written database transaction" } });
    expect(db).toBe("Database: model_routing.create_embeddings cannot run inside a written database transaction");
    const svc = stepLogSentence({ source: "app_log", kind: "log.governed_code_task_service", level: "warn", title: "Log Governed Code Task Service",
      data: { logger: "governed_code_task_service", message: "code_task.fix_round_changed_nothing run=crun_5f round=1" } });
    expect(svc).toBe("The fix round made no changes");
    // The logger as the laptop's process wrote it (video 2, run 6): a module path, said plainly.
    expect(stepLogSentence({ source: "app_log", kind: "log.x", level: "warn", title: "x",
      data: { logger: "boss_engine.services.governed_code_task_service",
              message: "code_task.fix_round_changed_nothing run=crun_2caf round=1" } }))
      .toBe("The fix round made no changes");
    expect(stepLogSentence({ source: "app_log", kind: "log.x", level: "warn", title: "x",
      data: { logger: "boss_engine.services.governed_code_task_service", message: "sandbox ready late" } }))
      .toBe("Build runner: sandbox ready late");
    expect(stepLogSentence({ source: "event", kind: "code_task.pr_opened_with_checks_failing", level: "error",
      title: "Code Task Pr Opened With Checks Failing", data: {} })).toBe("PR opened with checks failing");
    // A tool call that went fine, and the prompt itself, are not log lines.
    expect(stepLogSentence({ source: "agent_turn", kind: "turn.tool_result.Bash", level: "info", title: "x", data: {} })).toBeNull();
    expect(stepLogSentence({ source: "agent_turn", kind: "turn.prompt", level: "warn", title: "Turn Prompt", data: {} })).toBeNull();
    // A named stage still leads a model call.
    expect(stepLogSentence({ source: "llm_call", kind: "llm.plan", level: "info", title: "x", data: { stage: "plan", ok: true } }))
      .toBe("Plan: model call");
    for (const s of [failedCall, tool, db, svc]) expect(s).not.toMatch(/Turn Tool|Log Db|Model call: model call|Boss engine/);
  });

  it("BOSS's undone edit is one plain line, never a hunk id or a file (video 2, run 7)", async () => {
    const { stepLogSentence } = await import("../app/workflows/step-run");
    const said = stepLogSentence({ source: "event", kind: "code_task.unexplained_changes_reverted", level: "info",
      title: "Code Task Unexplained Changes Reverted",
      data: { sentence: "BOSS undid 1 unrequested edit to the partner's file (a quote change on /v1/payments)",
              reverted: [{ hunk: "h-02", line: 9 }] } });
    expect(said).toBe("BOSS undid 1 unrequested edit to the partner's file (a quote change on /v1/payments)");
    expect(said).not.toMatch(/h-0|\.ya?ml|\.py/);
  });

  it("an agent tool's raw error tags and git's own-file warnings never reach the log (video 2, laptop run 4)", async () => {
    const { stepLogSentence } = await import("../app/workflows/step-run");
    const search = stepLogSentence({ source: "agent_turn", kind: "turn.tool_result.Grep", level: "error", title: "x",
      body: "<tool_use_error>Path does not exist: cmd/gwlint. Note: your current working directory is /var/lib/boss/sandboxes/x</tool_use_error>",
      data: { stage: "solo", tool: "Grep" } });
    expect(search).toBe("Solo: a code search failed — no such path: cmd/gwlint");
    // git's warning about its own exclude file: dropped; a warned line with only that is no line.
    expect(stepLogSentence({ source: "agent_turn", kind: "turn.tool_result.Bash", level: "warn", title: "x",
      body: "warning: unable to access '.git/info/exclude': Permission denied\nOn branch main",
      data: { stage: "solo", tool: "Bash" } })).toBeNull();
    // A failed command says its own error, not git's warning before it.
    expect(stepLogSentence({ source: "agent_turn", kind: "turn.tool_result.Bash", level: "error", title: "x",
      body: "Exit code 1\nwarning: unable to access '.git/info/exclude': Permission denied\ngo: cannot find main module",
      data: { stage: "solo", tool: "Bash" } })).toBe("Solo: a shell command failed — go: cannot find main module");
    // git asked for a file at a commit without it (laptop run 10): the file in words, no hash.
    const gitShow = stepLogSentence({ source: "agent_turn", kind: "turn.tool_result.Bash", level: "error", title: "x",
      body: "Exit code 128\nfatal: path 'config/tenants/lumen-pay.yaml' exists on disk, but not in '8cd43a99dc5121276ab0c1d2e3f40516273849ab'",
      data: { stage: "review_panel", tool: "Bash" } });
    expect(gitShow).toBe("Review panel: a shell command failed — config/tenants/lumen-pay.yaml is not in that commit");
    expect(gitShow).not.toMatch(/fatal|[0-9a-f]{12}/);
  });
});

describe("6. a finding's title is what it says", () => {
  it("protocol prefixes, severity tokens and anchors are not titles; a count line is not a finding", async () => {
    const { findingTitle, parseFinding } = await import("../lib/acceptance");
    const body = "FINDING: HIGH Makefile:40 — After promotion, production verifies JWTs against staging’s JWKS. With b";
    const f = parseFinding({ id: "f1", number: 7, title: "FINDING: HIGH Makefile:40", body, severity: "blocker", status: "open" });
    expect(f.title).toBe("After promotion, production verifies JWTs against staging’s JWKS. With b");
    expect(findingTitle("Must-haves: 0 met, 0 partial, 30 missing")).toBe("30 of 30 must-haves not met");
    expect(findingTitle("**FINDING: MINOR inventory/rules.py:8** — the tiers are ordered smallest-first [new]"))
      .toBe("The tiers are ordered smallest-first");
    expect(findingTitle("Makefile run-staging runs docker compose")).toBe("Makefile run-staging runs docker compose");
  });
});
