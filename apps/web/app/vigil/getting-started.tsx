"use client";

/**
 * GETTING STARTED (acceptance D-17): the first visit to Tasks or Health & Reports, set up from the
 * console alone, with no API call or CLI.
 *
 *   ① Operations project ──► ② Data: [Load the demo fleet] or [Connect a metrics source] ──► ③ First task
 *
 * It reads S4's GET /v1/vigil/getting-started (the project or none, the demo fleet's state and
 * its load run, the counts of regions, sources, signal sets and tasks, and whether this person
 * may set up) and writes through POST /operations-project and POST /demo-fleet (the worker loads
 * the demo fleet in about two minutes; the step shows it running and polls until it is done).
 */
import React, { useState } from "react";
import { Buildings, CheckCircle, Database, FlowArrow, Plug, Plus, Rocket } from "@phosphor-icons/react";

import { Sheet, Skeleton } from "../infra/kit";
import { Btn, Pill, ReadError, useHere, useVigilRead } from "./kit";
import { AddSource } from "./new-task";
import { vgWrite } from "./write";
import { ConnectionsButton } from "./ops-connections";

export type StartStep = { key: "sources" | "regions" | "signals" | "skills" | "task" | "first_run" | string; label: string;
                          count: number; status: "done" | "todo" | "optional"; next: string; where: string };
export type GettingStartedView = {
  /** Never null: `exists: false` until the org has its Operations project (older APIs sent null). */
  project: { exists?: boolean; project_id: string; name: string; slug?: string } | null;
  demo: { loaded: boolean; series: number; end: string | null;
          load_run: { workflow_run_id?: string; status?: string; started_at?: string | null; updated_at?: string | null } | null;
          /** A load under way over a demo already there (BOSSAPP-1689: it said Done), and how far: (region, service) pairs written. */
          reloading?: boolean; loading?: boolean; progress?: { written: number; of: number } | null };
  counts: { regions: number; sources: number; signal_sets: number; tasks: number; skills?: number; reports?: number; groups?: number };
  /** Each setup step's status, and what to do next (always there, even once tasks exist). */
  steps?: StartStep[];
  next?: string[];
  progress?: { done: number; of: number };
  complete?: boolean;
  can_manage: boolean;
};
/** The Operations project when it exists (an object with exists=false, or null, means none yet). */
export function opsProject(g: GettingStartedView | null | undefined) {
  const p = g?.project;
  return p && p.exists !== false && p.project_id ? p : null;
}
export const gettingStartedUrl = () => "/v1/vigil/getting-started";

const LOADING = new Set(["queued", "pending", "running", "leased", "waiting"]);
export function demoLoading(g: GettingStartedView | null | undefined): boolean {
  const status = g?.demo?.load_run?.status;
  return Boolean(status && LOADING.has(String(status).toLowerCase()) && !g?.demo?.loaded);
}
/** The demo fleet's (region, service) pairs: 12 regions × 4 services. */
const DEMO_PAIRS = 48;
/** A demo load under way, first or a reload over the demo already there (BOSSAPP-1689). */
export function demoBusy(g: GettingStartedView | null | undefined): boolean {
  const status = g?.demo?.load_run?.status;
  return Boolean(g?.demo?.loading || g?.demo?.reloading || (status && LOADING.has(String(status).toLowerCase())));
}
/** "reloading 17/48" (or "loading"): the load's own checkpoints, (region, service) pairs written. */
export function demoProgressWords(g: GettingStartedView | null | undefined): string | null {
  if (!demoBusy(g)) return null;
  const verb = g?.demo?.loaded ? "reloading" : "loading";
  // Before the load's first checkpoint there is no count yet: 0 of the fleet's 12 × 4 pairs.
  const pr = g?.demo?.progress;
  const of = pr?.of || DEMO_PAIRS;
  return `${verb} ${Math.min(pr?.written ?? 0, of)}/${of}`;
}
/** Which of the three steps are done, and the one to do next. */
export function startSteps(g: GettingStartedView | null | undefined) {
  const project = Boolean(opsProject(g));
  const data = Boolean(g && (g.demo?.loaded || (g.counts?.sources ?? 0) > 0));
  const task = Boolean(g && (g.counts?.tasks ?? 0) > 0);
  return { project, data, task, next: !project ? "project" : !data ? "data" : !task ? "task" : null } as const;
}

