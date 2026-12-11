"use client";

/**
 * HEALTH & REPORTS (wireframe screens 1, 6, 7; DESIGN §6, §8, §9). The default landing of Operation
 * Vigil: "how healthy were we last week?" in one screen.
 *
 *   Health & Reports   Week of Dec 1–7 · <task> · health model v4      [Health] [Reports 12] [Problems 7] [Incidents] [AI SRE]
 *   ┌ Watch · 84 ┐ 99.93% available (traffic-weighted)   36 / 37 regions collected       [Open report]
 *   Big-6 · tier 0  Unhealthy   │ Frontier · tier 1  Healthy 93 │ …       (groups in priority order)
 *   Region health by day        (a region not collected is grey, never green)
 *
 * It also holds every capability Reliability and AI SRE had (operator, 2026-12-11): the Incidents
 * tab is Reliability's on-call, incident board, learning, autonomy policy and knowledge-graph
 * panel; the AI SRE tab is the capability ledger and the noise report. Both are drawn on the
 * server (their feeds are server reads), so opening one is a navigation, not a client tab switch.
 *
 * Contents come from the run's files on the Vigil store (health.json, problems.json, report/vN.*),
 * streamed by the API after its permission check; Postgres holds only the run index.
 */
import React, { useMemo } from "react";
import { useRouter } from "next/navigation";
import {
  ArrowSquareOut, FileText, Heartbeat, ListChecks, Lock, LockOpen, Plus,
} from "@phosphor-icons/react";

import { AreaHead, Empty, Skeleton, useUrlState, writeUrl, type HeadTab } from "../infra/kit";
import {
  GRADE_TONE, availText, groupsUrl, keptText, manifestUrl, periodText, reportFiles, runFileUrl, runsUrl,
  severityOf, shortDate,
  type HealthFile, type ProblemFile, type Rollup, type VigilGroup, type VigilManifest, type VigilRun,
} from "../../lib/vigil";
import {
  Btn, Card, GradeLegend, GradePill, GradeTile, Heatmap, Pill, ReadError, StoreLine, gradeOfAny, here, useHere, useVigilRead,
  type HeatRow,
} from "./kit";
import { vgWrite } from "./write";
import "../infra/infra.css";
import "./vigil.css";

export type HealthView = "health" | "reports" | "problems" | "incidents" | "sre";
const VIEWS: HealthView[] = ["health", "reports", "problems", "incidents", "sre"];
/** Tabs drawn on the server: a press navigates so the server reads their feeds. */
const SERVER_TABS = new Set<HealthView>(["incidents", "sre"]);

export type HealthUrl = { view: HealthView; run: string | null; problem: string | null };
export function readHealthUrl(search: string): HealthUrl {
  const q = new URLSearchParams(search);
  const v = (q.get("view") ?? "health") as HealthView;
  return { view: VIEWS.includes(v) ? v : "health", run: q.get("run"), problem: q.get("problem") };
}

/** The newest run whose report can still be read (complete, not deleted by retention). */
export function latestReadable(runs: VigilRun[]): VigilRun | null {
  return runs.find((r) => r.status === "complete" && r.available) ?? null;
}

