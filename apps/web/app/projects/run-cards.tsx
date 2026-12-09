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
 *                     project: `drawer=build:<build id>` (`cockpit:` from older links). The full cockpit is one link away.
 *   ChangeButton      the one primary action: the New work composer on this page (N).
 */
import React from "react";
import { ArrowClockwise, ArrowSquareOut, CheckCircle, Eye, GitCommit, GitPullRequest, Hammer, Hourglass, Info, PencilSimple, TestTube } from "@phosphor-icons/react";

import { GatedButton, useGate } from "../../components/gated";
import { PX_PATHS, parseRuns, pxHref, runName, tookWords, usePxRead, workWhen, writePxUrl, type RunRow, type RunRowAction, type Runs, type WorkItem, type WorkState } from "../../lib/project-experience";
import { rootBuildOf } from "../../lib/work-links";
import { VIEW_ONLY_TIP } from "../../lib/new-work";
import { FX_RUNS } from "../../lib/project-experience-fixtures";
import { Cockpit } from "../factory/cockpit";
import { CardFailed, Cost, Drawer, Ico, Tag } from "./kit";
import { RunLane, openRun, useRunAction } from "./tab-runs";
import type { PxCtx } from "./project-page";

// ── the build ────────────────────────────────────────────────────────────────────────────────

export type LatestBuild = { id: string; work_id: string; label: string; state: WorkState; when: string;
  /** The build's OWN status (code_task_runs.status): `blocked` reads Blocked here as in its cockpit. */
  status: string };

/** The project's latest build: the newest piece of work that has one (Work's own rows). */
export function latestBuild(items: WorkItem[] | null | undefined): LatestBuild | null {
  for (const w of items ?? []) {
    if (w.origin === "ticket_import" || w.state === "planned") continue;
    const b = rootBuildOf(w);
    if (b?.id) {
      const own = (w.attempts ?? []).find((x) => x.id === b.id)?.status ?? (w.source === "workflow_run" ? "" : w.status ?? "");
      return { id: b.id, work_id: w.id, label: runName(w), state: w.state, when: workWhen(w), status: own };
    }
  }
  return null;
}

export const BUILD_WORDS: Record<WorkState, string> = {
  running: "running", stalled: "stalled", needs_you: "waiting for you", failed: "failed", done: "passing", planned: "queued",
};
const BUILD_DOT: Record<WorkState, string | undefined> = {
  running: "now", stalled: "you", needs_you: "you", failed: "bad", done: "done", planned: undefined,
};

/** ONE WORD FOR ONE BUILD (P-7): the chip says what the build's cockpit says. A build whose own
 *  status is `blocked` is Blocked in both, never "failed" here and "Blocked" in the drawer. */
export function buildWord(b: LatestBuild): string {
  return b.status === "blocked" ? "blocked" : BUILD_WORDS[b.state];
}

export function buildChipWords(b: LatestBuild | null): string {
  return b ? `Build · ${buildWord(b)}${b.when ? ` · ${b.when}` : ""}` : "No build yet";
}

/** One press: the latest build's cockpit, as a drawer on this page. No build yet: Change starts one. */
export function BuildChip({ ctx, testid = "px-build-chip", size }: { ctx: PxCtx; testid?: string; size?: "s" | "l" }) {
  const b = latestBuild(ctx.work?.items);
  // NEVER "No build yet" BEFORE THE WORK LIST IS READ (P-8): the chip waits, then says it once.
  if (!b && ctx.workState === "loading") {
    return (
      <button type="button" className="px-btn" data-size={size} data-testid={testid} data-state="loading" aria-busy="true" disabled
              title="Reading this project's builds">
        <Hammer size={14} aria-hidden /><span className="px-dot" data-round aria-hidden />Build · …</button>
    );
  }
  if (!b) {
    return (
      <button type="button" className="px-btn" data-size={size} data-testid={testid} data-state="none"
              title="Nothing is built yet: Change describes it and BOSS builds it" onClick={() => ctx.newWork?.()}>
        <Hammer size={14} aria-hidden />{buildChipWords(null)}</button>
    );
  }
  return (
    <button type="button" className="px-btn" data-size={size} data-testid={testid} data-state={b.state}
            title={`${b.label} · ${buildWord(b)}${b.when ? ` · ${b.when}` : ""} — opens the build cockpit here`}
            onClick={() => ctx.open("build", b.id)}>
      <Hammer size={14} aria-hidden />
      <span className="px-dot" data-round data-s={b.status === "blocked" ? "bad" : BUILD_DOT[b.state]} aria-hidden />
      {buildChipWords(b)}
    </button>
  );
}