/** Shown while the org has no task: the three steps as a flow, each with its one action. */
export function GettingStarted({ onNewTask, testId = "vg-start", fallback = null, always = false }: {
  onNewTask?: () => void; testId?: string;
  /** What shows once every step is done, or when the getting-started read is not there. */
  fallback?: React.ReactNode;
  /** Show the steps even when all are done (the header's Getting started: never gone, P1). */
  always?: boolean;
}) {
  const here = useHere();
  const [busy, setBusy] = useState<"project" | "demo" | null>(null);
  const [adding, setAdding] = useState(false);
  const first = useVigilRead<GettingStartedView>(gettingStartedUrl(), 60_000);
  const loading = demoBusy(first.data);
  const live = useVigilRead<GettingStartedView>(loading ? gettingStartedUrl() : null, 5_000);
  const g = (loading ? live.data : null) ?? first.data;
  if (first.loading) return <Skeleton testId={`${testId}-loading`} />;
  if (!g) return first.errorStatus === 404 || !first.error ? <>{fallback}</>
    : <><ReadError error={first.error} onRetry={first.refresh} what="Getting started" />{fallback}</>;
  const st = startSteps(g);
  if (!st.next && !always) return <>{fallback}</>;
  const refresh = () => { first.refresh(); live.refresh(); };
  const setUp = async () => {
    setBusy("project");
    const got = await vgWrite("/v1/vigil/operations-project", {}, "Set up Operations", "POST",
                              { done: "Operations is set up: one project that holds Vigil's tasks, skills and data" });
    setBusy(null);
    if (got.ok) refresh();
  };
  const loadDemo = async () => {
    setBusy("demo");
    const got = await vgWrite("/v1/vigil/demo-fleet", { weeks: 5 }, "Load the demo fleet", "POST",
                              { done: "Loading the demo fleet: about two minutes" });
    setBusy(null);
    if (got.ok) refresh();
  };
  const run = g.demo?.load_run?.workflow_run_id ? g.demo.load_run as { workflow_run_id: string; status: string } : null;
  const reload = demoProgressWords(g);
  const node = (n: number, done: boolean, on: boolean, title: string, body: React.ReactNode, testIdPart: string, busyWords: string | null = null) => (
    <section className="vg-card vg-pad vg-col vg-start-step" data-done={done || undefined} data-next={on || undefined}
             data-testid={`${testId}-${testIdPart}`} style={{ flex: "1 1 220px", gap: 8 }}>
      <span className="vg-head" style={{ gap: 8 }}>
        {done && !busyWords ? <CheckCircle size={18} weight="fill" color="var(--green)" aria-hidden /> : <span className="vg-start-n" aria-hidden>{n}</span>}
        <b>{title}</b>
        {busyWords ? <Pill tone="info" testId={`${testId}-${testIdPart}-busy`}>{busyWords}</Pill>
          : done ? <Pill tone="ok">Done</Pill> : on ? <Pill tone="info">Next</Pill> : null}
      </span>
      {body}
    </section>
  );
  return (
    <div className="vg-col" data-testid={testId}>
      <div className="vg-head"><Rocket size={18} aria-hidden /><h3 className="vg-h3">Get Vigil running</h3>
        <span className="vg-sub">three steps, all from here</span>
        <span className="vg-spacer" />
        {st.project ? <ConnectionsButton testId={`${testId}-connections`} projectId={opsProject(g)?.project_id ?? null} /> : null}</div>
      {!g.can_manage ? (
        <p className="vg-note" role="status" data-testid={`${testId}-ask`}>Setting up needs permission to manage Vigil (vigil:manage). Ask an owner or an SRE lead to do these steps.</p>
      ) : null}
      <div className="vg-row vg-start-flow" style={{ alignItems: "stretch" }}>
        {node(1, st.project, st.next === "project", "Operations project",
          st.project ? <span className="vg-s"><Buildings size={13} aria-hidden /> {g.project?.name ?? "Operations"} holds Vigil's tasks, skills and run data. It has no repository.</span> : (
            <>
              <span className="vg-s">One project for the org's operations work, with no repository. Vigil's tasks, health skills and agents live in it.</span>
              <span><Btn icon={Buildings} primary busy={busy === "project"} disabled={!g.can_manage} permission="vigil:manage"
                          testId={`${testId}-project-btn`} onClick={setUp}>Set up Operations</Btn></span>
            </>
          ), "project")}
        {node(2, st.data, st.next === "data", "Metrics",
          st.data && reload && run ? (
            <>
              <span className="vg-s" role="status" data-testid={`${testId}-demo-reloading`}>
                Reloading the demo fleet ({reload}): 12 regions × 4 services. The current demo stays readable until it is done.</span>
              <span><a className="button secondary vg-sm" href={here({ area: "delivery_workflows", wfr: run.workflow_run_id, view: null })}>
                <FlowArrow size={15} aria-hidden />Watch the load</a></span>
            </>
          ) : st.data ? (
            <span className="vg-s"><Database size={13} aria-hidden />{" "}
              {g.demo?.loaded ? `The demo fleet: ${(g.demo?.series ?? 0).toLocaleString("en-US")} series` : ""}
              {g.demo?.loaded && g.counts?.sources ? " · " : ""}
              {g.counts?.sources ? `${g.counts.sources} metric source${g.counts.sources === 1 ? "" : "s"}` : ""}</span>
          ) : loading && run ? (
            <>
              <span className="vg-s" role="status" data-testid={`${testId}-demo-loading`}>Loading the demo fleet ({reload ?? run.status}): 12 regions × 4 services, about two minutes.</span>
              <span><a className="button secondary vg-sm" href={here({ area: "delivery_workflows", wfr: run.workflow_run_id, view: null })}>
                <FlowArrow size={15} aria-hidden />Watch the load</a></span>
            </>
          ) : (
            <>
              <span className="vg-s">Try Vigil on a labelled demo fleet with real-looking incidents, or point it at your Prometheus, Grafana or Datadog.</span>
              {run && /fail|dead|cancel/i.test(run.status) ? (
                <p className="vg-err" role="alert">The last demo load stopped ({run.status}). Load it again, or open the load in Workflows to see why.</p>
              ) : null}
              <span className="vg-acts">
                <Btn icon={Rocket} primary busy={busy === "demo"} disabled={!g.can_manage || !st.project} permission="vigil:manage"
                     testId={`${testId}-demo-btn`} title={st.project ? "About two minutes on the worker" : "Set up Operations first"}
                     onClick={loadDemo}>Load the demo fleet</Btn>
                <Btn icon={Plug} disabled={!g.can_manage || !st.project} permission="vigil:manage" testId={`${testId}-source-btn`}
                     title={st.project ? undefined : "Set up Operations first"} onClick={() => setAdding(true)}>Connect a metrics source</Btn>
              </span>
            </>
          ), "data", reload)}
        {node(3, st.task, st.next === "task", "First task",
          <>
            <span className="vg-s">Import a Grafana dashboard, pick regions, try it on three, then schedule it. Or start from the
              {" "}<a className="text-link" data-testid={`${testId}-sample`} href={here({ area: "tasks", view: null, task: null, new: null, sample: "1" })}>
                sample: weekly health from a dashboard</a>.</span>
            <span>{onNewTask
              ? <Btn icon={Plus} primary={st.next === "task"} disabled={!st.data} permission="vigil:manage" testId={`${testId}-task-btn`} onClick={onNewTask}>New task</Btn>
              : <a className={`button${st.next === "task" ? "" : " secondary"} vg-sm`} href={here({ area: "tasks", new: "1", view: null })}
                   data-testid={`${testId}-task-btn`}><Plus size={15} weight="bold" aria-hidden />New task</a>}</span>
          </>, "task")}
      </div>
      {adding ? (
        <Sheet title="Connect a metrics source" testId={`${testId}-source-sheet`} onClose={() => setAdding(false)}>
          <AddSource defaultProject={g.project?.project_id ?? ""} onDone={() => { setAdding(false); refresh(); }} />
        </Sheet>
      ) : null}
    </div>
  );
}


