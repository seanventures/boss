"use client";

/**
 * THE RUN, AS IT RUNS (operator, 2026-12-12: "This view does not show clear progress of the work …
 * it will be better if we can monitor the run - like printing the logs in the UI").
 *
 *   Step 3 of 10 · Collect + Detect · collect eu-west-1 · 36 series · 4 findings        42 %
 *   ████████░░░░░░░░░░  elapsed 4 m 10 s · about 3 m left in Collect
 *
 *   Run log   [All] [collect] [validate] [root cause]  region ▾  [Errors only] [Following] [Copy]
 *   14:02:11  collect   us-east-1  collect us-east-1 · 36 series · 4 findings · 12.3 s
 *   14:02:40  validate             validate F-7 → agent (claude_code/sonnet) · 1 of 3
 *
 * The log is read from the run's folder (GET /v1/vigil/runs/{run}/log, by cursor, every 2 s while
 * the run runs; run content, so it needs run_content:read). The cursor is the server's own mark of
 * what it has returned (no clocks), so a late chunk is never lost. The header reads S4's pipeline view
 * for the steps and lanes, and the newest log line for what the step is doing now.
 */
import React, { useEffect, useMemo, useRef, useState } from "react";
import { PickSelect } from "../../components/pick-select";
import { ArrowDown, Copy, Warning } from "@phosphor-icons/react";

import {
  clockText, durationText, filterLog, logText, mergeLog, runLogEarlierUrl, runLogUrl, runProgress,
  type LogLine, type LogPage, type PipelineView, type RunProgress,
} from "../../lib/vigil";
import { Btn, Card, Chip, Pill } from "./kit";
import { showToast } from "../client-forms";
import { couldNot } from "../../lib/action-result";
import { AgentRunSheet } from "./problem-actions";
import { useNow } from "../agents/live-util";

const POLL_MS = 2_000;

export type RunLogState = { lines: LogLine[]; running: boolean; error: string | null; denied: boolean; truncated: boolean; loaded: boolean;
  /** The run, for Load earlier. */
  runId?: string | null };

/** The run's log, followed by cursor while the run runs; one last read when it ends. */
export function useRunLog(runId: string | null, live: boolean): RunLogState {
  const [state, setState] = useState<RunLogState>({ lines: [], running: live, error: null, denied: false, truncated: false, loaded: false });
  const cursor = useRef("");
  useEffect(() => {
    cursor.current = "";
    setState({ lines: [], running: live, error: null, denied: false, truncated: false, loaded: false });
  }, [runId]); // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => {
    if (!runId) return undefined;
    let stop = false;
    let timer: ReturnType<typeof setTimeout> | null = null;
    // ONE follow loop, re-armed in one place (tests/polling-sites-only-go-down.test.ts): Vigil runs
    // have no live-stream source, so the log is followed by cursor while the run runs, and a hidden
    // tab only waits for the next turn.
    const again = () => { if (!stop) timer = setTimeout(tick, POLL_MS); };
    const tick = async () => {
      if (stop) return;
      if (typeof document !== "undefined" && document.visibilityState === "hidden") { again(); return; }
      let more = live;
      try {
        const r = await fetch(runLogUrl(runId, cursor.current), { cache: "no-store", credentials: "same-origin" });
        if (stop) return;
        if (r.status === 403 || r.status === 404) {
          setState((s) => ({ ...s, denied: true, loaded: true, error: null }));
          return;
        }
        if (!r.ok) throw new Error(`the API answered ${r.status}`);
        const page = (await r.json()) as LogPage;
        if (stop) return;
        cursor.current = page.cursor || cursor.current;
        more = page.running;
        // Capped: the newest LOG_KEEP lines stay in memory, however long the session (re-test
        // after #549: a long live session must not grow without end); earlier ones on demand.
        setState((s) => {
          const lines = mergeLog(s.lines, page.lines ?? []);
          return { lines, running: page.running, error: null, denied: false, runId,
                   truncated: (s.loaded ? s.truncated : page.truncated) || s.lines.length + (page.lines?.length ?? 0) > lines.length, loaded: true };
        });
      } catch (error) {
        if (stop) return;
        setState((s) => ({ ...s, loaded: true, error: error instanceof Error ? error.message : String(error) }));
      }
      if (more) again();
    };
    void tick();
    return () => { stop = true; if (timer) clearTimeout(timer); };
  }, [runId, live]);
  return state;
}

/** The console's shared clock (app/agents/live-util.ts useNow: null until mounted, so the server
 *  render and hydration agree), every second while `on` and once a minute otherwise, so elapsed
 *  time and the ETA move between polls. Before it mounts, the newest log line's time stands in. */
function useRunClock(on: boolean, log: LogLine[]): number {
  const now = useNow(on ? 1000 : 60_000);
  return now ?? (log.length ? log[log.length - 1].t : 0);
}