/** The one primary action (G1): Change — the New work composer, here; N anywhere on the page.
 *  WITHOUT workflow_run:start it still opens, read-only (start card F / G9): a viewer or an
 *  auditor sees who would do each step and why, with Start disabled and the reason given. */
export function ChangeButton({ ctx, testid, size = "l" }: { ctx: PxCtx; testid: string; size?: "s" | "l" }) {
  const gate = useGate("workflow_run:start", ctx.projectId);
  return (
    <button type="button" className="px-btn" data-kind={gate.allowed ? "primary" : undefined} data-size={size} data-testid={testid}
            data-permission="workflow_run:start" data-can={gate.allowed ? "yes" : "no"} data-mode={gate.allowed ? undefined : "view"}
            title={gate.allowed ? "Change: describe a feature, a bug or paste a ticket — BOSS builds it (N)" : VIEW_ONLY_TIP}
            onClick={() => ctx.newWork?.()}>
      {gate.allowed ? <PencilSimple size={14} weight="bold" aria-hidden /> : <Eye size={14} aria-hidden />} {gate.allowed ? "Change" : "View"}
    </button>
  );
}

export function CockpitDrawer({ ctx, buildId, onClose }: { ctx: PxCtx; buildId: string; onClose: () => void }) {
  const full = `?${new URLSearchParams({ project_id: ctx.projectId, area: "code_tasks", build: buildId })}`;
  return (
    <Drawer title="Build" icon={<Ico icon={Hammer} c="teal" />} onClose={onClose} testid="px-drawer-cockpit" wide bodyClass="px-cockpit-body"
            actions={<a className="px-icon-btn" href={pxHref(full)} data-testid="px-drawer-cockpit-full" title="Open the full cockpit in Code Tasks"
                        aria-label="Open the full cockpit in Code Tasks"><ArrowSquareOut size={15} aria-hidden /></a>}>
      {/* W4b: "Change it" opens the composer HERE, onto this build's app (it replaces "Add a
          feature", which left for Code Tasks); the drawer's own ✕ closes it, so no "← Builds". */}
      <Cockpit projectId={ctx.projectId} runId={buildId} actor={ctx.actor} orgId={ctx.orgId} onClose={onClose}
               onOpenBuild={(id) => writePxUrl({ drawer: `build:${id}` }, "replace")}
               inDrawer onChangeIt={(app) => { onClose(); ctx.newWork?.({ app }); }} />
    </Drawer>
  );
}

// ── the last good run ───────────────────────────────────────────────────────────────────────

