"use client";

/**
 * Operation Vigil's shared parts (BOSSAPP-1678, S6): the wireframe's pills, chips, grade, heatmap,
 * pipeline, region lanes, sparkline and store footer, drawn from the console's tokens (vigil.css).
 * Every action is a styled `.button` with a phosphor icon; a write is a GatedButton on its
 * permission, so a viewer who may not change something sees why instead of a dead press.
 */
import React from "react";
import { useSearchParams } from "next/navigation";
import type { Icon } from "@phosphor-icons/react";
import { Database } from "@phosphor-icons/react";

import { GatedButton } from "../../components/gated";
import { consoleHref } from "../url-intent";
import type { Permission } from "../../lib/identity/permissions.gen";
import { usePolled, type Polled } from "../../lib/factory-floor";
import {
  GRADE_TONE, GRADE_WORD, gradeOf, normalGrade, fmtBytes, keptText, runFolder,
  type Cutoffs, type Grade, type Tone, type VigilRun,
} from "../../lib/vigil";

// ── reads ────────────────────────────────────────────────────────────────────────────────────

const asIs = <T,>(w: unknown) => w as T;

/** A Vigil read through the same-origin `/v1` proxy, re-read every `everyMs` while on screen. */
export function useVigilRead<T>(url: string | null, everyMs = 60_000): Polled<T> {
  const got = usePolled<T>(url, asIs<T>, () => everyMs);
  // Nothing asked (no url yet) is not loading: a screen waiting on it would wait for ever.
  return url ? got : { ...got, loading: false, data: null };
}

// ── buttons ──────────────────────────────────────────────────────────────────────────────────

type BtnProps = {
  icon: Icon;
  children: React.ReactNode;
  onClick?: () => void;
  primary?: boolean;
  /** A write: gated on this permission (the API re-checks it). */
  permission?: Permission;
  title?: string;
  testId?: string;
  disabled?: boolean;
  busy?: boolean;
  type?: "button" | "submit";
};

/** The one Vigil action button: the console's `.button`, an icon, words, and a tooltip. */
export function Btn({ icon: I, children, onClick, primary, permission, title, testId, disabled, busy, type = "button" }: BtnProps) {
  const cls = `button${primary ? "" : " secondary"} vg-sm`;
  const inner = (<><I size={15} weight={primary ? "bold" : "regular"} aria-hidden />{children}</>);
  if (permission) {
    return (
      <GatedButton permission={permission} type={type} className={cls} title={title} data-testid={testId}
                   disabled={disabled || busy} aria-busy={busy || undefined} onClick={onClick}>
        {inner}
      </GatedButton>
    );
  }
  return (
    <button type={type} className={cls} title={title} data-testid={testId} disabled={disabled || busy}
            aria-busy={busy || undefined} onClick={onClick}>
      {inner}
    </button>
  );
}

// ── pills, chips, grades ─────────────────────────────────────────────────────────────────────

export function Pill({ tone, children, title, testId }: { tone: Tone; children: React.ReactNode; title?: string; testId?: string }) {
  return <span className="vg-pill" data-tone={tone} title={title} data-testid={testId}>{children}</span>;
}

/** A toggle chip (the import pattern's pre-picked choices). */
export function Chip({ on, onClick, children, title, testId, disabled }: {
  on: boolean; onClick?: () => void; children: React.ReactNode; title?: string; testId?: string; disabled?: boolean;
}) {
  return (
    <button type="button" className="vg-chip" aria-pressed={on} title={title} data-testid={testId}
            disabled={disabled} onClick={onClick}>
      {children}
    </button>
  );
}

export function gradeOfAny(score: number | null | undefined, named?: string | null, cutoffs?: Cutoffs): Grade {
  return normalGrade(named) ?? gradeOf(score, cutoffs);
}

/** "Watch · 84" as a pill. Unknown never reads as good. */
export function GradePill({ score, grade, cutoffs, testId }: {
  score: number | null | undefined; grade?: string | null; cutoffs?: Cutoffs; testId?: string;
}) {
  const g = gradeOfAny(score, grade, cutoffs);
  const known = g !== "unknown" && score !== null && score !== undefined && Number.isFinite(score);
  return <Pill tone={GRADE_TONE[g]} testId={testId}>{GRADE_WORD[g]}{known ? ` ${Math.round(score as number)}` : ""}</Pill>;
}

