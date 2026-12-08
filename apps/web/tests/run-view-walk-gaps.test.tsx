// @vitest-environment happy-dom
/**
 * THE RUN VIEW INSIDE RUNS (UI walk 2026-12-07, P-9, partly fixed): Retry and Skip had icons but
 * no tooltip, and raw `crun_…` / `wfr_…` ids were still in the text. Every Retry and Skip (the
 * row buttons and the confirms) says what it does, with its icon; a disabled one says why; and
 * no visible reason on the run view — the stop reason, a blocked line, a step's error — shows a
 * raw id.
 */
import React from "react";
import { afterEach, describe, expect, it } from "vitest";

import { $, cleanup, click, render, type } from "./_helpers/kit-render";
import { FailedStepActions, type RunAction, type RunStep } from "../app/delivery-workflows-ui";
import { StopReason } from "../app/workflows/stop-reason";
import { codeOnly } from "./_helpers/source";

const step = { step_id: "build", kind: "capability", status: "failed", capability: "build" } as unknown as RunStep;
const retry: RunAction = { key: "retry_step", step_id: "build", label: "Try Build again", enabled: true, reason: null };
const skip: RunAction = { key: "skip_step", step_id: "build", label: "Skip and proceed", enabled: true, reason: null };

afterEach(() => cleanup());

describe("P-9: Retry and Skip say what they do", () => {
  it("each enabled button has its icon and a tooltip naming what it does", async () => {
    await render(<FailedStepActions step={step} busy={null} actions={{ retry, skip }} onRetry={() => {}} onSkip={() => {}} />);
    const r = $('[data-testid="dw-step-retry"]')!;
    const s = $('[data-testid="dw-step-skip"]')!;
    expect(r.querySelector("svg")).not.toBeNull();
    expect(s.querySelector("svg")).not.toBeNull();
    expect(r.getAttribute("title")).toMatch(/again/i);
    expect(s.getAttribute("title")).toMatch(/skipped/i);
  });

  it("a disabled button says why", async () => {
    await render(<FailedStepActions step={step} busy={null}
                                    actions={{ retry: { ...retry, enabled: false, reason: "the run was cancelled" }, skip: { ...skip, enabled: false, reason: "" } }}
                                    onRetry={() => {}} onSkip={() => {}} />);
    expect($('[data-testid="dw-step-retry"]')!.getAttribute("title")).toBe("the run was cancelled");
    expect($('[data-testid="dw-step-skip"]')!.getAttribute("title")).toBe("Not available now");
  });

  it("the confirms carry their icon and a tooltip too", async () => {
    await render(<FailedStepActions step={step} busy={null} actions={{ retry, skip }} onRetry={() => {}} onSkip={() => {}} />);
    await click('[data-testid="dw-step-retry"]');
    const confirm = $('[data-testid="dw-step-retry-confirm"]')!;
    expect(confirm.querySelector("svg")).not.toBeNull();
    expect(confirm.getAttribute("title")).toBeTruthy();
    cleanup();
    await render(<FailedStepActions step={step} busy={null} actions={{ retry, skip }} onRetry={() => {}} onSkip={() => {}} />);
    await click('[data-testid="dw-step-skip"]');
    await type('[data-testid="dw-step-skip-reason"]', "not needed here");
    const ok = $('[data-testid="dw-step-skip-confirm"]')!;
    expect(ok.querySelector("svg")).not.toBeNull();
    expect(ok.getAttribute("title")).toMatch(/carry on/);
  });
});

describe("P-9: no raw id in the run view's text", () => {
  it("the stop reason shortens build and run ids", async () => {
    await render(<StopReason text="Stopped at Build: crun_ad50ce9f01e14534b230 failed in wfr_1e86613cedad4cdcaa6d. More words here." />);
    const text = $('[data-testid="dw-run-stop-reason"]')!.textContent ?? "";
    expect(text).not.toMatch(/crun_|wfr_/);
    expect(text).toContain("build ad50ce9f");
  });

  it("the blocked line and a step's error go through the same tidy", () => {
    const UI = codeOnly("app/delivery-workflows-ui.tsx");
    expect(UI).toContain(": tidyIds(run.blocked_reason)}");
    expect(UI).toContain("{tidyIds(step.error)}");
    expect(codeOnly("app/workflows/run-inspector.tsx")).toContain("{tidyIds(step.error)}");
  });
});
