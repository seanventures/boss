"use client";

/**
 * RUN VIEW (wireframe screen 5; DESIGN §3.3, §7).
 *
 *   Checkout weekly health & anomaly · Dec 1–7   ● Running · 7 at once            [Workflow run]
 *   [● Scope 3 s 0 tok] › [● Collect + Detect 29/37] › [Peers + Group + Health] › … › [Root cause]
 *   Regions   Highest traffic · priority 0   ■■■■■■   6/6        (one square per region, priority order)
 *             All other regions · priority 2 ■■■■■□□  14/22 · 1 failed
 *   ▣ Data: vigil://… · 47 files · 61 MB · kept until Dec 29 · not in the database
 *
 * The steps and region lanes come from S4's pipeline view (GET /v1/vigil/tasks/{task}/runs/
 * {workflow run}/pipeline): each step's status, time, tokens and cost, and one lane per region,
 * live while the run is still writing. Pressing a step shows its evidence: its error and attempts,
 * and once the folder is sealed, the files it wrote (each opened through the API). A run S4 does
 * not show this viewer (restricted) reads as 404 and is said plainly, never hinted at.
 */
import React, { useState } from "react";
import { ArrowLeft, FlowArrow } from "@phosphor-icons/react";

import { Empty, Skeleton } from "../infra/kit";
import {
  contentReadError, fmtBytes, groupsUrl, lanesFor, lanesFromPipeline, periodText, pipelineNodes, regionsInScope, regionsUrl,
  errorLine, runCost, runFileUrl, runUrl, settingsUrl, stepsFromFiles, taskPipelineUrl, taskRunsUrl, taskUrl, workflowParams, workflowRunParams, type VigilTask,
  type PipelineView, type SettingsView, type TaskRun, type VigilGroup, type VigilRegion, type VigilRun,
} from "../../lib/vigil";
import { Btn, Card, Lanes, Pill, Pipeline, ReadError, StoreLine, useHere, useVigilRead } from "./kit";
import { NotConnected, useConnections } from "./connections";
import { ProgressHeader, RunLogPanel, useRunLog } from "./run-log";
import { useGate } from "../../components/gated";
import { HIDDEN_RUN, RunState, countsText, useRunJson, useRunManifest, useTaskNames } from "./health-home";

/** The file-derived step that holds each pipeline step's evidence once the folder is sealed. */
const EVIDENCE: Record<string, string> = {
  scope: "scope", collect_region: "collect", fan_in: "group", validate: "validate", render: "render", publish: "render",
  root_cause: "rca",
};