/** The big grade tile of the fleet header and the report. */
export function GradeTile({ score, grade, cutoffs, testId }: {
  score: number | null | undefined; grade?: string | null; cutoffs?: Cutoffs; testId?: string;
}) {
  const g = gradeOfAny(score, grade, cutoffs);
  const known = g !== "unknown" && score !== null && score !== undefined && Number.isFinite(score);
  return (
    <span className="vg-grade" data-tone={GRADE_TONE[g]} data-testid={testId}>
      {GRADE_WORD[g]}{known ? ` · ${Math.round(score as number)}` : ""}
    </span>
  );
}

export const GRADES: Grade[] = ["healthy", "watch", "at_risk", "unhealthy", "unknown"];

export function GradeLegend() {
  return (
    <div className="vg-legend" aria-label="Grades">
      {GRADES.map((g) => <span key={g}><i className={`vg-g-${g}`} aria-hidden />{GRADE_WORD[g]}</span>)}
    </div>
  );
}

// ── heatmap ──────────────────────────────────────────────────────────────────────────────────

export type HeatRow = { name: string; group?: boolean; days: (number | null)[]; week: number | null };

/** Region health by day: group rows then their regions, a cell per day, the week's score. A
 *  region that was not collected is grey (Unknown), never green. */
export function Heatmap({ days, rows, cutoffs, testId = "vg-heatmap" }: {
  days: string[]; rows: HeatRow[]; cutoffs?: Cutoffs; testId?: string;
}) {
  const cols = `minmax(110px, 150px) repeat(${days.length}, minmax(22px, 1fr)) 56px`;
  return (
    <div className="vg-hm-wrap">
      <div className="vg-hm" style={{ gridTemplateColumns: cols }} role="table" aria-label="Region health by day" data-testid={testId}>
        <span role="columnheader" />
        {days.map((d) => <span key={d} className="vg-hm-h" role="columnheader">{d}</span>)}
        <span className="vg-hm-h" role="columnheader">Week</span>
        {rows.map((r) => (
          <React.Fragment key={`${r.group ? "g" : "r"}:${r.name}`}>
            <span className="vg-hm-rn" data-group={r.group || undefined} role="rowheader" title={r.name}>{r.name}</span>
            {/* A group row without per-day scores keeps the grid: blank day cells, its week score. */}
            {!r.days.length ? days.map((d) => <span key={d} role="cell" aria-hidden />) : null}
            {r.days.map((v, i) => {
              const g = gradeOf(v, cutoffs);
              return <span key={i} className={`vg-hm-c vg-g-${g}`} role="cell"
                           title={`${r.name} ${days[i]}: ${v === null || v === undefined ? "unknown" : Math.round(v)}`} />;
            })}
            <span className="vg-hm-sc" role="cell">{r.week === null || r.week === undefined ? "—" : Math.round(r.week)}</span>
          </React.Fragment>
        ))}
      </div>
    </div>
  );
}

// ── pipeline and lanes ───────────────────────────────────────────────────────────────────────

export type StepState = "done" | "running" | "waiting" | "failed" | "todo";
export type PipeNode = { key: string; name: string; state: StepState; meta?: string; count?: string; model: boolean; tok?: string };

/** The run's pipeline: status, time and tokens per step. A press selects the step. */
export function Pipeline({ nodes, selected, onSelect, testId = "vg-pipeline" }: {
  nodes: PipeNode[]; selected?: string | null; onSelect?: (key: string) => void; testId?: string;
}) {
  return (
    <div className="vg-pipe" role="list" aria-label="Pipeline" data-testid={testId}>
      {nodes.map((n, i) => (
        <React.Fragment key={n.key}>
          <button type="button" role="listitem" className="vg-node" aria-pressed={selected === n.key}
                  data-testid={`vg-node-${n.key}`} onClick={() => onSelect?.(n.key)}
                  title={`${n.name}: ${n.state}${n.model ? ", may call a model" : ", no model"}`}>
            <span className="vg-nm"><span className="vg-st" data-s={n.state} aria-hidden />{n.name}</span>
            <span className="vg-meta">{n.meta ?? "—"}</span>
            <span className="vg-cnt">{n.count ?? "—"}</span>
            <span className="vg-tok" data-model={n.model}>{n.tok ?? (n.model ? "model" : "0 tok")}</span>
          </button>
          {i < nodes.length - 1 ? <span className="vg-arrow" aria-hidden>›</span> : null}
        </React.Fragment>
      ))}
    </div>
  );
}

