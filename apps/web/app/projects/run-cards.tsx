"use client";

/**
 * THE PROJECT PAGE'S ONE-PRESS JOBS (BOSSAPP-1575, wireframes W1, W1b, W4b):
 *
 *   LastGoodRunCard   the newest run that finished green, as its step lane, PR and time; Open run
 *                     is one press (the Runs tab, in place). No good run: "No run has succeeded
 *                     yet" and where the latest one stopped, with Open the run and Why it failed.
 *   BuildChip         the app's latest build as a dot and words (running · waiting for you ·
 *                     failed · passing); one press opens the build cockpit as a drawer here.
 *   CockpitDrawer     the Code Tasks cockpit (factory/cockpit.tsx), unchanged, inside the
 *                     project: `drawer=cockpit:<build id>`. The full cockpit is one link away.
 *   ChangeButton      the one primary action: the New work composer on this page (N).
 */
import React from "react";
import { ArrowSquareOut, CheckCircle, GitPullRequest, Hammer, Hourglass, Info, PencilSimple } from "@phosphor-icons/react";

import { GatedButton } from "../../components/gated";
import { PX_PATHS, parseRuns, pxHref, tookWords, usePxRead, workWhen, writePxUrl, type Runs, type WorkItem, type WorkState } from "../../lib/project-experience";
import { rootBuildOf } from "../../lib/work-links";
import { FX_RUNS } from "../../lib/project-experience-fixtures";
import { Cockpit } from "../factory/cockpit";
import { CardFailed, Drawer, Ico, Tag } from "./kit";
import { RunLane, openRun, stoppedWords } from "./tab-runs";
import type { PxCtx } from "./project-page";

// ── the build ────────────────────────────────────────────────────────────────────────────────

export type LatestBuild = { id: string; work_id: string; label: string; state: WorkState; when: string };

/** The project's latest build: the newest piece of work that has one (Work's own rows). */
export function latestBuild(items: WorkItem[] | null | undefined): LatestBuild | null {
  for (const w of items ?? []) {
    if (w.origin === "ticket_import" || w.state === "planned") continue;
    const b = rootBuildOf(w);
    if (b?.id) return { id: b.id, work_id: w.id, label: w.label, state: w.state, when: workWhen(w) };
  }
  return null;
}

export const BUILD_WORDS: Record<WorkState, string> = {
  running: "running", stalled: "stalled", needs_you: "waiting for you", failed: "failed", done: "passing", planned: "queued",
};
const BUILD_DOT: Record<WorkState, string | undefined> = {
  running: "now", stalled: "you", needs_you: "you", failed: "bad", done: "done", planned: undefined,
};

export function buildChipWords(b: LatestBuild | null): string {
  return b ? `Build · ${BUILD_WORDS[b.state]}` : "No build yet";
}

/** One press: the latest build's cockpit, as a drawer on this page. No build yet: Change starts one. */
export function BuildChip({ ctx, testid = "px-build-chip", size }: { ctx: PxCtx; testid?: string; size?: "s" | "l" }) {
  const b = latestBuild(ctx.work?.items);
  if (!b) {
    return (
      <button type="button" className="px-btn" data-size={size} data-testid={testid} data-state="none"
              title="Nothing is built yet: Change describes it and BOSS builds it" onClick={() => ctx.newWork?.()}>
        <Hammer size={14} aria-hidden />{buildChipWords(null)}</button>
    );
  }
  return (
    <button type="button" className="px-btn" data-size={size} data-testid={testid} data-state={b.state}
            title={`${b.label} · ${BUILD_WORDS[b.state]}${b.when ? ` · ${b.when}` : ""} — opens the build cockpit here`}
            onClick={() => ctx.open("cockpit", b.id)}>
      <Hammer size={14} aria-hidden />
      <span className="px-dot" data-round data-s={BUILD_DOT[b.state]} aria-hidden />
      {buildChipWords(b)}
    </button>
  );
}

/** The one primary action (G1): Change — the New work composer, here; N anywhere on the page. */
export function ChangeButton({ ctx, testid, size = "l" }: { ctx: PxCtx; testid: string; size?: "s" | "l" }) {
  return (
    <GatedButton permission="workflow_run:start" projectId={ctx.projectId} className="px-btn" data-kind="primary" data-size={size} data-testid={testid}
                 title="Change: describe a feature, a bug or paste a ticket — BOSS builds it (N)" onClick={() => ctx.newWork?.()}>
      <PencilSimple size={14} weight="bold" aria-hidden /> Change
    </GatedButton>
  );
}