export function RunView({ runId, workflowRunId, taskId, projectId, onBack }: {
  runId: string | null; workflowRunId?: string | null; taskId?: string | null; projectId: string; onBack: () => void;
}) {
  const here = useHere();
  const names = useTaskNames();
  const run = useVigilRead<{ run: VigilRun }>(runId ? runUrl(runId) : null, 10_000);
  const r = run.data?.run ?? null;
  const task = taskId ?? r?.task_id?.replace(/-dry$/, "") ?? null;
  // The workflow run that made it: named in the link, else found among the task's runs.
  const taskRuns = useVigilRead<{ runs: TaskRun[] }>(task && !workflowRunId ? taskRunsUrl(task, 100) : null, 30_000);
  const wfr = workflowRunId ?? (taskRuns.data?.runs ?? []).find((x) => x.vigil_run_id === runId)?.workflow_run_id ?? null;
  const live = !r || r.status === "running";
  const pipeline = useVigilRead<{ pipeline: PipelineView }>(task && wfr ? taskPipelineUrl(task, wfr) : null, live ? 5_000 : 60_000);
  const pv = pipeline.data?.pipeline ?? null;
  const sealed = Boolean(r && r.status !== "running" && r.available);
  const manifest = useRunManifest(sealed && runId ? runId : null);
  const scope = useRunJson<unknown>(sealed && !pv ? runId : null, "scope.json");
  const regions = useVigilRead<{ regions: VigilRegion[] }>(regionsUrl(), 300_000);
  const groups = useVigilRead<{ groups: VigilGroup[] }>(groupsUrl(), 300_000);
  const settings = useVigilRead<SettingsView>(settingsUrl(), 300_000);
  const [step, setStep] = useState<string | null>(null);
  // THE RUN AS IT RUNS (operator 2026-12-12): its log, followed live, and a progress header.
  const logRunId = runId ?? pv?.vigil_run_id ?? null;
  const log = useRunLog(logRunId, live);
  const canContent = useGate("run_content:read").allowed;
  // THE PUBLISH STEP SAYS WHY (acceptance D-22): a task that publishes to Confluence with no
  // Confluence connected gets the way to connect one, not a silent skip.
  const taskDef = useVigilRead<{ task: VigilTask }>(task ? taskUrl(task) : null, 300_000);
  const conn = useConnections(projectId);
  const wantsConfluence = Boolean(taskDef.data?.task.definition?.outputs?.confluence);

  if ((runId && run.loading) || (!r && wfr && pipeline.loading)) return <Skeleton testId="vg-run-loading" />;
  if (!r && !pv) {
    const hidden = run.errorStatus === 404 || pipeline.errorStatus === 404 || (!run.error && !pipeline.error);
    return (
      <>
        <Btn icon={ArrowLeft} onClick={onBack} testId="vg-run-back" title="Back">Tasks</Btn>
        {hidden ? <Empty testId="vg-run-missing">{HIDDEN_RUN}</Empty>
          : <ReadError error={run.error ?? pipeline.error} onRetry={() => { run.refresh(); pipeline.refresh(); }} what="This run" />}
      </>
    );
  }

  const files = manifest.data?.manifest.files ?? [];
  const paths = files.map((f) => f.path);
  const tiers = Object.fromEntries((groups.data?.groups ?? []).map((g) => [g.name, g.tier]));
  const catalogue = regions.data?.regions ?? [];
  const atOnce = Number((settings.data?.effective as { parallelism?: { cap?: number } } | undefined)?.parallelism?.cap ?? 1);
  const status = r?.status ?? pv?.vigil_status ?? pv?.workflow_status ?? "running";
  const fileSteps = stepsFromFiles(paths, r?.status ?? "running");
  const counts0 = { ...(pv?.counts ?? {}), ...(r?.counts ?? {}) };
  const cost = runCost(counts0, pv?.totals);
  const nodes = pv ? pipelineNodes({ ...pv, counts: counts0 }) : fileSteps.map((s) => ({
    key: s.key as string, name: s.name, state: s.state, model: s.model, tok: s.tok, error: null as string | null, attempts: 0,
    meta: s.files.length ? `${s.files.length} file${s.files.length === 1 ? "" : "s"}` : s.state === "todo" && status === "complete" ? "not run" : "—",
    count: undefined as string | undefined,
  }));
  const lanes = pv ? lanesFromPipeline(pv.lanes, catalogue, tiers)
    : lanesFor(regionsInScope(scope.data, paths, catalogue), paths, tiers, r?.status ?? "running", atOnce);
  const notCollected: { region: string | null; reason: string | null }[] = pv
    ? pv.lanes.filter((l) => /fail|not_collected/i.test(l.status)).map((l) => ({ region: l.region, reason: l.reason }))
    : lanes.flatMap((l) => l.regions.filter((x) => x.state === "failed").map((x) => ({ region: x.key, reason: null })));
  const shown = step ? nodes.find((n) => n.key === step) ?? null : null;
  const evidence = shown ? fileSteps.find((s) => s.key === (EVIDENCE[shown.key] ?? shown.key)) ?? null : null;
  const counts = r?.counts ?? pv?.counts ?? {};
  const title = names[task ?? ""] ?? "Run";

  return (
    <div className="vg-col" data-testid="vg-run">
      <div className="vg-head">
        <Btn icon={ArrowLeft} onClick={onBack} testId="vg-run-back" title="Back">Tasks</Btn>
        <h2 className="vg-h3" style={{ fontSize: "1.05rem" }}>{title}{r ? ` · ${periodText(r.period_start, r.period_end)}` : ""}</h2>
        {r ? <RunState run={r} /> : <Pill tone="info">{status}</Pill>}
        {status === "running" && pv?.lanes.length ? <Pill tone="info">Active regions · {pv.lanes.filter((lane) => lane.status === "running").length}</Pill> : null}
        {pv?.dry_run ? <Pill tone="mut">Dry run</Pill> : null}
        <span className="vg-sub" data-testid="vg-run-totals">{r ? `v${r.version} · ` : ""}{status === "complete" ? countsText(counts) : "—"}
          {pv || cost.usd ? ` · ${cost.tokens.toLocaleString("en-US")} tokens · $${cost.usd.toFixed(2)}` : ""}</span>
        <span className="vg-spacer" />
        {r && runId && r.status === "complete" && r.task_id.endsWith("-dry") ? (
          <a className="button secondary vg-sm" data-testid="vg-run-problems" href={here({ area: "health", view: "problems", run: runId, task: null, problem: null, wfr: null })}
             title="What this preview found, problem by problem (no agent check in a preview)">Problems</a>
        ) : null}
        {r?.project_id ? (
          <a className="button secondary vg-sm" data-testid="vg-run-workflow" href={here(workflowParams(r.project_id))}
             title="The workflow this run followed: its steps, versions and runs (Operations project)"><FlowArrow size={15} aria-hidden />View workflow</a>
        ) : null}
        {wfr ? (
          <a className="button secondary vg-sm" data-testid="vg-run-workflow-run"
             href={here(r?.project_id ? workflowRunParams(r.project_id, wfr) : { area: "delivery_workflows", wfr, view: null, run: null, task: null })}
             title={`This exact run in Workflows (${wfr}): every step, its inputs and outputs`}><FlowArrow size={15} aria-hidden />Workflow run</a>
        ) : null}
      </div>
      <ReadError error={pipeline.errorStatus === 404 ? null : pipeline.error} onRetry={pipeline.refresh} what="The run's steps" />
      <ReadError error={contentReadError(manifest.errorStatus, manifest.error)} onRetry={manifest.refresh} what="This run's files" />
      <ProgressHeader pv={pv} log={log.lines} live={live} cost={cost} />
      {logRunId ? <RunLogPanel state={log} /> : null}
      <Pipeline nodes={nodes} selected={step} onSelect={(k) => setStep((cur) => (cur === k ? null : k))} />
      {wantsConfluence && conn.docs === 0 ? (
        <NotConnected what="Confluence" testId="vg-run-no-confluence" focus="documents"
                      means="This task publishes to Confluence, so the Publish step has nowhere to send the report; it stays in Health & Reports." />
      ) : null}
      {shown ? (
        <Card title={`${shown.name}: evidence`} sub={shown.model ? "may call a model" : "no model"} testId="vg-run-evidence">
          {shown.error ? (
            <p className="vg-err" role="alert" data-testid="vg-run-step-error" title={canContent ? undefined : "The full text needs permission to read run content"}>
              {canContent ? shown.error : errorLine(shown.error)}</p>
          ) : null}
          {shown.attempts > 1 ? <p className="vg-note">{shown.attempts} attempts.</p> : null}
          {evidence?.files.length && runId ? (
            <div className="vg-tags">
              {evidence.files.slice(0, 60).map((p) => {
                const f = files.find((x) => x.path === p);
                return <a key={p} className="vg-tag" href={runFileUrl(runId, p)} target="_blank" rel="noreferrer"
                          title={f ? `${fmtBytes(f.bytes)} · sha256 ${f.sha256.slice(0, 12)}…` : p}>{p}</a>;
              })}
              {evidence.files.length > 60 ? <span className="vg-tag">+{evidence.files.length - 60} more</span> : null}
            </div>
          ) : <p className="vg-note">{sealed ? "This step wrote no files in this run." : "Its files can be opened once the run is sealed."}</p>}
        </Card>
      ) : null}
      <Card title="Regions" testId="vg-run-regions">
        {lanes.length ? <Lanes lanes={lanes} /> : <p className="vg-note">The regions show once the run has scoped them.</p>}
        {notCollected.length ? (
          <p className="vg-note">{notCollected.slice(0, 3).map((l) => `${l.region ?? "a region"}${l.reason ? ` (${l.reason})` : ""}`).join(", ")}
            {notCollected.length > 3 ? ` and ${notCollected.length - 3} more` : ""}: not collected. Their health shows as Unknown, never healthy.</p>
        ) : null}
      </Card>
      {r ? <StoreLine run={r} /> : null}
    </div>
  );
}