export type LaneState = "done" | "running" | "queued" | "failed";
export type Lane = { name: string; tier: number | null; regions: { key: string; state: LaneState }[]; note?: string };

const LANE_WORD: Record<LaneState, string> = { done: "Done", running: "Running", queued: "Queued", failed: "Not collected" };

/** One square per region, filled in tier order, one lane per group. */
export function Lanes({ lanes, testId = "vg-lanes" }: { lanes: Lane[]; testId?: string }) {
  return (
    <div className="vg-col" style={{ gap: 8 }}>
      <div className="vg-legend">
        {(["done", "running", "queued", "failed"] as LaneState[]).map((s) => (
          <span key={s}><i className={`vg-r-${s}`} aria-hidden />{LANE_WORD[s]}</span>
        ))}
      </div>
      <div className="vg-lanes" data-testid={testId}>
        {lanes.map((l) => {
          const done = l.regions.filter((r) => r.state === "done").length;
          const failed = l.regions.filter((r) => r.state === "failed").length;
          return (
            <div key={l.name} className="vg-lane" data-testid={`vg-lane-${l.name}`}>
              <span><b>{l.name}</b>{l.tier !== null ? ` · priority ${l.tier}` : ""}</span>
              <span className="vg-bar">
                {l.regions.map((r) => <i key={r.key} className={`vg-r-${r.state}`} title={`${r.key}: ${LANE_WORD[r.state]}`} />)}
              </span>
              <span className="vg-mono">{done}/{l.regions.length}{failed ? ` · ${failed} failed` : ""}{l.note ? ` · ${l.note}` : ""}</span>
            </div>
          );
        })}
      </div>
    </div>
  );
}

// ── sparkline ────────────────────────────────────────────────────────────────────────────────

/** A series with its normal band and the anomaly window, as the report and problem cards draw it. */
export function Spark({ values, lo, hi, window: win, label, lines = [] }: {
  values: (number | null)[]; lo?: (number | null)[]; hi?: (number | null)[]; window?: [number, number] | null; label: string;
  /** Threshold lines (P1): Sev2 red, Sev3 amber, drawn across the chart and counted in its scale. */
  lines?: { value: number; band: "sev2" | "sev3" }[];
}) {
  const W = 600, H = 58;
  const n = values.length;
  const all = [...values, ...(lo ?? []), ...(hi ?? []), ...lines.map((l) => l.value)].filter((v): v is number => v !== null && Number.isFinite(v));
  if (n < 2 || !all.length) return <svg className="vg-spark" viewBox={`0 0 ${W} ${H}`} role="img" aria-label={`${label} (no data)`} />;
  const min = Math.min(...all), max = Math.max(...all);
  const span = max - min || 1;
  const x = (i: number) => (i / (n - 1)) * W;
  const y = (v: number) => H - 2 - ((v - min) / span) * (H - 4);
  const path = (arr: (number | null)[]) => arr.map((v, i) => (v === null || !Number.isFinite(v) ? null : `${x(i).toFixed(1)},${y(v).toFixed(1)}`));
  // A gap (missing point) lifts the pen: the next point starts a new segment.
  let line = "";
  let pen = false;
  for (const p of path(values)) {
    if (p === null) { pen = false; continue; }
    line += `${pen ? "L" : "M"}${p}`;
    pen = true;
  }
  let band = "";
  if (lo && hi && lo.length === n && hi.length === n) {
    const up = path(hi).filter(Boolean).join(" ");
    const dn = path(lo).filter(Boolean).reverse().join(" ");
    band = `${up} ${dn}`;
  }
  return (
    <svg className="vg-spark" viewBox={`0 0 ${W} ${H}`} preserveAspectRatio="none" role="img" aria-label={label}>
      {win ? <rect x={x(win[0])} y={0} width={Math.max(1, x(win[1]) - x(win[0]))} height={H}
                   fill="color-mix(in srgb, var(--red) 15%, transparent)" /> : null}
      {band ? <polygon points={band} fill="color-mix(in srgb, var(--accent-text) 16%, transparent)" /> : null}
      {lines.map((l) => (
        <line key={l.band} x1={0} x2={W} y1={y(l.value)} y2={y(l.value)} strokeDasharray="6 4" strokeWidth={1.5}
              stroke={l.band === "sev2" ? "var(--red)" : "var(--amber)"} data-band={l.band} />
      ))}
      <path d={line} fill="none" stroke="var(--ink)" strokeWidth={1.4} vectorEffect="non-scaling-stroke" />
      {win ? <line x1={x(win[0])} x2={x(win[0])} y1={0} y2={H} stroke="var(--red)" strokeDasharray="3 3" vectorEffect="non-scaling-stroke" /> : null}
    </svg>
  );
}