/** "42 tests pass", "Tests pass", "Tests failing": the build's own test run, in words. */
export function testsWords(t: { passed: boolean; count: number | null; state: string }): string {
  if (t.state === "not_caused") return "Failures not from this change";
  if (!t.passed) return "Tests failing";
  return t.count ? `${t.count} test${t.count === 1 ? "" : "s"} pass` : "Tests pass";
}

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
    const sha = g.code_sha ? g.code_sha.slice(0, 7) : "";
    return (
      <section className="px-card" aria-labelledby="px-ov-lg" data-testid="px-ov-lastgood" data-state="good">
        <div className="px-card-h"><Ico icon={CheckCircle} c="green" /><h2 id="px-ov-lg">Last good run</h2>
          <button type="button" className="px-btn px-more" data-size="s" data-testid="px-ov-lastgood-open" title="Open this run in Runs: its step map and who did each step" onClick={() => openRun(ctx, g.id)}>
            <ArrowSquareOut size={12} aria-hidden /> Open run</button></div>
        {/* ONE NAME FOR ONE RUN (P-5): the run's own title, the same words Open run shows. */}
        <b className="px-ell" style={{ display: "block" }} title={runName(g)} data-testid="px-ov-lastgood-title">{runName(g)}</b>
        <small className="px-faint px-mono" data-testid="px-ov-lastgood-meta">
          {[g.workflow + (g.run_number ? ` #${g.run_number}` : ""), workWhen(g), tookWords(g.took_s)].filter(Boolean).join(" · ")}
          {/* W1 ②: the run's cost, always said — "no cost on record" rather than a silent gap.
              ONE COST RULE (N-3): costWords, so a run on a subscription reads "≈ $14.95 plan"
              here as in its Runs row, never "no cost on record" beside it. */}
          <span data-testid="px-ov-lastgood-cost">{" · "}<Cost usd={g.cost_usd} list={g.list_usd} empty="no cost on record" /></span></small>
        <div style={{ margin: "10px 0" }}><RunLane r={g} testid="px-ov-lastgood-lane" /></div>
        <div className="px-row px-wrap" data-testid="px-ov-lastgood-proof">
          {g.links.pr ? <a className="px-chip" href={g.links.pr.external_url} target="_blank" rel="noreferrer noopener" data-testid="px-ov-lastgood-pr"
                           title="The pull request this run opened"><GitPullRequest size={12} aria-hidden /> PR #{g.links.pr.number} ↗</a> : null}
          {g.tests ? <span className="px-chip" data-testid="px-ov-lastgood-tests" data-tone={g.tests.passed ? "green" : "amber"}
                           title="The build's own test run, before the PR">
            <TestTube size={12} aria-hidden /> {testsWords(g.tests)}</span> : null}
          {sha ? <button type="button" className="px-chip px-mono" data-testid="px-ov-lastgood-sha"
                         title={g.code_at === "built" ? `Browse the code this run built (${g.code_sha}) in Repo` : `Browse the code this run left on the default branch (${g.code_sha}) in Repo`}
                         onClick={() => ctx.tab("repo", { rv: "code", ref: g.code_sha ?? null, path: null })}>
            <GitCommit size={12} aria-hidden /> Code at {sha}</button> : null}
          <Tag tone="green">Succeeded</Tag>
        </div>
      </section>
    );
  }
  const latest = runs.latest;
  const going = latest && (latest.bucket === "running" || latest.bucket === "waiting");
  // RETRY STEP, ONE PRESS (W1b-2): the run's own retry_step, as Runs and Workflows offer it.
  const retry = latest && !going ? latest.actions.find((a) => a.key === "retry_step") ?? null : null;
  return (
    <section className="px-card" aria-labelledby="px-ov-lg" data-testid="px-ov-lastgood" data-state={latest ? (going ? "first" : "none") : "empty"}>
      <div className="px-card-h"><Ico icon={Hourglass} c="amber" />
        <h2 id="px-ov-lg">{going ? "First run in progress" : "No run has succeeded yet"}</h2></div>
      {latest ? (
        <>
          <p style={{ margin: "0 0 8px" }} data-testid="px-ov-lastgood-where">
            {going ? <>{runName(latest)}{latest.stopped_at ? ` · step ${latest.stopped_at.index} of ${latest.stopped_at.of}` : ""}</>
              : <>The latest run, <b>{runName(latest)}</b>, {stoppedClause(latest)}.</>}
          </p>
          <div style={{ margin: "0 0 10px" }}><RunLane r={latest} /></div>
          <div className="px-row px-wrap">
            <button type="button" className="px-btn" data-size="s" data-testid="px-ov-lastgood-open-latest" title="Open the latest run in Runs" onClick={() => openRun(ctx, latest.id)}>
              <ArrowSquareOut size={12} aria-hidden /> Open the run</button>
            {retry ? <RetryStep ctx={ctx} run={latest} action={retry} /> : null}
            {!going ? <button type="button" className="px-btn" data-size="s" data-testid="px-ov-lastgood-why" title="Why it failed: the step, its error and its log"
                              onClick={() => ctx.open("work", latest.id)}><Info size={12} aria-hidden /> Why it failed</button> : null}
          </div>
        </>
      ) : <p className="px-faint" style={{ margin: 0 }}>Nothing has run yet. Change describes what to build, and its run shows here.</p>}
    </section>
  );
}

/** WHERE A FINISHED RUN STOPPED, AS A CLAUSE after "The latest run, X," (re-walk 4 R4-17: it read
 *  "stopped: Stopped at Deploy."): "stopped at Deploy", or "stopped at Deploy: <why>"; "did not
 *  finish" when the run names no step. No trailing period: the sentence adds its own. */
export function stoppedClause(r: RunRow): string {
  if (!r.stopped_at) return "did not finish";
  const sub = (r.bucket === "stopped" ? "" : r.stopped_at.sub).trim().replace(/[.\s]+$/, "");
  return sub ? `stopped at ${r.stopped_at.name}: ${sub}` : `stopped at ${r.stopped_at.name}`;
}

/** Retry the step the latest run stopped at (POST retry_step, the Workflows area's own), gated on
 *  workflow_run:control and only as the run offers it: disabled with the run's own reason. */
function RetryStep({ ctx, run, action }: { ctx: PxCtx; run: RunRow; action: RunRowAction }) {
  const { busy, act } = useRunAction(run, ctx);
  return (
    <GatedButton permission="workflow_run:control" projectId={ctx.projectId} className="px-btn" data-size="s" data-testid="px-ov-lastgood-retry"
                 data-enabled={action.enabled ? "true" : "false"} disabled={!action.enabled || busy !== null}
                 title={action.enabled ? (action.title || `Retry ${run.stopped_at?.name ?? "the step it stopped at"}`) : `Not available: ${action.reason || "the run does not offer it now"}`}
                 onClick={() => void act(action)}>
      <ArrowClockwise size={12} aria-hidden className={busy ? "px-spin" : undefined} /> {busy ? "Retrying…" : "Retry step"}</GatedButton>
  );
}
