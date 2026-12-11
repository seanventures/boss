"use client";

/**
 * RUN VIEW (wireframe screen 5; DESIGN §3.3, §7).
 *
 *   Checkout weekly health & anomaly · Dec 1–7   ● Running · 7 at once            [Rerun a period]
 *   [● Scope 3 s 37 regions 0 tok] › [● Collect + Detect 29/37] › [Peers + Group] › … › [Root cause max 3]
 *   Regions   Big-6 · tier 0   ■■■■■■   6/6        (one square per region, tier order)
 *             Standard · tier 2 ■■■■■□□  14/22 · 1 failed
 *   ▣ Data: vigil://… · 47 files · 61 MB · kept until Dec 29 · not in the database
 *
 * Every state here is read from what the run wrote to its folder (the sealed manifest), so it
 * shows exactly what exists: a step with files is done, a region with collected files is done.
 * Pressing a step shows its evidence: the files it wrote, each opened through the API.
 */
import React, { useState } from "react";
import { ArrowLeft } from "@phosphor-icons/react";

import { Empty, Skeleton } from "../infra/kit";
import {
  contentReadError, fmtBytes, groupsUrl, lanesFor, periodText, regionsInScope, regionsUrl, runFileUrl, runUrl, settingsUrl, stepsFromFiles,
  type SettingsView, type StepKey, type VigilGroup, type VigilRegion, type VigilRun,
} from "../../lib/vigil";
import { Btn, Card, Lanes, Pill, Pipeline, ReadError, StoreLine, useVigilRead } from "./kit";
import { HIDDEN_RUN, RunState, countsText, useRunJson, useRunManifest, useTaskNames } from "./health-home";

export function RunView({ runId, onBack }: { runId: string; projectId: string; onBack: () => void }) {
  const run = useVigilRead<{ run: VigilRun }>(runUrl(runId), 10_000);
  const r = run.data?.run ?? null;
  const sealed = r && r.status !== "running" && r.available;
  const manifest = useRunManifest(sealed ? runId : null);
  const scope = useRunJson<unknown>(sealed ? runId : null, "scope.json");
  const regions = useVigilRead<{ regions: VigilRegion[] }>(regionsUrl(), 300_000);
  const groups = useVigilRead<{ groups: VigilGroup[] }>(groupsUrl(), 300_000);
  const settings = useVigilRead<SettingsView>(settingsUrl(), 300_000);
  const [step, setStep] = useState<StepKey | null>(null);
  const names = useTaskNames();
  if (run.loading) return <Skeleton testId="vg-run-loading" />;
  if (!r) {
    return (
      <>
        <Btn icon={ArrowLeft} onClick={onBack} testId="vg-run-back" title="Back">Tasks</Btn>
        {run.errorStatus === 404 || !run.error ? <Empty testId="vg-run-missing">{HIDDEN_RUN}</Empty>
          : <ReadError error={run.error} onRetry={run.refresh} what="This run" />}
      </>
    );
  }

  const files = manifest.data?.manifest.files ?? [];
  const paths = files.map((f) => f.path);
  const steps = stepsFromFiles(paths, r.status);
  const atOnce = Number((settings.data?.effective as { parallelism?: { cap?: number } } | undefined)?.parallelism?.cap ?? 1);
  const inScope = regionsInScope(scope.data, paths, regions.data?.regions ?? []);
  const tiers = Object.fromEntries((groups.data?.groups ?? []).map((g) => [g.name, g.tier]));
  const lanes = lanesFor(inScope, paths, tiers, r.status, atOnce);
  const failed = lanes.flatMap((l) => l.regions.filter((x) => x.state === "failed").map((x) => x.key));
  const shown = step ? steps.find((s) => s.key === step) : null;

  return (
    <div className="vg-col" data-testid="vg-run">
      <div className="vg-head">
        <Btn icon={ArrowLeft} onClick={onBack} testId="vg-run-back" title="Back">Tasks</Btn>
        <h2 className="vg-h3" style={{ fontSize: "1.05rem" }}>{names[r.task_id] ?? "Run"} · {periodText(r.period_start, r.period_end)}</h2>
        <RunState run={r} />
        {r.status === "running" ? <Pill tone="info">up to {atOnce} at once</Pill> : null}
        <span className="vg-sub">v{r.version} · {countsText(r.counts)}</span>
      </div>
      {r.status === "running" ? (
        <p className="vg-note">This run is still writing. Its files can be read once it is sealed; the steps fill in then.</p>
      ) : null}
      <ReadError error={contentReadError(manifest.errorStatus, manifest.error)} onRetry={manifest.refresh} what="This run's files" />
      <Pipeline nodes={steps.map((s) => ({
        key: s.key, name: s.name, state: s.state, model: s.model, tok: s.tok,
        meta: s.files.length ? `${s.files.length} file${s.files.length === 1 ? "" : "s"}` : s.state === "todo" && r.status === "complete" ? "not run" : "—",
        count: s.key === "collect" && inScope.length ? `${inScope.length - failed.length} / ${inScope.length} regions`
          : s.key === "scope" && inScope.length ? `${inScope.length} regions` : undefined,
      }))} selected={step} onSelect={(k) => setStep((cur) => (cur === k ? null : k as StepKey))} />
      {shown ? (
        <Card title={`${shown.name}: evidence`} sub={shown.model ? "may call a model" : "no model"} testId="vg-run-evidence">
          {shown.files.length ? (
            <div className="vg-tags">
              {shown.files.slice(0, 60).map((p) => {
                const f = files.find((x) => x.path === p);
                return <a key={p} className="vg-tag" href={runFileUrl(r.run_id, p)} target="_blank" rel="noreferrer"
                          title={f ? `${fmtBytes(f.bytes)} · sha256 ${f.sha256.slice(0, 12)}…` : p}>{p}</a>;
              })}
              {shown.files.length > 60 ? <span className="vg-tag">+{shown.files.length - 60} more</span> : null}
            </div>
          ) : <p className="vg-note">This step wrote nothing in this run.</p>}
        </Card>
      ) : null}
      <Card title="Regions" testId="vg-run-regions">
        {lanes.length ? <Lanes lanes={lanes} /> : <p className="vg-note">{sealed ? "This run names no regions." : "The regions show once the run is sealed."}</p>}
        {failed.length ? (
          <p className="vg-note">{failed.slice(0, 3).join(", ")}{failed.length > 3 ? ` and ${failed.length - 3} more` : ""}: not collected. Their health shows as Unknown, never healthy.</p>
        ) : null}
      </Card>
      {manifest.loading && sealed ? <Skeleton testId="vg-run-files-loading" /> : null}
      <StoreLine run={r} />
    </div>
  );
}