// ── store footer ─────────────────────────────────────────────────────────────────────────────

/** Where a run's data sits and until when. Never a store path: a display name only. */
export function StoreLine({ run, testId = "vg-store" }: { run: VigilRun; testId?: string }) {
  return (
    <div className="vg-card vg-store" data-testid={testId}>
      <Database size={16} aria-hidden />
      <span>
        Data: <b className="vg-mono">{runFolder(run)}</b>
        {run.file_count !== null && run.file_count !== undefined ? <> · {run.file_count} files</> : null}
        {run.bytes ? <> · {fmtBytes(run.bytes)}</> : null}
        {" · "}<b>{keptText(run)}</b>{" · not in the database"}
      </span>
    </div>
  );
}

// ── small layout ─────────────────────────────────────────────────────────────────────────────

export function PageHead({ icon: I, title, sub, children }: { icon: Icon; title: string; sub: string; children?: React.ReactNode }) {
  return (
    <div className="vg-page-h">
      <span className="vg-page-ico" aria-hidden><I size={22} weight="bold" /></span>
      <div className="vg-page-t"><h1>{title}</h1><span>{sub}</span></div>
      {children ? <div className="vg-acts">{children}</div> : null}
    </div>
  );
}

export function Card({ title, sub, actions, children, testId, pad = true }: {
  title?: React.ReactNode; sub?: React.ReactNode; actions?: React.ReactNode; children?: React.ReactNode; testId?: string; pad?: boolean;
}) {
  return (
    <section className={`vg-card${pad ? " vg-pad vg-col" : ""}`} data-testid={testId}>
      {title || actions ? (
        <div className="vg-head">
          {title ? <h3 className="vg-h3">{title}</h3> : null}
          {sub ? <span className="vg-sub">{sub}</span> : null}
          <span className="vg-spacer" />
          {actions}
        </div>
      ) : null}
      {children}
    </section>
  );
}

/** What a read said when it failed, in words, with the way to try again. */
export function ReadError({ error, onRetry, what }: { error: string | null; onRetry?: () => void; what: string }) {
  if (!error) return null;
  return (
    <p className="vg-err" role="alert">
      {what} did not load: {error}{" "}
      {onRetry ? <button type="button" className="text-link" onClick={onRetry}>Try again</button> : null}
    </p>
  );
}

/** A console link from here: identity and place kept, `params` applied (null drops a key). For
 *  a press (the window exists); a rendered href uses useHere, so server and client agree. */
export function here(params: Record<string, string | null | undefined>): string {
  return consoleHref(typeof window === "undefined" ? "" : window.location.search, params);
}

/** `here` for an href drawn during render: the router's search params, the same on the server
 *  and in the browser (no hydration mismatch). */
export function useHere(): (params: Record<string, string | null | undefined>) => string {
  const sp = useSearchParams();
  const search = sp ? `?${sp.toString()}` : "";
  return (params) => consoleHref(search, params);
}