/** The header's Getting started (P1): the three steps, reachable on every visit, not only while the
 *  org has no task. */
export function GettingStartedButton({ testId = "vg-getting-started" }: { testId?: string }) {
  const [open, setOpen] = useState(false);
  return (
    <>
      <Btn icon={Rocket} testId={testId} title="Set up Operations, load data or connect a source, and make a task" onClick={() => setOpen(true)}>
        Getting started</Btn>
      {open ? (
        <Sheet title="Getting started" testId={`${testId}-sheet`} onClose={() => setOpen(false)} wide>
          <GettingStarted testId="vg-start-again" always />
          <SetupChecklist />
        </Sheet>
      ) : null}
    </>
  );
}


/** S4's per-step setup status (GET /v1/vigil/getting-started `steps`): each step, its count, done or
 *  to do, and what to do next. Shown in the header's Getting started, also once tasks exist. */
function SetupChecklist() {
  const got = useVigilRead<GettingStartedView>(gettingStartedUrl(), 60_000);
  const steps = got.data?.steps ?? [];
  if (!steps.length) return null;
  return (
    <div className="vg-col" style={{ gap: 4 }} data-testid="vg-setup-checklist">
      <span className="vg-sub">{got.data?.progress ? `${got.data.progress.done} of ${got.data.progress.of} set up` : "Set up"}</span>
      {steps.map((st) => (
        <div key={st.key} className="vg-head" style={{ gap: 8 }} data-testid={`vg-setup-${st.key}`}>
          <Pill tone={st.status === "done" ? "ok" : st.status === "optional" ? "mut" : "warn"}>{st.status === "done" ? "Done" : st.status === "optional" ? "Optional" : "To do"}</Pill>
          <b>{st.label}</b>{st.count ? <span className="vg-s">{st.count}</span> : null}
          {st.status !== "done" && st.next ? <span className="vg-s">{st.next}{st.where ? ` (${st.where})` : ""}</span> : null}
        </div>
      ))}
    </div>
  );
}