export function HealthHome({ incidents, sre }: {
  projectId: string; actor: string; incidents?: React.ReactNode; sre?: React.ReactNode;
}) {
  const router = useRouter();
  const [url, reread] = useUrlState(readHealthUrl);
  const runs = useVigilRead<{ runs: VigilRun[] }>(runsUrl({ limit: 100 }), 30_000);
  const all = runs.data?.runs ?? [];
  const readable = all.filter((r) => r.status === "complete" && r.available);
  const latest = latestReadable(all);
  const focus = url.run ? all.find((r) => r.run_id === url.run) ?? null : latest;
  const problemsFile = useRunJson<ProblemFile[] | { problems: ProblemFile[] }>(focus?.available ? focus.run_id : null, "problems.json");
  const problems = Array.isArray(problemsFile.data) ? problemsFile.data : problemsFile.data?.problems ?? [];
  const go = (patch: Record<string, string | null>) => { writeUrl(patch, "push"); reread(); };
  const setTab = (key: string) => {
    const view = key as HealthView;
    if (SERVER_TABS.has(view)) {
      router.push(here({ area: "health", view, run: null, problem: null }));
      return;
    }
    go({ view: view === "health" ? null : view, problem: null });
  };
  const tabs: HeadTab[] = [
    { key: "health", label: "Health", tip: "Fleet health for the latest period: grade, availability, groups, regions" },
    { key: "reports", label: "Reports", tip: "Every rendered report, kept until its retention date", count: readable.length || undefined },
    { key: "problems", label: "Problems", tip: "Grouped anomalies from the latest report", count: problems.length || undefined },
    { key: "incidents", label: "Incidents", tip: "On-call, the incident board, learning and autonomy policy (was Reliability)" },
    { key: "sre", label: "AI SRE", tip: "The AI SRE capability ledger and noise report (was AI SRE)" },
  ];

  return (
    <>
    <div className="inf vg" data-testid="vg-health">
      <div className="vg-page-h">
        <span className="vg-page-ico" aria-hidden><Heartbeat size={22} weight="bold" /></span>
        <div className="vg-page-t">
          <h1>Health &amp; Reports</h1>
          <span data-testid="vg-health-sub">
            {focus ? <>Period {periodText(focus.period_start, focus.period_end)} · task <span className="vg-mono">{focus.task_id}</span> · v{focus.version}</>
              : "Scheduled health and anomaly reviews of your fleet"}
          </span>
        </div>
      </div>
      <AreaHead area="vg" title="Health & Reports" tabs={tabs} active={url.view} onTab={setTab} />
      <ReadError error={runs.error} onRetry={runs.refresh} what="The run index" />
      {url.view === "health" ? (
        runs.loading ? <Skeleton testId="vg-health-loading" /> : focus ? (
          <FleetOverview run={focus} problems={problems} onOpenReport={() => go({ view: "reports", run: focus.run_id })}
                         onOpenProblem={(id) => go({ view: "problems", problem: id, run: focus.run_id })} />
        ) : <NoReportsYet />
      ) : null}
      {url.view === "reports" ? (
        url.run && focus ? <ReportView run={focus} onBack={() => go({ run: null })} />
          : <ReportsList runs={all} loading={runs.loading} onOpen={(id) => go({ run: id })} onChanged={runs.refresh} />
      ) : null}
      {url.view === "problems" ? (
        <ProblemsView run={focus} problems={problems} loading={problemsFile.loading} error={problemsFile.error}
                      selected={url.problem} onSelect={(id) => go({ problem: id })} />
      ) : null}
    </div>
    {/* The folded tabs render beside the Vigil frame, not inside it: exactly the sections and
        styles they had as their own areas. */}
    {url.view === "incidents" ? (incidents ?? <Skeleton testId="vg-incidents-loading" />) : null}
    {url.view === "sre" ? (sre ?? <Skeleton testId="vg-sre-loading" />) : null}
    </>
  );
}

// ── reading a run's files ────────────────────────────────────────────────────────────────────

export function useRunManifest(runId: string | null) {
  return useVigilRead<{ manifest: VigilManifest }>(runId ? manifestUrl(runId) : null, 300_000);
}

/** A JSON file of a run, through the API. A missing file is `data: null`, not an error. */
export function useRunJson<T>(runId: string | null, path: string) {
  const got = useVigilRead<T>(runId ? runFileUrl(runId, path) : null, 300_000);
  return { ...got, error: got.errorStatus === 404 ? null : got.error };
}

function NoReportsYet() {
  const here = useHere();
  return (
    <Empty testId="vg-health-empty">
      <div className="vg-col" style={{ alignItems: "flex-start" }}>
        <b>No health report yet.</b>
        <span>A Vigil task rates your fleet's health and finds anomalies on a schedule, then its report lands here.
          Start one from a Grafana dashboard you already watch.</span>
        <div className="vg-acts">
          <a className="button vg-sm" href={here({ area: "tasks", new: "1", view: null })} data-testid="vg-health-new-task">
            <Plus size={15} weight="bold" aria-hidden />New task</a>
          <a className="button secondary vg-sm" href={here({ area: "tasks", view: "regions" })} data-testid="vg-health-regions">
            <ListChecks size={15} aria-hidden />Regions</a>
        </div>
      </div>
    </Empty>
  );
}

