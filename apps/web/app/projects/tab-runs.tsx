"use client";

/**
 * RUNS (BOSSAPP-1575, wireframes W2a/W2b): every run of this project, without leaving it for
 * Workflows. GET /v1/projects/{id}/runs (project_experience/runs.py).
 *
 *   All 6 · Running · Waiting · Done · Failed · Stopped     [workflow ▾] [Search runs] [Workflows ↗]
 *   status · title · Workflow #N · where it stopped · step lane · faces · started · took · cost
 *
 * The filters live in the address (`status=`, `wf=` (old links: `flow=`), `rq=`), so Back from a run keeps them. A
 * row opens the run in place (`run=<id>`): ← Runs back to the list with its filters, ‹ › to the
 * neighbouring runs, and the run itself drawn by the Workflows area's own run page (embedded:
 * the step map, who did each step, Retry step), with the full Workflows page one press away.
 */
import { loadedCount } from "../../lib/loaded-count";
import React, { useEffect, useState } from "react";
import { useSearchParams } from "next/navigation";
import {
  ArrowClockwise, ArrowCounterClockwise, ArrowLeft, ArrowSquareOut, CaretLeft, CaretRight, ChatCircleDots, CircleNotch, ClockCounterClockwise, FunnelSimpleX, HandPalm, MagnifyingGlass, PencilSimple, Play, TreeStructure,
} from "@phosphor-icons/react";

import {
  PX_PATHS, RUN_BUCKETS, RUN_BUCKET_WORDS, costWords, navigateTo, parseRuns, pxHref, runName, runStatus, tookWords, usePxRead, workWhen, writePxUrl,
  type RunBucket, type RunRow, type RunRowAction, type Runs,
} from "../../lib/project-experience";
import { FX_RUNS } from "../../lib/project-experience-fixtures";
import { Cost, Empty, Face, Flow, Ico, Loading, Failed, Tag } from "./kit";
import { DeliveryWorkflows, inputForRerun, type Installed } from "../delivery-workflows-ui";
import { get as dwGet, post as dwPost } from "../workflows/delivery-api";
import { GatedButton, useGate } from "../../components/gated";
import { onPxChanged } from "../../lib/px-cache";
import { AnchoredPop } from "../../components/anchored-pop";
import { PickSelect } from "../../components/pick-select";
import { startFormHref } from "../../lib/workflow-inputs";
import type { PxCtx } from "./project-page";

/** How long the Runs search waits after the last key before the list follows (P-11). */
export const SEARCH_PAUSE_MS = 300;

/** The Runs footer (W2a): "6 runs · $4.29 in total", "6 runs · ≈ $21.80 at list price in total"
 *  on a subscription, and "no cost recorded yet" only when no row has either. ONE COST RULE (N-3):
 *  costWords, the same words as every row and the Last good run card. */
export function runsFoot(count: number, usd: number, list = 0): string {
  const runs = `${count} run${count === 1 ? "" : "s"}`;
  if (!count) return runs;
  const c = costWords(usd, list);
  return c ? `${runs} · ${c.text}${c.plan ? " at list price" : ""} in total` : `${runs} · no cost recorded yet`;
}

const BUCKET_TIPS: Record<RunBucket, string> = {
  running: "Runs moving now", stalled: "Runs that started but have not moved for a long while",
  waiting: "Runs waiting on a person", done: "Runs that finished green", failed: "Runs that failed or timed out", stopped: "Runs a person stopped",
};

export const BUCKET_TONE: Record<RunBucket, "green" | "amber" | "red" | "teal" | "idle"> = {
  running: "teal", stalled: "amber", waiting: "amber", done: "green", failed: "red", stopped: "idle",
};

/** The address keys that belong to the Runs tab alone: the workflow filter is `wf` (W2a; `flow`
 *  from older links is still read), and a run's open `step` never rides along to another tab. */
export const RUNS_URL_KEYS = ["status", "wf", "flow", "rq", "run", "step"] as const;
/** The patch that drops them, for a move to any other tab. */
export function leaveRunsUrl(): Record<string, null> {
  return Object.fromEntries(RUNS_URL_KEYS.map((k) => [k, null]));
}