export function ProgressHeader({ pv, log, live, cost }: { pv: PipelineView | null; log: LogLine[]; live: boolean;
  /** The run's agent spend so far (runCost). */
  cost?: { tokens: number; usd: number } }) {
  const now = useRunClock(live, log);
  const p: RunProgress = useMemo(() => runProgress(pv, log, now), [pv, log, now]);
  const tone = p.state === "failed" ? "bad" : p.state === "waiting" ? "warn" : p.state === "done" ? "ok" : "info";
  return (
    <section className="vg-card vg-pad vg-col vg-progress" data-state={p.state} data-testid="vg-progress" aria-live="polite">
      <div className="vg-head" style={{ gap: 8 }}>
        <Pill tone={tone} testId="vg-progress-step">{p.state === "done" ? `All ${p.total} steps done` : `Step ${p.index} of ${p.total}`}</Pill>
        <b>{p.name}</b>
        <span className="vg-progress-doing" data-testid="vg-progress-doing" title={p.doing}>{p.doing}</span>
        <span className="vg-spacer" />
        <b className="vg-mono" data-testid="vg-progress-percent">{p.percent} %</b>
      </div>
      <div className="vg-bar" role="progressbar" aria-valuemin={0} aria-valuemax={100} aria-valuenow={p.percent}
           aria-label={`Run progress: ${p.percent} percent`}>
        <i style={{ width: `${p.percent}%` }} data-state={p.state} />
      </div>
      <span className="vg-sub" data-testid="vg-progress-time">
        {p.elapsedS !== null ? `elapsed ${durationText(p.elapsedS)}` : "not started yet"}{p.etaText ? ` · ${p.etaText}` : ""}
        {cost ? ` · ${cost.tokens.toLocaleString("en-US")} tokens · $${cost.usd.toFixed(2)} on agents` : ""}
      </span>
      {p.problem ? (
        <p className={p.state === "failed" ? "vg-err" : "vg-note"} role={p.state === "failed" ? "alert" : "status"} data-testid="vg-progress-problem">
          <Warning size={14} aria-hidden /> <b>{p.problem.words}</b> {p.problem.todo}
        </p>
      ) : null}
    </section>
  );
}

const STEP_LABEL: Record<string, string> = {
  scope: "scope", collect_region: "collect", fan_in: "group", validate: "validate", impact: "impact", render: "render",
  publish: "publish", root_cause: "root cause", learn: "learn", investigate: "investigate",
};