// ── screen 1: the fleet overview ─────────────────────────────────────────────────────────────

function FleetOverview({ run, problems, onOpenReport, onOpenProblem }: {
  run: VigilRun; problems: ProblemFile[]; onOpenReport: () => void; onOpenProblem: (id: string) => void;
}) {
  const health = useRunJson<HealthFile>(run.run_id, "health.json");
  const groupsMeta = useVigilRead<{ groups: VigilGroup[] }>(groupsUrl(), 300_000);
  const h = health.data;
  const order = useMemo(() => {
    const meta = new Map((groupsMeta.data?.groups ?? []).map((g) => [g.name, g]));
    return [...(h?.groups ?? [])].sort((a, b) => {
      const ta = meta.get(a.name)?.tier ?? 9, tb = meta.get(b.name)?.tier ?? 9;
      return ta - tb || (meta.get(a.name)?.sort ?? 0) - (meta.get(b.name)?.sort ?? 0) || a.name.localeCompare(b.name);
    }).map((g) => ({ ...g, tier: meta.get(g.name)?.tier ?? null, restricted: meta.get(g.name)?.restricted ?? false }));
  }, [h, groupsMeta.data]);
  if (health.loading) return <Skeleton testId="vg-fleet-loading" />;
  if (!h) {
    return (
      <Card testId="vg-fleet-nohealth">
        <ReadError error={health.error} onRetry={health.refresh} what="This run's health" />
        <p className="vg-note">This run ({periodText(run.period_start, run.period_end)}) wrote no health scores. Its report is under Reports.</p>
        <div className="vg-acts"><Btn icon={FileText} onClick={onOpenReport}>Open report</Btn></div>
      </Card>
    );
  }
  const regions = h.regions ?? [];
  const known = regions.filter((r) => gradeOfAny(r.score, r.grade) !== "unknown");
  const unknown = regions.filter((r) => gradeOfAny(r.score, r.grade) === "unknown");
  const rows = heatRows(order, regions, h.daily);
  return (
    <div className="vg-col" data-testid="vg-fleet">
      <section className="vg-card vg-fleet" data-testid="vg-fleet-head">
        <GradeTile score={h.fleet.score} grade={h.fleet.grade} testId="vg-fleet-grade" />
        <div className="vg-col" style={{ gap: 2 }}>
          <span className="vg-big" data-testid="vg-fleet-avail">{availText(h.fleet.availability)} available</span>
          <span className="vg-note">traffic-weighted{h.model ? ` · ${h.model.name} v${h.model.version}` : ""}</span>
        </div>
        <div className="vg-col" style={{ gap: 2 }}>
          <span className="vg-big" data-testid="vg-fleet-collected">{known.length} / {regions.length}</span>
          <span className="vg-note">regions rated{unknown.length ? ` · ${unknown.slice(0, 2).map((r) => r.name).join(", ")}${unknown.length > 2 ? ` +${unknown.length - 2}` : ""} unknown` : ""}</span>
        </div>
        <span className="vg-spacer" />
        <Btn icon={FileText} testId="vg-open-report" onClick={onOpenReport}>Open report</Btn>
      </section>
      {order.length ? (
        <div className="vg-gcards" data-testid="vg-gcards">
          {order.map((g) => <GroupCard key={g.name} g={g} regions={regions} />)}
        </div>
      ) : null}
      <Card title="Region health" sub={h.daily ? "score per region per day; groups in priority order" : "score per region for the period; groups in priority order"}
            actions={<GradeLegend />} testId="vg-heat-card">
        <Heatmap days={h.daily?.days ?? []} rows={rows} />
      </Card>
      {problems.length ? (
        <Card title="Latest problems" sub={`${problems.length} in this period`} testId="vg-latest-problems">
          <div className="vg-col" style={{ gap: 8 }}>
            {problems.slice(0, 5).map((p) => <ProblemCard key={p.id} p={p} onOpen={() => onOpenProblem(p.id)} />)}
          </div>
        </Card>
      ) : null}
      <StoreLine run={run} />
    </div>
  );
}