/** The Runs tab's place in the address. */
export type RunsUrl = { status: RunBucket | "all"; flow: string; q: string; run: string };
export function readRunsUrl(search = typeof window === "undefined" ? "" : window.location.search): RunsUrl {
  const p = new URLSearchParams(search);
  const st = p.get("status") ?? "";
  return { status: (RUN_BUCKETS as readonly string[]).includes(st) ? (st as RunBucket) : "all",
           flow: p.get("wf") ?? p.get("flow") ?? "", q: p.get("rq") ?? "", run: p.get("run") ?? "" };
}
function useRunsUrl(): RunsUrl {
  // The first render reads the URL the server rendered (Next's search params), as usePxUrl does,
  // so hydration draws the same view; then the window, on every move.
  const sp = useSearchParams();
  const [u, setU] = useState<RunsUrl>(() => readRunsUrl(sp ? `?${sp.toString()}` : undefined));
  useEffect(() => {
    const on = () => setU(readRunsUrl());
    on();
    window.addEventListener("popstate", on);
    return () => window.removeEventListener("popstate", on);
  }, []);
  return u;
}

/** The run's page in Workflows, whole window (what the Work row opened before the Runs tab). */
export function fullRunHref(projectId: string, runId: string): string {
  return `?${new URLSearchParams({ project_id: projectId, area: "delivery_workflows", wfr: runId, tab: "runs", page: "full" })}`;
}

/** Open one run of this project in the Runs tab (the Overview's Last good run, a latest row). */
export function openRun(ctx: PxCtx, runId: string): void {
  ctx.tab("runs", { run: runId });
}

/** A run's step lane: each step as a node (done · now · waiting · failed · todo). */
export function RunLane({ r, testid }: { r: RunRow; testid?: string }) {
  const steps = r.steps ?? [];
  // WHO DID EACH STEP (W1 ②): the agent's face on its step, and its name in the tooltip.
  // W1 ②: ✓ Plan [H] — the step's mark, its name, then who did it (the face, named in the tooltip).
  if (steps.length) return <Flow testid={testid} nodes={steps.map((s) => ({
    label: s.name, state: s.state,
    after: s.you ? <span className="px-fl-who" data-testid={testid ? `${testid}-who-${s.id}` : undefined}><Face agent={{ name: "You" }} size={14} /></span>
      : s.agent ? <span className="px-fl-who" data-testid={testid ? `${testid}-who-${s.id}` : undefined}><Face agent={s.agent} size={14} /></span> : undefined,
    title: [s.name, s.you ? "You" : s.agent?.name ? `by ${s.agent.name}` : "", s.sub].filter(Boolean).join(" · "),
  }))} />;
  if (r.flow.length) return <Flow testid={testid} nodes={r.flow.map((f) => ({ label: f.label, state: f.state }))} />;
  return null;
}

/** A run's status chip: the one status (lib runStatus, P-6) the Overview says too, with since when. */
export function RunStatusTag({ r, testid }: { r: Parameters<typeof runStatus>[0]; testid?: string }) {
  const st = runStatus(r);
  return (
    <span data-testid={testid} data-status={st.key}>
      <Tag tone={BUCKET_TONE[st.key]} title={st.line === st.word ? st.title : `${st.line} · ${st.title}`}>{st.word}</Tag>
    </span>
  );
}

export function stoppedWords(r: RunRow): string {
  if (!r.stopped_at) return "";
  const where = r.stopped_at.name;
  if (r.bucket === "waiting") return `${where} needs you`;
  if (r.bucket === "running" || r.bucket === "stalled") return r.stopped_at.of ? `${where} · step ${r.stopped_at.index} of ${r.stopped_at.of}` : where;
  if (r.bucket === "stopped") return `Stopped at ${where}`;
  return r.stopped_at.sub ? `${where}: ${r.stopped_at.sub}` : `Stopped at ${where}`;
}

/** Sample mode (`px_demo=1`): the sample runs, filtered here as BOSS would. */
function demoRuns(u: RunsUrl): Runs {
  const all = parseRuns(FX_RUNS);
  const q = u.q.toLowerCase();
  return { ...all, items: all.items.filter((r) => (u.status === "all" || r.bucket === u.status) && (!u.flow || r.workflow_key === u.flow)
    && (!q || `${r.label} ${r.id}`.toLowerCase().includes(q))) };
}