export function RunLogPanel({ state, testId = "vg-run-log" }: { state: RunLogState; testId?: string }) {
  const now = useRunClock(state.running, state.lines);
  const latest = state.lines.at(-1);
  const liveLabel = latest ? `Live · last entry ${durationText(Math.max(0, (now - latest.t) / 1000))} ago` : "Live · waiting for first entry";
  const [step, setStep] = useState<string | null>(null);
  const [region, setRegion] = useState<string | null>(null);
  const [errorsOnly, setErrorsOnly] = useState(false);
  const [follow, setFollow] = useState(true);
  const box = useRef<HTMLDivElement>(null);
  // An earlier page, read on demand and shown frozen in place of the live tail (never merged into it).
  const [earlier, setEarlier] = useState<LogLine[] | null>(null);
  const [sheet, setSheet] = useState<string | null>(null);
  const [earlierMore, setEarlierMore] = useState(false);
  const [loadingEarlier, setLoadingEarlier] = useState(false);
  const loadEarlier = async () => {
    const first = (earlier ?? state.lines)[0];
    if (!first || !state.runId) return;
    setLoadingEarlier(true);
    try {
      const r = await fetch(runLogEarlierUrl(state.runId, first.t), { cache: "no-store", credentials: "same-origin" });
      if (!r.ok) throw new Error(`the API answered ${r.status}`);
      const page = (await r.json()) as LogPage;
      setEarlier(page.lines ?? []);
      setEarlierMore(Boolean(page.truncated));
      setFollow(false);
    } catch (error) {
      showToast("error", couldNot("read the earlier lines", error instanceof Error ? error.message : String(error), "Try again."));
    }
    setLoadingEarlier(false);
  };
  const steps = useMemo(() => [...new Set(state.lines.map((l) => l.step))], [state.lines]);
  const regions = useMemo(() => [...new Set(state.lines.map((l) => l.region).filter(Boolean) as string[])].sort(), [state.lines]);
  const shown = useMemo(() => filterLog(earlier ?? state.lines, { step, region, errorsOnly }), [earlier, state.lines, step, region, errorsOnly]);
  useEffect(() => {
    const el = box.current;
    if (el && follow) el.scrollTop = el.scrollHeight;
  }, [shown, follow]);
  const onScroll = () => {
    const el = box.current;
    if (!el) return;
    const atEnd = el.scrollHeight - el.scrollTop - el.clientHeight < 24;
    if (atEnd !== follow) setFollow(atEnd);
  };
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(logText(shown));
      showToast("success", `Copied ${shown.length} line${shown.length === 1 ? "" : "s"}`);
    } catch {
      showToast("error", "Couldn't copy: the browser refused the clipboard. Select the lines and copy them by hand.");
    }
  };
  if (state.denied) {
    return (
      <Card title="Run log" testId={testId}>
        <p className="vg-note" data-testid={`${testId}-denied`}>The run's log can carry findings and values, so it needs permission to read run content (run_content:read).</p>
      </Card>
    );
  }
  return (
    <Card title="Run log" sub={state.running ? liveLabel : state.loaded ? "the run has ended" : "loading"} testId={testId}
          actions={(
            <span className="vg-acts">
              <Chip on={follow} onClick={() => { setFollow(true); const el = box.current; if (el) el.scrollTop = el.scrollHeight; }}
                    testId={`${testId}-follow`} title="Keep the newest line in view">
                <ArrowDown size={12} aria-hidden /> {follow ? "Following" : "Follow"}</Chip>
              <Btn icon={Copy} testId={`${testId}-copy`} onClick={copy} title="Copy the lines shown, as text" disabled={!shown.length}>Copy</Btn>
            </span>
          )}>
      <div className="vg-chips" role="group" aria-label="Filter the log" data-testid={`${testId}-filters`}>
        <Chip on={!step} onClick={() => setStep(null)} testId={`${testId}-step-all`}>All steps</Chip>
        {steps.map((s) => <Chip key={s} on={step === s} onClick={() => setStep(step === s ? null : s)} testId={`${testId}-step-${s}`}>{STEP_LABEL[s] ?? s}</Chip>)}
        {regions.length ? (
          <PickSelect label="Region" testId={`${testId}-region`} value={region ?? ""} onChange={(v) => setRegion(v || null)}
                      choices={[{ value: "", label: "All regions" }, ...regions.map((r) => ({ value: r, label: r }))]} />
        ) : null}
        <Chip on={errorsOnly} onClick={() => setErrorsOnly((v) => !v)} testId={`${testId}-errors`}>Errors only</Chip>
      </div>
      {state.error ? <p className="vg-err" role="alert">Couldn't read the run's log: {state.error}. It tries again by itself.</p> : null}
      {earlier ? (
        <p className="vg-note" role="status" data-testid={`${testId}-earlier`}>
          Showing {earlier.length} earlier line{earlier.length === 1 ? "" : "s"}.{" "}
          {earlierMore ? <button type="button" className="text-link" onClick={loadEarlier} disabled={loadingEarlier}>Load earlier</button> : null}{" "}
          <button type="button" className="text-link" data-testid={`${testId}-back-live`}
                  onClick={() => { setEarlier(null); setFollow(true); }}>Back to the live log</button>
        </p>
      ) : state.truncated ? (
        <p className="vg-note" data-testid={`${testId}-truncated`}>The newest {state.lines.length.toLocaleString("en-US")} lines are kept here.{" "}
          <button type="button" className="text-link" onClick={loadEarlier} disabled={loadingEarlier} data-testid={`${testId}-load-earlier`}>
            {loadingEarlier ? "Loading…" : "Load earlier"}</button></p>
      ) : null}
      <div className="vg-log" ref={box} onScroll={onScroll} role="log" aria-live="off" tabIndex={0} data-testid={`${testId}-lines`}>
        {shown.length ? shown.map((l) => (
          <div key={l.id} className="vg-log-l" data-level={l.level} data-testid="vg-log-line">
            <span className="vg-log-t">{clockText(l.t)}</span>
            <span className="vg-log-s">{STEP_LABEL[l.step] ?? l.step}</span>
            <span className="vg-log-m">{l.region && !l.msg.includes(l.region) ? <span className="vg-sub">{l.region} · </span> : null}{l.msg}
              {typeof l.agent_run === "string" && l.agent_run ? (
                <> · <button type="button" className="linklike vg-log-a" data-testid="vg-log-agent-run"
                             title="Its turns: each tool, its arguments, what came back, tokens" onClick={() => setSheet(l.agent_run as string)}>
                  agent run {l.agent_run.slice(0, 14)}…</button></>
              ) : null}
            </span>
          </div>
        )) : <span className="vg-sub">{state.loaded ? (state.lines.length ? "No line matches these filters." : "No lines yet: the steps write here as they work.") : "Reading the log…"}</span>}
      </div>
      {sheet ? <AgentRunSheet id={sheet} onClose={() => setSheet(null)} /> : null}
    </Card>
  );
}