function GroupCard({ g, regions }: { g: Rollup & { tier: number | null; restricted: boolean }; regions: Rollup[] }) {
  const grade = gradeOfAny(g.score, g.grade);
  const worst = g.worst ? regions.find((r) => r.name === g.worst) : null;
  return (
    <section className="vg-card vg-gcard" data-testid={`vg-gcard-${g.name}`}>
      <span className="vg-eyebrow">{g.name}{g.tier !== null ? ` · tier ${g.tier}` : ""}</span>
      <span className="vg-gval" data-tone={GRADE_TONE[grade]}><GradeWords score={g.score} grade={g.grade} /></span>
      <span className="vg-s">
        {worst ? `worst: ${worst.name} at ${worst.score === null ? "—" : Math.round(worst.score)} · ` : ""}
        {g.members.length} region{g.members.length === 1 ? "" : "s"} · {availText(g.availability)}
        {g.restricted ? " · restricted view" : ""}{g.partial ? " · partial" : ""}
      </span>
    </section>
  );
}

function GradeWords({ score, grade }: { score: number | null; grade?: string | null }) {
  const g = gradeOfAny(score, grade);
  const words = { healthy: "Healthy", watch: "Watch", at_risk: "At risk", unhealthy: "Unhealthy", unknown: "Unknown" }[g];
  return <>{words}{score !== null && score !== undefined && g !== "unknown" ? ` ${Math.round(score)}` : ""}</>;
}

/** Group rows, each followed by its regions (worst first), for the heatmap. */
export function heatRows(groups: Rollup[], regions: Rollup[], daily?: HealthFile["daily"]): HeatRow[] {
  const byName = new Map(regions.map((r) => [r.name, r]));
  const used = new Set<string>();
  const row = (r: Rollup, group: boolean): HeatRow => ({
    name: group ? r.name : r.name, group,
    days: daily ? (daily.scores[r.name] ?? daily.days.map(() => null)) : [],
    week: r.score,
  });
  const out: HeatRow[] = [];
  for (const g of groups) {
    out.push(row(g, true));
    const members = g.members.map((m) => byName.get(m)).filter((r): r is Rollup => Boolean(r))
      .sort((a, b) => (a.score ?? -1) - (b.score ?? -1));
    for (const m of members) { out.push(row(m, false)); used.add(m.name); }
  }
  const rest = regions.filter((r) => !used.has(r.name));
  if (rest.length) {
    if (groups.length) out.push({ name: "No group", group: true, days: daily ? daily.days.map(() => null) : [], week: null });
    for (const r of rest) out.push(row(r, false));
  }
  return out;
}

// ── problems ─────────────────────────────────────────────────────────────────────────────────

export function ProblemCard({ p, onOpen }: { p: ProblemFile; onOpen: () => void }) {
  const sev = severityOf(p.severity);
  return (
    <article className="vg-prob" data-testid={`vg-prob-${p.id}`}>
      <div className="vg-sev" data-sev={sev.bar} aria-hidden />
      <div className="vg-body">
        <div className="vg-head" style={{ gap: 8 }}>
          <h3 className="vg-h3">{problemTitle(p)}</h3>
          <Pill tone={sev.tone}>{sev.word} · {p.severity}</Pill>
          <Pill tone={p.status === "new" ? "warn" : "mut"}>{p.status}</Pill>
        </div>
        <div className="vg-tags">
          {p.regions.slice(0, 4).map((r, i) => <span key={r} className="vg-tag">{i === 0 && p.origin ? `${r} first` : r}</span>)}
          {p.regions.length > 4 ? <span className="vg-tag">+{p.regions.length - 4} more</span> : null}
          <span className="vg-tag">{new Date(p.start * 1000).toISOString().slice(5, 16).replace("T", " ")} UTC</span>
        </div>
        {p.origin_reason ? <p className="vg-note">{p.origin_reason}</p> : null}
      </div>
      <div className="vg-side">
        <span className="vg-eyebrow">Signals</span>
        {p.signals.slice(0, 3).map((s) => <span key={s} className="vg-mono">{s}</span>)}
        <button type="button" className="text-link" onClick={onOpen} data-testid={`vg-prob-open-${p.id}`}>Open problem</button>
      </div>
    </article>
  );
}