export function RunsTab({ ctx }: { ctx: PxCtx }) {
  const u = useRunsUrl();
  const [typed, setTyped] = useState(u.q);
  useEffect(() => { setTyped(u.q); }, [u.q]);
  // SEARCH AS YOU TYPE (P-11): the list follows the words after a short pause; Enter is instant.
  useEffect(() => {
    const want = typed.trim();
    if (want === u.q) return;
    const t = setTimeout(() => writePxUrl({ drawer: null, rq: want || null }, "replace"), SEARCH_PAUSE_MS);
    return () => clearTimeout(t);
  }, [typed, u.q]);
  const read = usePxRead<Runs>(PX_PATHS.runs(ctx.projectId, { status: u.status, wf: u.flow, q: u.q, limit: 100 }), parseRuns, { everyMs: 15_000, demo: () => demoRuns(u) });
  const set = (patch: Record<string, string | null>, mode: "push" | "replace" = "push") => writePxUrl({ drawer: null, ...patch }, mode);
  const runs = read.data;
  if (u.run) return <RunView ctx={ctx} runId={u.run} list={runs?.items ?? []} />;
  return (
    <div className="px-stack" data-testid="px-runs">
      <div className="px-row px-wrap" style={{ justifyContent: "space-between" }}>
        <span className="px-filters" role="group" aria-label="Show runs" data-testid="px-runs-filters">
          {(["all", ...RUN_BUCKETS] as const).filter((b) => b !== "stalled" || u.status === b || (runs?.counts.stalled ?? 0) > 0).map((b) => (
            <button key={b} type="button" className="px-filter" aria-pressed={u.status === b} data-testid={`px-runs-f-${b}`}
                    title={b === "all" ? "Every run of this project" : BUCKET_TIPS[b]}
                    onClick={() => set({ status: b === "all" ? null : b })}>
              {RUN_BUCKET_WORDS[b]}{loadedCount(runs?.counts[b] ?? 0, !!runs) === null ? null
                : <> <span className="px-mono">{loadedCount(runs?.counts[b] ?? 0, !!runs)}</span></>}</button>
          ))}
        </span>
        <span className="px-row px-wrap">
          {/* The console's styled picker, never a native select (re-walk 4, R4-9). */}
          <PickSelect value={u.flow} label="Workflow" testId="px-runs-flow" tip="Only one workflow's runs"
                      icon={<TreeStructure size={13} aria-hidden />}
                      choices={[{ value: "", label: "All workflows", tip: "Every workflow's runs" },
                                ...(runs?.workflows ?? []).map((w) => ({ value: w.key, label: w.name, note: String(w.count),
                                                                         tip: `Only ${w.name}'s runs (${w.count})` }))]}
                      onChange={(v) => set({ wf: v || null, flow: null })} />
          <form className="px-row" style={{ gap: 4 }} role="search" onSubmit={(e) => { e.preventDefault(); set({ rq: typed.trim() || null }, "replace"); }}>
            <MagnifyingGlass size={13} aria-hidden />
            <input className="px-input" style={{ width: 160 }} placeholder="Search runs" value={typed} aria-label="Search runs" data-testid="px-runs-search"
                   title="Words in the run's name or workflow, or #N; the list follows as you type" onChange={(e) => setTyped(e.target.value)} />
          </form>
          <RunWorkflowButton ctx={ctx} flow={u.flow} />
        </span>
      </div>
      {!runs ? (read.state === "error" ? <Failed what="Runs" error={read.error} onRetry={read.refresh} />
        : read.state === "missing" ? <Empty icon={ClockCounterClockwise} title="Runs aren't served here" line="This BOSS doesn't list runs by project yet. Workflows has them.">
            <a className="px-btn" href={pxHref(`?project_id=${encodeURIComponent(ctx.projectId)}&area=delivery_workflows`)} data-testid="px-runs-workflows"><ArrowSquareOut size={13} aria-hidden /> Workflows</a></Empty>
        : <Loading rows={4} label="Loading runs" />)
        : runs.items.length ? (
          <section className="px-card" aria-label="Runs" style={{ padding: 0 }}>
            {/* W2a: the columns, named once above the rows. */}
            <div className="px-runs-head px-hide-phone" aria-hidden data-testid="px-runs-head">
              <span>Status</span><span>Run · steps</span><span>Agents · started · took · cost</span><span /><span />
            </div>
            <div role="list" data-testid="px-runs-list">
              {runs.items.map((r) => <RunListRow key={r.id} r={r} ctx={ctx} onOpen={() => set({ run: r.id })} onActed={read.refresh} />)}
            </div>
          </section>
        ) : (
          <Empty icon={ClockCounterClockwise} title={u.status !== "all" || u.flow || u.q ? "No runs match" : "No runs yet"} testid="px-runs-empty"
                 line={u.status !== "all" || u.flow || u.q ? "Try All, or another workflow." : "A run starts when you press Change, or when a workflow runs on this project."}>
            {u.status !== "all" || u.flow || u.q ? <button type="button" className="px-btn" data-testid="px-runs-clear" title="Clear the filters and the search"
                                                            onClick={() => set({ status: null, wf: null, flow: null, rq: null })}><FunnelSimpleX size={13} aria-hidden /> Show all runs</button>
              : <button type="button" className="px-btn" data-kind="primary" title="Describe a change; BOSS builds it (N)" onClick={() => ctx.newWork?.()}><PencilSimple size={13} weight="bold" aria-hidden /> Change</button>}
          </Empty>
        )}
      {runs ? (
        <div className="px-row px-faint" style={{ fontSize: "var(--fs-meta)", justifyContent: "space-between" }} data-testid="px-runs-foot">
          <span data-testid="px-runs-total">{runsFoot(runs.items.length, runs.cost_usd, runs.list_usd)}</span>
          <a href={pxHref(`?project_id=${encodeURIComponent(ctx.projectId)}&area=delivery_workflows`)} data-testid="px-runs-all-workflows"
             title="Every run, of every project, in Workflows">All workflows in Workflows <ArrowSquareOut size={10} aria-hidden /></a>
        </div>
      ) : null}
    </div>
  );
}