export function CockpitDrawer({ ctx, buildId, onClose }: { ctx: PxCtx; buildId: string; onClose: () => void }) {
  const full = `?${new URLSearchParams({ project_id: ctx.projectId, area: "code_tasks", build: buildId })}`;
  return (
    <Drawer title="Build" icon={<Ico icon={Hammer} c="teal" />} onClose={onClose} testid="px-drawer-cockpit" wide bodyClass="px-cockpit-body"
            actions={<a className="px-icon-btn" href={pxHref(full)} data-testid="px-drawer-cockpit-full" title="Open the full cockpit in Code Tasks"
                        aria-label="Open the full cockpit in Code Tasks"><ArrowSquareOut size={15} aria-hidden /></a>}>
      <Cockpit projectId={ctx.projectId} runId={buildId} actor={ctx.actor} orgId={ctx.orgId} onClose={onClose}
               onOpenBuild={(id) => writePxUrl({ drawer: `cockpit:${id}` }, "replace")} />
    </Drawer>
  );
}

// ── the last good run ───────────────────────────────────────────────────────────────────────

export function useProjectRuns(ctx: PxCtx) {
  return usePxRead<Runs>(PX_PATHS.runs(ctx.projectId, { limit: 20 }), parseRuns, { everyMs: 30_000, demo: () => parseRuns(FX_RUNS) });
}

export function LastGoodRunCard({ ctx }: { ctx: PxCtx }) {
  const read = useProjectRuns(ctx);
  const runs = read.data;
  if (!runs) {
    if (read.state === "error") return <section className="px-card" data-testid="px-ov-lastgood"><CardFailed card="last_good" why={read.error ?? undefined} onRetry={read.refresh} /></section>;
    if (read.state === "missing") return null;
    return <section className="px-card" data-testid="px-ov-lastgood" aria-busy="true"><div className="px-card-h"><Ico icon={CheckCircle} c="green" /><h2>Last good run</h2></div><p className="px-faint">Reading the runs…</p></section>;
  }
  const g = runs.last_good;
  if (g) {
    return (
      <section className="px-card" aria-labelledby="px-ov-lg" data-testid="px-ov-lastgood" data-state="good">
        <div className="px-card-h"><Ico icon={CheckCircle} c="green" /><h2 id="px-ov-lg">Last good run</h2>
          <button type="button" className="px-more px-linkbtn" data-testid="px-ov-lastgood-open" title="Open this run in Runs" onClick={() => openRun(ctx, g.id)}>
            Open run <ArrowSquareOut size={11} aria-hidden /></button></div>
        <b className="px-ell" style={{ display: "block" }} title={g.title || g.label}>{g.label}</b>
        <small className="px-faint px-mono" data-testid="px-ov-lastgood-meta">
          {[g.workflow + (g.run_number ? ` #${g.run_number}` : ""), workWhen(g), tookWords(g.took_s), g.cost_usd ? `$${g.cost_usd.toFixed(2)}` : ""].filter(Boolean).join(" · ")}</small>
        <div style={{ margin: "10px 0" }}><RunLane r={g} testid="px-ov-lastgood-lane" /></div>
        <div className="px-row px-wrap">
          {g.links.pr ? <a className="px-chip" href={g.links.pr.external_url} target="_blank" rel="noreferrer noopener" data-testid="px-ov-lastgood-pr"
                           title="The pull request this run opened"><GitPullRequest size={12} aria-hidden /> PR #{g.links.pr.number} ↗</a> : null}
          <Tag tone="green">Succeeded</Tag>
        </div>
      </section>
    );
  }
  const latest = runs.latest;
  const going = latest && (latest.bucket === "running" || latest.bucket === "waiting");
  return (
    <section className="px-card" aria-labelledby="px-ov-lg" data-testid="px-ov-lastgood" data-state={latest ? (going ? "first" : "none") : "empty"}>
      <div className="px-card-h"><Ico icon={Hourglass} c="amber" />
        <h2 id="px-ov-lg">{going ? "First run in progress" : "No run has succeeded yet"}</h2></div>
      {latest ? (
        <>
          <p style={{ margin: "0 0 8px" }} data-testid="px-ov-lastgood-where">
            {going ? <>{latest.label}{latest.stopped_at ? ` · step ${latest.stopped_at.index} of ${latest.stopped_at.of}` : ""}</>
              : <>The latest run, <b>{latest.label}</b>, {stoppedWords(latest) ? <>stopped: {stoppedWords(latest)}</> : "did not finish"}.</>}
          </p>
          <div style={{ margin: "0 0 10px" }}><RunLane r={latest} /></div>
          <div className="px-row px-wrap">
            <button type="button" className="px-btn" data-size="s" data-testid="px-ov-lastgood-open-latest" title="Open the latest run in Runs" onClick={() => openRun(ctx, latest.id)}>
              <ArrowSquareOut size={12} aria-hidden /> Open the run</button>
            {!going ? <button type="button" className="px-btn" data-size="s" data-testid="px-ov-lastgood-why" title="Why it failed, and Retry from the failed step"
                              onClick={() => ctx.open("work", latest.id)}><Info size={12} aria-hidden /> Why it failed</button> : null}
          </div>
        </>
      ) : <p className="px-faint" style={{ margin: 0 }}>Nothing has run yet. Change describes what to build, and its run shows here.</p>}
    </section>
  );
}