export function problemTitle(p: ProblemFile): string {
  const what = p.services.length ? p.services.slice(0, 2).join(", ") : p.signals.slice(0, 2).join(", ");
  return `${what} · ${p.signals[0] ?? "anomaly"} · ${p.regions.length} region${p.regions.length === 1 ? "" : "s"}`;
}

function ProblemsView({ run, problems, loading, error, selected, onSelect }: {
  run: VigilRun | null; problems: ProblemFile[]; loading: boolean; error: string | null;
  selected: string | null; onSelect: (id: string | null) => void;
}) {
  if (!run) return <NoReportsYet />;
  if (loading) return <Skeleton testId="vg-problems-loading" />;
  const one = selected ? problems.find((p) => p.id === selected) ?? null : null;
  if (one) return <ProblemDetail run={run} p={one} onBack={() => onSelect(null)} />;
  return (
    <div className="vg-col" data-testid="vg-problems">
      <ReadError error={error} what="This run's problems" />
      <span className="vg-sub">Period {periodText(run.period_start, run.period_end)} · ranked by severity, then region tier</span>
      {!problems.length ? <Empty testId="vg-problems-empty">No problems in this period: nothing passed detection and validation.</Empty>
        : [...problems].sort((a, b) => b.severity - a.severity).map((p) => <ProblemCard key={p.id} p={p} onOpen={() => onSelect(p.id)} />)}
    </div>
  );
}

/** Screen 7: one problem. Regions in the order it reached them; validation, tickets and root
 *  cause from the run's files when the pipeline wrote them. */
function ProblemDetail({ run, p, onBack }: { run: VigilRun; p: ProblemFile; onBack: () => void }) {
  const sev = severityOf(p.severity);
  const rca = useRunJson<Record<string, unknown>>(run.run_id, `rca/${p.id}.json`);
  const lead = [...(p.lead_lag ?? [])];
  const regionsInOrder = lead.length ? lead.map((l) => String(l.region ?? "")).filter(Boolean) : p.regions;
  return (
    <div className="vg-col" data-testid="vg-problem">
      <div className="vg-head">
        <button type="button" className="text-link" onClick={onBack} data-testid="vg-problem-back">← Problems</button>
        <h2 className="vg-h3" style={{ fontSize: "1.05rem" }}>{problemTitle(p)}</h2>
        <Pill tone={sev.tone}>{sev.word} · {p.severity}</Pill>
        <Pill tone={p.status === "new" ? "warn" : "mut"}>{p.status}</Pill>
      </div>
      <div className="vg-row">
        <Card title="Regions, in the order it started" testId="vg-problem-regions">
          <div className="vg-col" style={{ gap: 6 }}>
            {regionsInOrder.map((r, i) => {
              const l = lead.find((x) => x.region === r);
              return (
                <div key={r} className="vg-head" style={{ justifyContent: "space-between" }}>
                  <span className="vg-mono" style={{ fontSize: 12 }}>
                    {i === 0 ? "origin · " : ""}{r}{l?.lag_s ? ` · +${Math.round(Number(l.lag_s) / 60)} min` : ""}
                  </span>
                </div>
              );
            })}
          </div>
          {p.origin_reason ? <p className="vg-note">{p.origin_reason}</p> : null}
        </Card>
        <Card title="What it touched" testId="vg-problem-scope">
          <dl className="vg-kv">
            <dt>Services</dt><dd>{p.services.join(", ") || "—"}</dd>
            <dt>Signals</dt><dd className="vg-mono">{p.signals.join(", ")}</dd>
            <dt>Window</dt><dd className="vg-mono">{new Date(p.start * 1000).toISOString().slice(0, 16).replace("T", " ")} → {new Date(p.end * 1000).toISOString().slice(11, 16)} UTC</dd>
            <dt>Findings</dt><dd>{p.finding_ids.length}</dd>
          </dl>
        </Card>
      </div>
      <Card title="Root cause" testId="vg-problem-rca">
        <ReadError error={rca.error} what="The root cause" />
        {rca.data ? <RcaFlow rca={rca.data} /> : <p className="vg-note">No root cause yet. Critical problems get one on their own (at most 3 a run); the rest wait for a click.</p>}
      </Card>
      <StoreLine run={run} />
    </div>
  );
}