function say(message: string, type: "success" | "error"): void {
  try { window.dispatchEvent(new CustomEvent("boss:toast", { detail: { type, message } })); } catch { /* non-browser */ }
}

/** The installed workflows, read ONCE per project for the page's life (re-walk 4, R4-8: every
 *  press waited 7.3 s on "Reading the workflows…"). The read starts when Runs mounts, so the menu
 *  is ready by the time it is pressed; a failed read is forgotten so the next press tries again. */
type RunChoice = { key: string; name: string };
const INSTALLED = new Map<string, Promise<RunChoice[] | { error: string }>>();
export function installedWorkflows(projectId: string): Promise<RunChoice[] | { error: string }> {
  let got = INSTALLED.get(projectId);
  if (!got) {
    got = dwGet<{ items: Installed[] }>("installed", projectId).then((r) => {
      if ("error" in r) { INSTALLED.delete(projectId); return { error: r.error }; }
      return (r.items ?? []).filter((w) => w.workflow_key).map((w) => ({ key: w.workflow_key, name: w.name || w.workflow_key }));
    });
    INSTALLED.set(projectId, got);
  }
  return got;
}
/** For tests: forget every project's read. */
export function forgetInstalledWorkflows(): void { INSTALLED.clear(); }
// A WORKFLOW ADDED (Library › Add to project) OR REMOVED IS A CONSOLE WRITE: every write that lands
// ends px-cache's kept answers, and this list with them, so Run a workflow lists it at once.
onPxChanged(forgetInstalledWorkflows);

/** W2a: RUN A WORKFLOW — this project's own Start form (the New work card: its brief, its agents,
 *  its readiness), on one of this project's installed workflows, WITHOUT LEAVING THE PROJECT
 *  (re-walk 4, R4-8: it went to the Workflows area). With a workflow picked in the filter it
 *  opens that one's form at once; otherwise a menu of the installed ones, wide enough to read. */
