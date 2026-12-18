"use client";

/**
 * THE BUILT-IN SAMPLE TASK (BOSSAPP-1689): "Sample: weekly health from a dashboard", one supported
 * task a team can compare its own setup against. Read-only: its task definition (JSON), trigger,
 * the workflow and its steps, and what the report shows on the demo fleet. "Use this sample" makes
 * a real task from it (POST /v1/vigil/sample-task/use) and opens it. `?sample=1` opens the sheet
 * (Getting started links here). The same story in prose: docs/product/VIGIL_SAMPLE_TASK.md.
 */
import React, { useState } from "react";
import { useSearchParams } from "next/navigation";
import { BookOpen, Copy, FlowArrow } from "@phosphor-icons/react";

import { Sheet } from "../infra/kit";
import { sampleTaskUrl, workflowParams, type SampleTask } from "../../lib/vigil";
import { Btn, Card, Pill, ReadError, useHere, useVigilRead } from "./kit";
import { vgWrite } from "./write";
import { gettingStartedUrl, opsProject, type GettingStartedView } from "./getting-started";

const DOC_URL = "https://github.com/seanventures/boss/blob/main/docs/product/VIGIL_SAMPLE_TASK.md";

/** The Samples card on Tasks: the sample, View, and Use this sample. */
export function SampleTaskCard({ opsProjectId = null, onUsed }: { opsProjectId?: string | null; onUsed: (taskId: string) => void }) {
  const sp = useSearchParams();
  const [open, setOpen] = useState(sp?.get("sample") === "1");
  const got = useVigilRead<{ sample: SampleTask }>(sampleTaskUrl(), 600_000);
  const sample = got.data?.sample;
  // The Operations project (where the workflow lives) when no task names it yet.
  const gs = useVigilRead<GettingStartedView>(opsProjectId ? null : gettingStartedUrl(), 300_000);
  const ops = opsProjectId ?? opsProject(gs.data)?.project_id ?? null;
  return (
    <Card title="Samples" sub="built-in and read-only; use one to make a real task you can change" testId="vg-samples">
      <ReadError error={got.error} onRetry={got.refresh} what="The sample task" />
      {sample ? (
        <div className="vg-head" style={{ gap: 8 }} data-testid="vg-sample-row">
          <b>{sample.name}</b>
          <Pill tone="mut">Built-in · read-only</Pill>
          <span className="vg-s" style={{ flex: "1 1 240px" }}>{sample.summary}</span>
          <Btn icon={BookOpen} testId="vg-sample-view" onClick={() => setOpen(true)}>View</Btn>
          <UseSample onUsed={onUsed} />
        </div>
      ) : null}
      {open && sample ? <SampleSheet sample={sample} opsProjectId={ops} onClose={() => setOpen(false)} onUsed={onUsed} /> : null}
    </Card>
  );
}

function UseSample({ onUsed, primary = false }: { onUsed: (taskId: string) => void; primary?: boolean }) {
  const [busy, setBusy] = useState(false);
  const use = async () => {
    setBusy(true);
    const got = await vgWrite<{ task: { id: string }; created: boolean }>("/v1/vigil/sample-task/use", {}, "Use this sample", "POST",
                                                                        { done: "Made a task from the sample: it is yours to change" });
    setBusy(false);
    if (got.ok && got.body?.task?.id) onUsed(got.body.task.id);
  };
  return (
    <Btn icon={Copy} primary={primary} permission="vigil:manage" busy={busy} testId={primary ? "vg-sample-use-sheet" : "vg-sample-use"}
         title="Make a real task from this sample (adds the demo regions, the neutral groups, a source and the dashboard if missing)"
         onClick={use}>Use this sample</Btn>
  );
}

function SampleSheet({ sample, opsProjectId, onClose, onUsed }: {
  sample: SampleTask; opsProjectId: string | null; onClose: () => void; onUsed: (taskId: string) => void;
}) {
  const here = useHere();
  const list = (items: string[], testId: string) => (
    <ul className="vg-col" style={{ gap: 2, margin: 0, paddingLeft: 18 }} data-testid={testId}>
      {items.map((x) => <li key={x} className="vg-s">{x}</li>)}
    </ul>
  );
  return (
    <Sheet title={sample.name} testId="vg-sample-sheet" onClose={onClose} wide>
      <div className="vg-col" style={{ gap: 12 }}>
        <p className="vg-note">{sample.summary} Built-in and read-only: <b>Use this sample</b> makes a real task from it, which you can then change.
          Needs: {sample.needs.join("; ")}.</p>
        <div className="vg-acts">
          <UseSample onUsed={onUsed} primary />
          {opsProjectId ? (
            <a className="button secondary vg-sm" data-testid="vg-sample-workflow" href={here(workflowParams(opsProjectId, sample.workflow.key))}>
              <FlowArrow size={15} aria-hidden />View workflow</a>
          ) : null}
          <a className="button secondary vg-sm" href={DOC_URL} target="_blank" rel="noreferrer" data-testid="vg-sample-doc">
            <BookOpen size={15} aria-hidden />The guide</a>
        </div>
        <section className="vg-col" style={{ gap: 4 }}>
          <b>Task definition</b>
          <span className="vg-s">The task Use this sample creates, as it is saved; the two ids are filled in when you use it.</span>
          <pre className="vg-mono" data-testid="vg-sample-definition" style={{ fontSize: 12, overflowX: "auto", margin: 0 }}>
            {JSON.stringify(sample.definition, null, 2)}</pre>
        </section>
        <section className="vg-col" style={{ gap: 4 }} data-testid="vg-sample-trigger">
          <b>Trigger</b>
          <span className="vg-s">{sample.trigger.schedule}</span>
          <span className="vg-s">{sample.trigger.run_now}</span>
          <span className="vg-s vg-mono">{sample.trigger.api.join(" · ")}</span>
        </section>
        <section className="vg-col" style={{ gap: 4 }}>
          <b>Workflow: {sample.workflow.name}</b>
          <span className="vg-s">In the {sample.workflow.project} project ({sample.workflow.key}). Each run of the task is one run of it; the
            task's Runs list links each to its workflow run.</span>
          <ol className="vg-col" style={{ gap: 2, margin: 0, paddingLeft: 18 }} data-testid="vg-sample-steps">
            {sample.workflow.steps.map((st) => <li key={st.id} className="vg-s"><span className="vg-mono">{st.id}</span> · {st.capability}</li>)}
          </ol>
        </section>
        <section className="vg-col" style={{ gap: 4 }}>
          <b>What the report shows on the demo fleet</b>
          <span className="vg-s">Threshold breaches</span>{list(sample.expected.threshold_breaches, "vg-sample-breaches")}
          <span className="vg-s">Problems</span>{list(sample.expected.problems, "vg-sample-problems")}
          <span className="vg-s">Pattern shifts</span>{list(sample.expected.pattern_shifts, "vg-sample-shifts")}
          <span className="vg-s">Not reported</span>{list(sample.expected.not_reported, "vg-sample-not")}
        </section>
      </div>
    </Sheet>
  );
}