/** Cause → first failure → impact, as the wireframe draws it. Whatever the file names them. */
function RcaFlow({ rca }: { rca: Record<string, unknown> }) {
  const steps = [["Cause", rca.cause], ["First failure", rca.first_failure], ["Impact", rca.impact]]
    .filter(([, v]) => typeof v === "string" && v) as [string, string][];
  return (
    <div className="vg-col">
      {typeof rca.confidence === "number" ? <Pill tone="info">Confidence {rca.confidence.toFixed(2)}</Pill> : null}
      <div className="vg-rca">
        {steps.map(([k, v], i) => (
          <React.Fragment key={k}>{i ? <i aria-hidden>→</i> : null}<span><b>{k}</b> · {v}</span></React.Fragment>
        ))}
      </div>
      {!steps.length && typeof rca.summary === "string" ? <p className="vg-note">{rca.summary}</p> : null}
    </div>
  );
}

// ── reports ──────────────────────────────────────────────────────────────────────────────────

function ReportsList({ runs, loading, onOpen, onChanged }: {
  runs: VigilRun[]; loading: boolean; onOpen: (id: string) => void; onChanged: () => void;
}) {
  if (loading) return <Skeleton testId="vg-reports-loading" />;
  if (!runs.length) return <NoReportsYet />;
  return (
    <section className="vg-card" data-testid="vg-reports">
      <div className="vg-table-wrap">
        <table className="vg-table">
          <thead><tr><th>Period</th><th>Task</th><th>State</th><th>Found</th><th>Data</th><th /></tr></thead>
          <tbody>
            {runs.map((r) => (
              <tr key={r.run_id} data-testid={`vg-report-${r.run_id}`} data-clickable={r.available || undefined}
                  onClick={() => { if (r.available && r.status === "complete") onOpen(r.run_id); }}>
                <td><div className="vg-t">{periodText(r.period_start, r.period_end)}</div><div className="vg-s">v{r.version} · {shortDate(r.created_at)}</div></td>
                <td className="vg-mono">{r.task_id}</td>
                <td><RunState run={r} /></td>
                <td className="vg-s">{countsText(r.counts)}</td>
                <td className="vg-s">{keptText(r)}</td>
                <td onClick={(e) => e.stopPropagation()}><HoldButton run={r} onChanged={onChanged} /></td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}

export function RunState({ run }: { run: VigilRun }) {
  if (run.tombstone) return <Pill tone="mut" title={keptText(run)}>Deleted</Pill>;
  if (run.status === "running") return <Pill tone="info">Running</Pill>;
  if (run.status === "failed") return <Pill tone="bad">Failed</Pill>;
  return <Pill tone="ok">Complete</Pill>;
}

export function countsText(c: Record<string, number>): string {
  const parts = Object.entries(c ?? {}).filter(([, v]) => Number.isFinite(v)).map(([k, v]) => `${v} ${k.replace(/_/g, " ")}`);
  return parts.length ? parts.slice(0, 3).join(" · ") : "—";
}

function HoldButton({ run, onChanged }: { run: VigilRun; onChanged: () => void }) {
  const [busy, setBusy] = React.useState(false);
  if (run.tombstone) return null;
  const flip = async () => {
    const reason = run.legal_hold ? "" : window.prompt("Why hold this run's data past retention? (recorded in the audit log)") ?? null;
    if (reason === null) return;
    setBusy(true);
    const got = await vgWrite(`/v1/vigil/runs/${encodeURIComponent(run.run_id)}/legal-hold`, { on: !run.legal_hold, reason },
                              run.legal_hold ? "Release legal hold" : "Put on legal hold", "PUT");
    setBusy(false);
    if (got.ok) onChanged();
  };
  return (
    <Btn icon={run.legal_hold ? LockOpen : Lock} permission="vigil:legal_hold" busy={busy} testId={`vg-hold-${run.run_id}`}
         title={run.legal_hold ? "Let retention delete it on schedule again" : "Keep this run's data past retention (audited)"}
         onClick={flip}>{run.legal_hold ? "Release hold" : "Legal hold"}</Btn>
  );
}

/** Screen 6: the rendered report, newest version first, with what retention says about it. */
function ReportView({ run, onBack }: { run: VigilRun; onBack: () => void }) {
  const manifest = useRunManifest(run.run_id);
  const health = useRunJson<HealthFile>(run.run_id, "health.json");
  const html = reportFiles(manifest.data?.manifest, "html");
  const [version, setVersion] = React.useState<string | null>(null);
  const shown = version ?? html[0] ?? null;
  const h = health.data;
  return (
    <div className="vg-col" data-testid="vg-report-view">
      <div className="vg-head">
        <button type="button" className="text-link" onClick={onBack} data-testid="vg-report-back">← Reports</button>
        {h ? <GradeTile score={h.fleet.score} grade={h.fleet.grade} testId="vg-report-grade" /> : null}
        <div className="vg-col" style={{ gap: 2 }}>
          <h2 className="vg-h3" style={{ fontSize: "1.05rem" }}>{run.task_id} · {periodText(run.period_start, run.period_end)}</h2>
          <span className="vg-note">{h ? <>Availability {availText(h.fleet.availability)} · </> : null}{countsText(run.counts)} · <b>{keptText(run)}</b></span>
        </div>
        <span className="vg-spacer" />
        {html.length > 1 ? (
          <label className="vg-sub">Version{" "}
            <select className="input" value={shown ?? ""} onChange={(e) => setVersion(e.target.value)} data-testid="vg-report-version">
              {html.map((p) => <option key={p} value={p}>{p.replace(/^report\/|\.html$/g, "")}</option>)}
            </select>
          </label>
        ) : null}
        {shown ? (
          <a className="button secondary vg-sm" href={runFileUrl(run.run_id, shown)} target="_blank" rel="noreferrer" data-testid="vg-report-open-new">
            <ArrowSquareOut size={15} aria-hidden />Open on its own</a>
        ) : null}
      </div>
      {h?.groups?.length ? (
        <div className="vg-gcards">
          {h.groups.slice(0, 4).map((g) => (
            <section key={g.name} className="vg-card vg-gcard"><span className="vg-eyebrow">{g.name}</span>
              <GradePill score={g.score} grade={g.grade} /><span className="vg-s">{availText(g.availability)}</span></section>
          ))}
        </div>
      ) : null}
      <ReadError error={manifest.error} onRetry={manifest.refresh} what="This run's files" />
      {manifest.loading ? <Skeleton testId="vg-report-loading" /> : shown ? (
        // Sandboxed: the API serves it with a CSP sandbox too, so a report can run nothing.
        <iframe className="vg-report-frame" title={`Report ${run.task_id} ${periodText(run.period_start, run.period_end)}`}
                sandbox="" src={runFileUrl(run.run_id, shown)} data-testid="vg-report-frame" />
      ) : (
        <Card testId="vg-report-nohtml">
          <p className="vg-note">This run holds no rendered report. Its files:</p>
          <div className="vg-tags">{(manifest.data?.manifest.files ?? []).map((f) => (
            <a key={f.path} className="vg-tag" href={runFileUrl(run.run_id, f.path)} target="_blank" rel="noreferrer">{f.path}</a>
          ))}</div>
        </Card>
      )}
      <StoreLine run={run} />
    </div>
  );
}