export function RunWorkflowButton({ ctx, flow }: { ctx: PxCtx; flow: string }) {
  const gate = useGate("workflow_run:start", ctx.projectId);
  const [open, setOpen] = useState(false);
  const [list, setList] = useState<RunChoice[] | null>(null);
  const [error, setError] = useState("");
  const anchor = React.useRef<HTMLSpanElement>(null);
  const allowed = gate.allowed;
  // Read once, ahead of the press (only for someone who may start a run).
  useEffect(() => {
    if (!allowed || flow || ctx.demo) return;
    let alive = true;
    void installedWorkflows(ctx.projectId).then((got) => { if (alive && !("error" in got)) setList(got); });
    return () => { alive = false; };
  }, [ctx.projectId, allowed, flow, ctx.demo]);
  const startForm = (key: string) => {
    if (ctx.newWork) { ctx.newWork({ workflow: key }); return; }
    navigateTo(pxHref(startFormHref(ctx.projectId, key)));
  };
  const press = async () => {
    if (flow) { startForm(flow); return; }
    const opening = !open;
    setOpen(opening);
    if (!opening) return;
    setError("");
    // The kept read (instant), or a fresh one after a workflow was added or removed.
    const got = await installedWorkflows(ctx.projectId);
    if ("error" in got) { setError(got.error); return; }
    setList(got);
  };
  return (
    <span className="px-rc-more" ref={anchor}>
      <GatedButton permission="workflow_run:start" projectId={ctx.projectId} className="px-btn" data-kind="primary" data-size="s" data-testid="px-runs-run"
                   aria-haspopup={flow ? undefined : "menu"} aria-expanded={flow ? undefined : open}
                   title={flow ? "Run this workflow: this project's Start form, with what it needs" : "Run one of this project's workflows: this project's Start form, with what it needs"}
                   onClick={() => void press()}>
        <Play size={12} weight="fill" aria-hidden /> Run a workflow</GatedButton>
      {open && !flow ? (
        <AnchoredPop anchor={anchor} align="end" onClose={() => setOpen(false)} className="px-menu px-runs-menu" role="menu" aria-label="Run a workflow" data-testid="px-runs-run-menu">
          {error ? <span className="px-faint" role="alert" style={{ padding: "6px 9px" }} data-testid="px-runs-run-error">{error}</span>
            : !list ? <span className="px-faint" style={{ padding: "6px 9px" }}><CircleNotch size={12} className="px-spin" aria-hidden /> Reading the workflows…</span>
            : !list.length ? <span className="px-faint" style={{ padding: "6px 9px" }}>No workflows here yet. Add one in Workflows.</span>
            : list.map((w) => (
              <button key={w.key} type="button" role="menuitem" className="px-menu-i" data-pop-item="" data-testid={`px-runs-run-${w.key}`}
                      title={`Start ${w.name} on this project: its Start form, here`} onClick={() => { setOpen(false); startForm(w.key); }}>
                <TreeStructure size={12} aria-hidden /> {w.name}</button>))}
        </AnchoredPop>
      ) : null}
    </span>
  );
}

/** One run's Rerun / Retry step, as the Workflows area does it: the same POSTs, the same toasts. */
export function useRunAction(r: RunRow | null, ctx: PxCtx, onActed?: () => void) {
  const [busy, setBusy] = useState<RunRowAction["key"] | null>(null);
  const act = async (a: RunRowAction) => {
    if (!r) return;
    if (busy || !a.enabled) return;
    setBusy(a.key);
    try {
      let result: { ok: boolean; error?: string; data?: unknown };
      if (a.key === "rerun") {
        const run = await dwGet<{ workflow_key?: string; input?: Record<string, unknown> }>("run_detail", ctx.projectId, { run_id: r.id });
        if ("error" in run) { say(`Rerun: ${run.error}`, "error"); return; }
        result = await dwPost("start", { project_id: ctx.projectId, actor: ctx.actor, workflow_key: run.workflow_key ?? r.workflow_key,
          input: inputForRerun(run.input), rerun_of: r.id, dedupe_key: `again:${r.id}:${globalThis.crypto?.randomUUID?.() ?? Date.now()}` });
      } else {
        result = await dwPost("retry_step", { project_id: ctx.projectId, actor: ctx.actor, run_id: r.id, step_id: a.step_id });
      }
      say(result.ok ? (a.key === "rerun" ? `Rerun started: ${r.label}` : `Retrying ${r.stopped_at?.name ?? "the step"}`) : `${a.label}: ${result.error ?? "refused"}`,
          result.ok ? "success" : "error");
      if (result.ok) { onActed?.(); ctx.refreshWork(); }
    } finally { setBusy(null); }
  };
  return { busy, act };
}

