"use client";

/**
 * A RUN THAT ENDED WITHOUT A REPORT (laptop re-test N-4): a failed or stopped run must never read as
 * "no open problems". It says what happened in words, the reason (the failed step's own error, from
 * S4's pipeline view of the workflow run), links the run, and offers Rerun for the same period.
 * A period with no successful report has unknown health, never healthy.
 */
import React, { useState } from "react";
import { ArrowRight, Repeat, WarningOctagon } from "@phosphor-icons/react";

import { errorLine, periodText, taskPipelineUrl, taskRunsUrl, taskUrl, type PipelineView, type TaskRun, type VigilRun } from "../../lib/vigil";
import { Btn, useHere, useVigilRead } from "./kit";
import { vgWrite } from "./write";

const STOPPED = /cancel|stop/i;

/** Did this run end without a readable report? */
export function endedWithoutReport(run: Pick<VigilRun, "status" | "available"> | null | undefined): boolean {
  return Boolean(run && run.status !== "running" && !(run.status === "complete" && run.available));
}

/** The newest real run, when it ended without a report and is newer than the last good one. */
export function newerFailure(all: VigilRun[], good: VigilRun | null): VigilRun | null {
  const newest = all.find((r) => r.status !== "running" && r.status !== "deleted") ?? null;
  if (!newest || !endedWithoutReport(newest) || newest.status === "deleted") return null;
  if (good && (good.created_at ?? "") > (newest.created_at ?? "")) return null;
  return newest;
}

/** The failed step's reason, in a line, from the pipeline view. */
const ORDER = ["scope", "collect_region", "fan_in", "validate", "impact", "render", "publish", "root_cause", "learn"];

/** The step that really failed: a FAILED (or dead-lettered) step before one that was only
 *  cancelled after it (re-test: "stopped at learn" when root cause failed), in workflow order,
 *  one with an error before one without. */
export function failureReason(pv: Pick<PipelineView, "steps"> | null | undefined): { step: string; reason: string } | null {
  const rank = (id: string) => { const i = ORDER.indexOf(id); return i < 0 ? ORDER.length : i; };
  const steps = [...(pv?.steps ?? [])].sort((a, b) => rank(a.step_id) - rank(b.step_id));
  const bad = steps.find((s) => /fail|dead/i.test(s.status) && s.last_error)
    ?? steps.find((s) => /fail|dead/i.test(s.status))
    ?? steps.find((s) => s.last_error && !/^(completed|succeeded|skipped)$/i.test(s.status))
    ?? steps.find((s) => /cancel|stop/i.test(s.status));
  if (!bad) return null;
  // One line, about 200 characters: the full text is behind the run link (run content).
  return { step: bad.step_id.replace(/_/g, " "), reason: errorLine(bad.last_error) };
}

export function FailedRun({ run, lastGood, testId = "vg-failed-run" }: { run: VigilRun; lastGood?: VigilRun | null; testId?: string }) {
  const here = useHere();
  const task = run.task_id.replace(/-dry$/, "");
  const runs = useVigilRead<{ runs: TaskRun[] }>(taskRunsUrl(task, 50), 60_000);
  const tr = (runs.data?.runs ?? []).find((x) => x.vigil_run_id === run.run_id) ?? null;
  const pipeline = useVigilRead<{ pipeline: PipelineView }>(tr ? taskPipelineUrl(task, tr.workflow_run_id) : null, 60_000);
  const why = failureReason(pipeline.data?.pipeline);
  const stopped = STOPPED.test(tr?.workflow_status ?? "") || STOPPED.test(pipeline.data?.pipeline.workflow_status ?? "");
  const [busy, setBusy] = useState(false);
  const [started, setStarted] = useState(false);
  const rerun = async () => {
    if (!run.period_start || !run.period_end) return;
    setBusy(true);
    const got = await vgWrite(`${taskUrl(task)}/rerun`, { period: { start: run.period_start, end: run.period_end } },
                              `Rerun ${periodText(run.period_start, run.period_end)}`, "POST",
                              { done: "Rerun started: the period's report comes as its next version" });
    setBusy(false);
    if (got.ok) setStarted(true);
  };
  const period = periodText(run.period_start, run.period_end);
  return (
    <section className="vg-card vg-pad vg-col vg-failed" role="alert" data-testid={testId}>
      <div className="vg-head" style={{ gap: 8 }}>
        <WarningOctagon size={18} weight="fill" color="var(--red)" aria-hidden />
        <b>The run for {period} {stopped ? "was stopped" : "failed"}: it wrote no report.</b>
      </div>
      <p className="vg-note" data-testid={`${testId}-reason`}>
        {why ? <>It stopped at <b>{why.step}</b>{why.reason ? <>: {why.reason}</> : "."} </> : stopped ? "Someone stopped it before it finished. " : ""}
        Health for this period is <b>unknown</b>, not healthy.
        {lastGood ? <> The last good report is for {periodText(lastGood.period_start, lastGood.period_end)}.</> : null}
      </p>
      <div className="vg-acts">
        {started ? <span className="vg-sub" role="status">Rerun started. It shows under Tasks while it runs.</span> : (
          <Btn icon={Repeat} primary busy={busy} permission="vigil:manage" testId={`${testId}-rerun`} onClick={rerun}
               title="Run the same period again; its report becomes the period's next version">Rerun {period}</Btn>
        )}
        <a className="button secondary vg-sm" data-testid={`${testId}-open`}
           href={here({ area: "tasks", task, run: run.run_id, wfr: tr?.workflow_run_id ?? null, view: null, problem: null })}>
          <ArrowRight size={15} aria-hidden />Open the run</a>
      </div>
    </section>
  );
}