/** RERUN a finished run (the Workflows area's own: the same workflow, the same input, `rerun_of`)
 *  and RETRY its stopped step (`retry_step`), each only as the run itself offers it — disabled
 *  with the run's own reason otherwise — behind the same gates as in Workflows. */
export function RunRowActions({ r, ctx, onActed }: { r: RunRow; ctx: PxCtx; onActed?: () => void }) {
  const { busy, act } = useRunAction(r, ctx, onActed);
  if (!r.actions.length) return null;
  return (
    <span className="px-row" style={{ gap: 4 }} onClick={(e) => e.stopPropagation()}>
      {r.actions.map((a) => {
        const I = a.key === "rerun" ? ArrowCounterClockwise : ArrowClockwise;
        const tip = a.enabled ? (a.key === "rerun" ? "Rerun: the same workflow again, from the start" : (a.title || "Retry the step it stopped at"))
          : `Not available: ${a.reason || "the run does not offer it now"}`;
        return (
          <GatedButton key={a.key} permission={a.key === "rerun" ? "workflow_run:start" : "workflow_run:control"} projectId={ctx.projectId}
                       className="px-icon-btn" data-testid={`px-runs-${a.key === "rerun" ? "rerun" : "retry"}-${r.id}`} data-enabled={a.enabled ? "true" : "false"}
                       disabled={!a.enabled || busy !== null} title={tip} aria-label={a.key === "rerun" ? "Rerun" : "Retry step"}
                       onClick={(e: React.MouseEvent) => { e.stopPropagation(); void act(a); }}>
            <I size={14} aria-hidden />
          </GatedButton>
        );
      })}
    </span>
  );
}

function RunListRow({ r, ctx, onOpen, onActed }: { r: RunRow; ctx: PxCtx; onOpen: () => void; onActed?: () => void }) {
  return (
    <div role="listitem" className="px-wk px-runs-row" data-s={r.state} data-testid={`px-runs-row-${r.id}`} onClick={onOpen}>
      <RunStatusTag r={r} testid={`px-runs-status-${r.id}`} />
      <span style={{ minWidth: 0 }}>
        <button type="button" className="px-wk-t px-ell" style={{ display: "block", maxWidth: "100%" }} data-testid={`px-runs-open-${r.id}`}
                title={`Open this run — ${runName(r)}`} onClick={(e) => { e.stopPropagation(); onOpen(); }}>{runName(r)}</button>
        <span className="px-wk-sub">
          <span>{r.workflow}{r.run_number ? ` #${r.run_number}` : ""}</span>
          {r.links.pr ? <span className="px-mono">PR #{r.links.pr.number}</span> : null}
          {stoppedWords(r) ? <span className="px-ell" title={stoppedWords(r)} data-testid={`px-runs-stopped-${r.id}`}>{stoppedWords(r)}</span> : null}
        </span>
      </span>
      <span className="px-row px-hide-phone" style={{ gap: 6 }}>
        <span className="px-faces">{r.agents.slice(0, 3).map((a, i) => <Face key={`${a.name}-${i}`} agent={a} size={20} />)}</span>
        <span className="px-mono px-faint" style={{ fontSize: "var(--fs-meta)" }} title="Started · took">{[workWhen(r), tookWords(r.took_s)].filter(Boolean).join(" · ")}</span>
        <Cost usd={r.cost_usd} list={r.list_usd} />
      </span>
      {/* Its own cell even when the run offers no action, so every row keeps the header's columns. */}
      <span className="px-runs-acts"><RunRowActions r={r} ctx={ctx} onActed={onActed} /></span>
      {r.bucket === "waiting" ? (
        <button type="button" className="px-btn" data-kind="amber" data-size="s" data-testid={`px-runs-you-${r.id}`}
                title="It waits on you: open what it asks" onClick={(e) => { e.stopPropagation(); ctx.open("work", r.id); }}>
          <HandPalm size={12} aria-hidden /> You</button>
      ) : <CaretRight size={12} className="px-faint" aria-hidden />}
      {/* THE LANE TAKES THE ROW (re-walk 3, Q-5): its own line under the name AND the meta, so it
          is as wide as the row; it scrolled at 1866 while ~180 px of the row sat empty. */}
      <span className="px-hide-phone px-runs-lane"><RunLane r={r} testid={`px-runs-lane-${r.id}`} /></span>
    </div>
  );
}

/** W2b: one run inside the project. */
function RunView({ ctx, runId, list }: { ctx: PxCtx; runId: string; list: RunRow[] }) {
  // A run outside the listed page (an old link, the last good run): read alone.
  const inList = list.find((r) => r.id === runId);
  const alone = usePxRead<Runs>(!inList ? PX_PATHS.runs(ctx.projectId, { q: runId, limit: 200 }) : null, parseRuns, { everyMs: 15_000 });
  const fromWork = ctx.work?.items.find((w) => w.id === runId);
  const r: RunRow | null = inList ?? alone.data?.items.find((x) => x.id === runId) ?? alone.data?.last_good ?? null;
  const shown = r && r.id === runId ? r : null;
  const i = list.findIndex((x) => x.id === runId);
  const prev = i > 0 ? list[i - 1] : null;
  const next = i >= 0 && i < list.length - 1 ? list[i + 1] : null;
  // A run's open step is that run's: moving to another run, or back to the list, drops it.
  const go = (id: string | null) => writePxUrl({ run: id, step: null, drawer: null });
  const w = fromWork ?? shown;
  return (
    <div className="px-stack" data-testid="px-run-view">
      <div className="px-row px-wrap">
        <button type="button" className="px-btn" data-size="s" data-testid="px-run-back" title="Back to the runs, with your filters" onClick={() => go(null)}>
          <ArrowLeft size={13} weight="bold" aria-hidden /> Runs</button>
        <button type="button" className="px-icon-btn" data-testid="px-run-prev" disabled={!prev} aria-label="Newer run" title={prev ? `Newer: ${runName(prev)}` : "No newer run"} onClick={() => prev && go(prev.id)}>
          <CaretLeft size={14} aria-hidden /></button>
        <button type="button" className="px-icon-btn" data-testid="px-run-next" disabled={!next} aria-label="Older run" title={next ? `Older: ${runName(next)}` : "No older run"} onClick={() => next && go(next.id)}>
          <CaretRight size={14} aria-hidden /></button>
        {shown ? <RunStatusTag r={shown} testid="px-run-status" /> : null}
        {shown ? <span className="px-faint px-mono" style={{ fontSize: "var(--fs-meta)" }}>{[shown.workflow + (shown.run_number ? ` #${shown.run_number}` : ""), workWhen(shown), tookWords(shown.took_s)].filter(Boolean).join(" · ")}</span> : null}
        <span className="px-spacer" />
        <button type="button" className="px-btn" data-size="s" data-testid="px-run-ask" title="Ask the captain about this run"
                onClick={() => ctx.ask(`Tell me about the run "${w?.label ?? runId}".`)}><ChatCircleDots size={13} aria-hidden /> Ask</button>
        <a className="px-btn" data-size="s" href={pxHref(fullRunHref(ctx.projectId, runId))} data-testid="px-run-full"
           title="The run's own page in Workflows: every step, its log, Rerun and Retry step"><ArrowSquareOut size={13} aria-hidden /> Full run</a>
      </div>
      {/* THE RUN ITSELF, AS WORKFLOWS DRAWS IT (W2b): the step map, who did each step and the
          step's own actions (Retry step, Skip, Rerun from here), from the Workflows area's own
          run page, embedded — the project page keeps its address and its way back. */}
      {w || inList || alone.data ? (
        <section className="px-card px-run-map" data-testid="px-run-panel" aria-label="The run, step by step">
          <DeliveryWorkflows key={runId} projectId={ctx.projectId} actor={ctx.actor} embed={{ runId, back: <></> }} />
        </section>
      ) : alone.state === "loading" || (!ctx.work && !inList) ? <Loading rows={3} label="Loading the run" />
        : <Empty icon={ClockCounterClockwise} tone="amber" title="This run isn't here" testid="px-run-missing"
                 line="It may belong to another project, or the link is old.">
            <button type="button" className="px-btn" onClick={() => go(null)}><Ico icon={ArrowLeft} /> All runs</button></Empty>}
    </div>
  );
}
