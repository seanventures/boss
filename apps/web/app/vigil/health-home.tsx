"use client";

/**
 * HEALTH & REPORTS (wireframe screens 1, 6, 7; DESIGN §6, §8, §9). The default landing of Operation
 * Vigil: "how healthy were we last week?" in one screen.
 *
 *   Health & Reports   Week of Dec 1–7 · <task> · health model v4      [Health] [Reports 12] [Problems 7] [Incidents] [AI SRE]
 *   ┌ Watch · 84 ┐ 99.93% available (traffic-weighted) ▼ 0.04 vs last week   36 / 37 regions collected   [Open report]
 *   Highest traffic · priority 0  Unhealthy 58 │ Newest regions · priority 1  Healthy 93 │ …       (groups in priority order)
 *   Region health by day        (a region not collected is grey, never green)
 *
 * Everything here is the run's report document (anomaly_report.v1, GET /v1/vigil/reports/{run}/json),
 * streamed from the Vigil store after the API's permission check; Postgres holds only the run index.
 *
 * It also holds every capability Reliability and AI SRE had (operator, 2026-12-11): the Incidents
 * tab is Reliability's on-call, incident board, learning, autonomy policy and knowledge-graph
 * panel; the AI SRE tab is the capability ledger and the noise report. Both are drawn on the
 * server (their feeds are server reads), so opening one is a navigation, not a client tab switch.
 */
import React, { useEffect, useMemo, useState } from "react";
import { useGate } from "../../components/gated";
import { PublishReview } from "./confluence";
import { GettingStarted, GettingStartedButton } from "./getting-started";
import { StartFromDashboardButton } from "./start-dashboard";
import { FailedRun, endedWithoutReport, newerFailure } from "./failed-run";
import { NotConnected, useConnections } from "./connections";
import { CreateFix, FeedbackBar, InvestigateButton, RootCauseAttempts, SkillContextCard, projectsFor, reposFor, skillsFor } from "./problem-actions";
import { useRouter } from "next/navigation";
import {
  ArrowLeft, ArrowRight, ArrowSquareOut, ChatCircleDots, FileText, Heartbeat, ListChecks, Lock, LockOpen, Plus,
} from "@phosphor-icons/react";

import { AreaHead, Empty, Skeleton, useUrlState, writeUrl, type HeadTab } from "../infra/kit";
import { openDockAbout } from "../../lib/dock-subject";
import {
  GRADE_TONE, LEARNING_BASELINE_TIP, availText, breachDetail, breachesOf, contentReadError, dayLabel, sevWords, isLearningBaseline, keptText, manifestUrl,
  openProblems, periodText, reportUrl, reportVersions, reportVersionsUrl, runFileUrl, type ReportVersion, runsUrl, setLegalHold, severityOf, shortDate, tasksUrl,
  PREVIEW_AGENT_SKIPPED, suspectsFromReport, timezoneSuspect, validationRows,
  type HealthSkillModel, type ReportDoc, type ReportProblem, type Sparkline, type TimezoneSuspect, type VigilManifest, type VigilRun,
} from "../../lib/vigil";
import {
  Btn, Card, Chip, GradeLegend, GradeTile, Heatmap, Pill, ReadError, Spark, StoreLine, gradeOfAny, here, useHere, useVigilRead,
  type HeatRow,
} from "./kit";
import { showToast } from "../client-forms";
import "../infra/infra.css";
import "./vigil.css";

export type HealthView = "health" | "reports" | "problems" | "incidents" | "sre";
const VIEWS: HealthView[] = ["health", "reports", "problems", "incidents", "sre"];
/** Tabs drawn on the server: a press navigates so the server reads their feeds. */
const SERVER_TABS = new Set<HealthView>(["incidents", "sre"]);

export type HealthUrl = { view: HealthView; run: string | null; problem: string | null;
  /** A pending Confluence publish of the run's report (its consent id) and the decision answering it. */
  publish: string | null; decision: string | null };
export function readHealthUrl(search: string): HealthUrl {
  const q = new URLSearchParams(search);
  const v = (q.get("view") ?? "health") as HealthView;
  return { view: VIEWS.includes(v) ? v : "health", run: q.get("run"), problem: q.get("problem"),
           publish: q.get("publish"), decision: q.get("decision") };
}

/** A dry run's index row carries its task id with `-dry` (vigil/tasks.py DRY_SUFFIX): never a report. */
export const isDryRun = (r: Pick<VigilRun, "task_id">) => r.task_id.endsWith("-dry");

/** The newest real run whose report can still be read (complete, not deleted, not a dry run). */
export function latestReadable(runs: VigilRun[]): VigilRun | null {
  return runs.find((r) => r.status === "complete" && r.available && !isDryRun(r)) ?? null;
}

export function useReport(runId: string | null) {
  const got = useVigilRead<ReportDoc>(runId ? reportUrl(runId, "json") : null, 300_000);
  return { ...got, error: contentReadError(got.errorStatus, got.error) };
}

/** What the latest real report suspects about region timezones (S2's finding notes). */
export function useTimezoneSuspects(): Record<string, TimezoneSuspect> {
  const runs = useVigilRead<{ runs: VigilRun[] }>(runsUrl({ limit: 20 }), 300_000);
  const latest = latestReadable(runs.data?.runs ?? []);
  const report = useReport(latest ? latest.run_id : null);
  return useMemo(() => suspectsFromReport(report.data), [report.data]);
}

/** A run named in the link that the index does not hold: gone, or restricted to people who may
 *  see restricted regions (the API leaves such runs out rather than saying they exist). */
export const HIDDEN_RUN = "This run is not there: it was removed, or it covers restricted regions you are not allowed to see.";

export function HealthHome({ projectId, actor, incidents, sre }: {
  projectId: string; actor: string; incidents?: React.ReactNode; sre?: React.ReactNode;
}) {
  const router = useRouter();
  const [url, reread] = useUrlState(readHealthUrl);
  // EACH TAB ON ITS OWN PERMISSION (review of #541): the Vigil tabs need vigil:read, the folded
  // Incidents and AI SRE tabs reliability:read, so a role that read Reliability keeps it here.
  const canVigil = useGate("vigil:read").allowed;
  const canReliability = useGate("reliability:read").allowed;
  const runs = useVigilRead<{ runs: VigilRun[] }>(canVigil ? runsUrl({ limit: 100 }) : null, 30_000);
  const landOnIncidents = !canVigil && canReliability && !SERVER_TABS.has(url.view);
  useEffect(() => {
    if (landOnIncidents) router.replace(here({ area: "health", view: "incidents", run: null, problem: null }));
  }, [landOnIncidents, router]);
  const all = (runs.data?.runs ?? []).filter((r) => !isDryRun(r));
  const readable = all.filter((r) => r.status === "complete" && r.available);
  const latest = latestReadable(all);
  // A link that names a run opens it even when it is a dry run (its problem page says the agent
  // check was skipped, BOSSAPP-1689); lists and the latest report never show dry runs.
  const focus = url.run ? (runs.data?.runs ?? []).find((r) => r.run_id === url.run) ?? null : latest;
  // N-4: the newest run failed or was stopped, after the last good report. Said on every Vigil tab.
  const failure = url.run ? null : newerFailure(all, latest);
  const report = useReport(focus?.available && focus.status === "complete" ? focus.run_id : null);
  const doc = report.data;
  // ONE WAITING STATE for a deep link: the run index comes first (no run yet is not "no
  // report"), then the run's report. Either still on its way shows the skeleton, never an empty.
  const waiting = runs.loading || Boolean(focus && focus.status === "complete" && focus.available && !doc && !report.error);
  const problems = openProblems(doc);
  const go = (patch: Record<string, string | null>) => { writeUrl(patch, "push"); reread(); };
  const setTab = (key: string) => {
    const view = key as HealthView;
    if (SERVER_TABS.has(view)) {
      router.push(here({ area: "health", view, run: null, problem: null }));
      return;
    }
    go({ view: view === "health" ? null : view, problem: null, publish: null, decision: null, ...(view === "reports" ? { run: null } : {}) });
  };
  const allTabs: HeadTab[] = [
    { key: "health", label: "Health", tip: "Fleet health for the latest period: grade, availability, groups, regions" },
    { key: "reports", label: "Reports", tip: "Every rendered report, kept until its retention date", count: readable.length || undefined },
    { key: "problems", label: "Problems", tip: "Grouped anomalies from the latest report", count: problems.length || undefined },
    { key: "incidents", label: "Incidents", tip: "On-call, the incident board, learning and autonomy policy (was Reliability)" },
    { key: "sre", label: "AI SRE", tip: "The AI SRE capability ledger and noise report (was AI SRE)" },
  ];
  const tabs = allTabs.filter((t) => (SERVER_TABS.has(t.key as HealthView) ? canReliability : canVigil));
  const model = doc?.appendix.health_models?.[0];

  return (
    <>
    <div className="inf vg" data-testid="vg-health">
      <div className="vg-page-h">
        <span className="vg-page-ico" aria-hidden><Heartbeat size={22} weight="bold" /></span>
        <div className="vg-page-t">
          <h1>Health &amp; Reports</h1>
          <span data-testid="vg-health-sub">
            {doc ? <>Period {periodText(doc.period.start, doc.period.end)} · {doc.task.name}{model?.version ? ` · health model ${model.name ?? ""} v${model.version}` : ""}</>
              : "Scheduled health and anomaly reviews of your fleet"}
          </span>
        </div>
        <div className="vg-acts" style={{ marginLeft: "auto" }}>
          <GettingStartedButton />
          <StartFromDashboardButton />
        </div>
      </div>
      <AreaHead area="vg" title="Health & Reports" tabs={tabs} active={url.view} onTab={setTab} />
      <ReadError error={runs.error} onRetry={runs.refresh} what="The run index" />
      {url.run && !focus && !waiting ? <p className="vg-note" role="status" data-testid="vg-run-hidden">{HIDDEN_RUN}</p> : null}
      {landOnIncidents ? <Skeleton testId="vg-health-moving" /> : null}
      {canVigil && failure && !SERVER_TABS.has(url.view) ? <FailedRun run={failure} lastGood={latest} /> : null}
      {!canVigil && !SERVER_TABS.has(url.view) ? null : url.view === "health" ? (
        waiting ? <Skeleton testId="vg-health-loading" />
          : focus && doc ? (
            <FleetOverview run={focus} doc={doc} onOpenReport={() => go({ view: "reports", run: focus.run_id })}
                           onOpenProblem={(id) => go({ view: "problems", problem: id, run: focus.run_id })} />
          ) : focus && endedWithoutReport(focus) ? <FailedRun run={focus} testId="vg-focus-failed" />
          : focus ? <NoReportDoc run={focus} error={report.errorStatus === 403 ? null : report.error} onRetry={report.refresh}
                                 denied={report.errorStatus === 403} /> : failure ? null : <NoReportsYet />
      ) : null}
      {canVigil && url.view === "reports" ? (
        url.run && url.publish ? <PublishReview runId={url.run} consentId={url.publish} decisionId={url.decision} actor={actor}
                                                onBack={() => go({ publish: null, decision: null })} />
        : url.run && focus ? <ReportView run={focus} doc={doc} versions={all.filter((r) => r.task_id === focus.task_id && r.period_start === focus.period_start)}
                                       onBack={() => go({ run: null })} onVersion={(id) => go({ run: id })} onChanged={runs.refresh} />
          : <ReportsList runs={all} loading={runs.loading} onOpen={(id) => go({ run: id })} onChanged={runs.refresh} />
      ) : null}
      {canVigil && url.view === "problems" ? (
        waiting ? <Skeleton testId="vg-problems-loading" /> : !focus ? (failure ? null : <NoReportsYet />)
          : endedWithoutReport(focus) ? <FailedRun run={focus} testId="vg-focus-failed" />
          : <ProblemsView run={focus} doc={doc} error={report.errorStatus === 403 ? null : report.error} denied={report.errorStatus === 403}
                          selected={url.problem} onSelect={(id) => go({ problem: id })}
                          onChanged={() => { runs.refresh(); report.refresh(); }} projectId={projectId} />
      ) : null}
    </div>
    {/* The folded tabs render beside the Vigil frame, not inside it: exactly the sections and
        styles they had as their own areas. */}
    {url.view === "incidents" && canReliability ? (incidents ?? <Skeleton testId="vg-incidents-loading" />) : null}
    {url.view === "sre" && canReliability ? (sre ?? <Skeleton testId="vg-sre-loading" />) : null}
    {SERVER_TABS.has(url.view) && !canReliability ? (
      <p className="vg-note" data-testid="vg-no-reliability">Incidents and AI SRE need permission to read reliability (reliability:read).</p>
    ) : null}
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
  return { ...got, error: contentReadError(got.errorStatus, got.error) };
}

function NoReportsYet() {
  const here = useHere();
  return (
    <GettingStarted testId="vg-start" fallback={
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
    </Empty>} />
  );
}

function NoReportDoc({ run, error, onRetry, denied = false }: { run: VigilRun; error: string | null; onRetry: () => void;
  /** The report read was refused (403): the viewer cannot read run content, the report exists. */
  denied?: boolean }) {
  if (denied) {
    return (
      <Card testId="vg-fleet-denied">
        <p className="vg-note" role="status" data-testid="vg-no-access">
          <b>You don't have access to this run's results.</b> The report for {periodText(run.period_start, run.period_end)} exists;
          reading it needs permission to read run content (run_content:read). Ask an owner or an SRE lead for it.</p>
        <StoreLine run={run} />
      </Card>
    );
  }
  return (
    <Card testId="vg-fleet-nodoc">
      <ReadError error={error} onRetry={onRetry} what="This run's report" />
      <p className="vg-note">The run for {periodText(run.period_start, run.period_end)} wrote no report document. Its files are in the run view.</p>
      <StoreLine run={run} />
    </Card>
  );
}

// ── screen 1: the fleet overview ─────────────────────────────────────────────────────────────

function delta(now: number | null, then: number | null): { text: string; cls: string } | null {
  if (now === null || then === null || !Number.isFinite(now) || !Number.isFinite(then)) return null;
  const pts = (now - then) * 100;
  if (Math.abs(pts) < 0.005) return { text: "— 0.00 pts", cls: "vg-sub" };
  return { text: `${pts < 0 ? "▼" : "▲"} ${Math.abs(pts).toFixed(2)} pts`, cls: pts < 0 ? "vg-err" : "vg-sub" };
}

function FleetOverview({ run, doc, onOpenReport, onOpenProblem }: {
  run: VigilRun; doc: ReportDoc; onOpenReport: () => void; onOpenProblem: (id: string) => void;
}) {
  const f = doc.fleet;
  const d = delta(f.availability, f.availability_last_week);
  const rows = useMemo(() => heatRowsFromReport(doc), [doc]);
  const problems = openProblems(doc);
  return (
    <div className="vg-col" data-testid="vg-fleet">
      <section className="vg-card vg-fleet" data-testid="vg-fleet-head">
        <GradeTile score={f.score} grade={f.grade} testId="vg-fleet-grade" />
        <div className="vg-col" style={{ gap: 2 }}>
          <span className="vg-big" data-testid="vg-fleet-avail">{availText(f.availability)} available</span>
          <span className="vg-note">traffic-weighted
            {d ? <> · <span className={d.cls}>{d.text}</span> vs last week</> : null}
            {f.availability_4w_avg !== null ? ` · 4-wk avg ${availText(f.availability_4w_avg)}` : ""}</span>
        </div>
        <div className="vg-col" style={{ gap: 2 }}>
          <span className="vg-big" data-testid="vg-fleet-collected">{f.regions_collected} / {f.regions_total}</span>
          <span className="vg-note">regions collected{f.not_collected.length ? ` · ${f.not_collected.slice(0, 2).map((n) => `${n.region}: ${n.reason}`).join("; ")}${f.not_collected.length > 2 ? ` +${f.not_collected.length - 2}` : ""}` : ""}</span>
        </div>
        <span className="vg-spacer" />
        <Btn icon={FileText} testId="vg-open-report" onClick={onOpenReport}>Open report</Btn>
      </section>
      {f.why.length ? <p className="vg-note" data-testid="vg-fleet-why">Why: {f.why.slice(0, 3).join(" · ")}</p> : null}
      {doc.groups.length ? (
        <div className="vg-gcards" data-testid="vg-gcards">
          {doc.groups.map((g) => {
            const grade = gradeOfAny(g.score, g.grade);
            const worst = g.worst_region ? doc.regions.find((r) => r.region === g.worst_region) : null;
            return (
              <section key={g.name} className="vg-card vg-gcard" data-testid={`vg-gcard-${g.name}`}>
                <span className="vg-eyebrow">{g.name} · priority {g.tier}</span>
                <span className="vg-gval" data-tone={GRADE_TONE[grade]}>{gradeWords(g.score, g.grade)}</span>
                {g.score === null && g.why?.length ? <span className="vg-s">{g.why[0]}</span> : null}
                <span className="vg-s">
                  {worst ? `worst${g.tier === 0 ? "-of" : ""}: ${worst.region} at ${worst.score === null ? "—" : Math.round(worst.score)} · ` : ""}
                  {g.regions.length} region{g.regions.length === 1 ? "" : "s"}
                  {g.availability_control !== null ? ` · control plane ${availText(g.availability_control)}` : ""}
                  {g.availability_data !== null ? ` · data plane ${availText(g.availability_data)}` : ""}
                  {g.partial ? " · partial" : ""}
                </span>
              </section>
            );
          })}
        </div>
      ) : null}
      <Card title="Region health by day" sub="score per region per day; groups in priority order" actions={<GradeLegend />} testId="vg-heat-card">
        {doc.fleet.score === null && doc.fleet.regions_collected > 0 && (
          <p className="vg-note">Metrics collected in {doc.fleet.regions_collected} of {doc.fleet.regions_total} regions. {doc.fleet.why?.join(". ")}</p>
        )}
        <Heatmap days={(doc.heatmap.days ?? []).map(dayLabel)} rows={rows} />
      </Card>
      {problems.length ? (
        <Card title="Latest problems" sub={`${problems.length} open in this period`} testId="vg-latest-problems">
          <div className="vg-col" style={{ gap: 8 }}>
            {problems.slice(0, 5).map((p) => <ProblemCard key={p.id} p={p} onOpen={() => onOpenProblem(p.id)} />)}
          </div>
        </Card>
      ) : <p className="vg-note" data-testid="vg-no-problems">No metric problems passed detection and validation in this period.</p>}
      {(() => {
        // THRESHOLD BREACHES (P1, S4's report section): each signal past its own Sev2/Sev3 line,
        // longest first; one-bucket spikes counted apart, never as incidents.
        const { breaches, spikes } = breachesOf(doc);
        if (!breaches.length && !spikes.length) return null;
        const sorted = [...breaches].sort((x, y) => (x.band === y.band ? (y.minutes ?? 0) - (x.minutes ?? 0) : x.band === "sev2" ? -1 : 1));
        return (
          <details data-testid="vg-threshold-breaches"><summary>Alert annotations ({sorted.length})</summary>
            {sorted.slice(0, 8).map((b, i) => (
              <div key={i} className="vg-head" style={{ gap: 8 }}>
                <Pill tone={b.band === "sev2" ? "bad" : "warn"} testId={`vg-breach-sev-${i}`}>{sevWords(b)}</Pill>
                <b>{b.signal_title || b.signal}</b>
                {b.service ? <span className="vg-s">{b.service}</span> : null}
                <span className="vg-s" data-testid={`vg-breach-detail-${i}`}>{breachDetail(b)}</span>
              </div>
            ))}
            {sorted.length > 8 ? <span className="vg-sub">+{sorted.length - 8} more</span> : null}
            <span className="vg-sub" data-testid="vg-breach-spikes">{spikes.length} one-bucket spike{spikes.length === 1 ? "" : "s"} ignored</span>
          </details>
        );
      })()}
      {doc.incidents?.length || doc.ticket_coverage?.notes.length ? (
        <Card title="Filed incidents" sub="Source tickets and evidence from the report window" testId="vg-incidents">
          {doc.incidents?.map((t) => (
            <details key={t.url || t.key}>
              <summary><b>Sev{t.severity} · {t.key}</b> · {t.title}</summary>
              <p className="vg-s">{t.regions.join(", ")} · Filed {t.created_at}</p>
              <dl>
                <dt>Cause reported in ticket</dt><dd>{t.reported_cause || "Unknown"}</dd>
                <dt>Customer impact reported in ticket</dt><dd>{t.reported_impact || "Unverified"}</dd>
                <dt>Mitigation</dt><dd>{t.mitigation || "Unverified"}</dd>
                <dt>Metric associations</dt><dd>{t.metric_matches.map(m => m.id + " (" + m.reasons.join(", ") + ")").join(" · ") || "No matching metric problem"}</dd>
              </dl>
              {t.entity_matches?.map(m => <p key={m.rule}>{m.rule} · {m.weekly_entities} referenced entities crossed during the week, {m.nearby_entities} within 30 minutes of start or filing · {m.alarm_tickets.join(", ")}</p>)}
              {t.alarm_checks?.map(a => <p key={a.rule}>{a.rule} · {a.status === "observed" ? a.positive_entities + " distinct " + a.entity_label + " values crossed in the report week" : a.status} <ChartLink url={a.grafana_url} label="Inspect alarm" /></p>)}
              {t.window_evidence?.map(w => <p key={w.signal}>{w.signal} · {w.samples} samples within 30 minutes of {w.anchor}{w.peak != null ? " · peak " + w.peak : ""} <ChartLink url={w.grafana_url} label="Inspect metric window" /></p>)}
              {/^https?:\/\//i.test(t.url) ? <a className="text-link" href={t.url} target="_blank" rel="noreferrer">Open ticket <ArrowSquareOut size={12} aria-hidden /></a> : null}
            </details>
          ))}
          {doc.ticket_coverage?.notes.map(n => <p key={n} className="vg-note">{n}</p>)}
        </Card>
      ) : null}
      {doc.weekly_trends?.length ? (
        <Card title="Weekly trends" sub="Largest changes per region across the same series and UTC slots" testId="vg-weekly-trends">
          <details><summary>Compare {doc.weekly_trends.length} weekly means</summary>
            {doc.weekly_trends.map((w, i) => <p key={i}><b>{w.region} · {w.signal}</b><br />
              The weekly average {w.current > w.previous ? "rose" : "fell"} from {Number(w.previous.toPrecision(4))} to {Number(w.current.toPrecision(4))} {w.unit || ""}.
              {" · "}{w.change_pct == null ? "from zero" : w.change_pct.toFixed(1) + "%"}
              {" · "}{w.series} series · {Math.round(w.coverage * 100)}% paired coverage. {w.excursion_days ? `Samples exceeded the previous range on ${w.excursion_days} of 7 days.` : w.excursion_days === 0 ? "Samples stayed within the prior range." : ""} <ChartLink url={w.excursion_url || w.grafana_url} label={w.excursion_url ? "View excursion" : "Compare the week"} /></p>)}
          </details>
        </Card>
      ) : null}
      {doc.customer_impact_spikes?.length ? (
        <Card title="Ticket spikes no problem explains" sub="customers felt something the metrics did not show" testId="vg-ticket-spikes">
          {doc.customer_impact_spikes.slice(0, 5).map((s) => (
            <div key={s.start} className="vg-head" style={{ gap: 8 }}>
              <span className="vg-mono" style={{ fontSize: 12 }}>{s.start.slice(5, 16).replace("T", " ")}</span>
              <Pill tone="warn">{s.count} tickets · usual {s.usual_per_hour}/h</Pill>
              {s.common_words?.length ? <span className="vg-s">{s.common_words.slice(0, 5).join(", ")}</span> : null}
            </div>
          ))}
        </Card>
      ) : null}
      <StoreLine run={run} />
    </div>
  );
}

function ChartLink({ url, label }: { url?: string; label: string }) {
  return url && /^https?:\/\//i.test(url)
    ? <a className="text-link" href={url} target="_blank" rel="noreferrer">{label}</a> : null;
}

export function gradeWords(score: number | null, grade?: string | null): string {
  const g = gradeOfAny(score, grade);
  const words = { healthy: "Healthy", watch: "Watch", at_risk: "At risk", unhealthy: "Unhealthy", unknown: "Unknown" }[g];
  return `${words}${score !== null && score !== undefined && g !== "unknown" ? ` ${Math.round(score)}` : ""}`;
}

/** Heatmap rows from the report: each group (priority order) with its week score, then its regions
 *  (worst first) with their day cells; a region in no group last. Group rows have no day cells:
 *  the report scores days per region only, and nothing here invents a group's day. */
export function heatRowsFromReport(doc: Pick<ReportDoc, "groups" | "regions" | "heatmap">): HeatRow[] {
  const cells = new Map((doc.heatmap.rows ?? []).map((r) => [r.region, r.cells.map((c) => c.score)]));
  const days = doc.heatmap.days ?? [];
  const region = (name: string): HeatRow => {
    const r = doc.regions.find((x) => x.region === name);
    return { name, days: cells.get(name) ?? days.map(() => null), week: r?.score ?? null };
  };
  const used = new Set<string>();
  const out: HeatRow[] = [];
  for (const g of doc.groups) {
    out.push({ name: `${g.name} · priority ${g.tier}`, group: true, days: [], week: g.score });
    // A region in several groups (eu-west-1: Highest traffic and EU) shows once, under the first of them
    // in priority order; the later group keeps its own week score.
    const members = g.regions.filter((m) => !used.has(m)).sort((a, b) => (region(a).week ?? -1) - (region(b).week ?? -1));
    for (const m of members) { out.push(region(m)); used.add(m); }
  }
  const rest = doc.regions.map((r) => r.region).filter((r) => !used.has(r));
  if (rest.length && doc.groups.length) out.push({ name: "No group", group: true, days: [], week: null });
  for (const r of rest) out.push(region(r));
  return out;
}

// ── problems ─────────────────────────────────────────────────────────────────────────────────

const VERDICT: Record<string, { word: string; tone: "ok" | "warn" | "bad" | "mut" }> = {
  confirmed: { word: "Confirmed", tone: "ok" }, inconclusive: { word: "Inconclusive", tone: "warn" },
  rejected: { word: "Rejected", tone: "mut" }, unvalidated: { word: "Not validated", tone: "mut" },
};

/** The report's sparkline (epoch times) as the Spark component draws it: the window as indices. */
export function sparkProps(sp: Sparkline | null | undefined): { values: (number | null)[]; lo: (number | null)[]; hi: (number | null)[]; window: [number, number] | null } | null {
  if (!sp || !sp.t?.length) return null;
  const idx = (ts: number) => {
    const i = sp.t.findIndex((t) => t >= ts);
    return i < 0 ? sp.t.length - 1 : i;
  };
  return { values: sp.v, lo: sp.band_lo, hi: sp.band_hi, window: [idx(sp.window[0]), idx(sp.window[1])] };
}

function rootCauseSteps(rc: Record<string, unknown> | null): [string, string][] {
  if (!rc) return [];
  return ([["Cause", rc.cause], ["First failure", rc.first_failure], ["Impact", rc.impact]] as [string, unknown][])
    .filter(([, v]) => typeof v === "string" && v) as [string, string][];
}

export function ProblemCard({ p, onOpen }: { p: ReportProblem; onOpen: () => void }) {
  const sev = severityOf(p.severity);
  const v = VERDICT[p.verdict] ?? VERDICT.unvalidated;
  const spark = sparkProps(p.sparkline);
  const first = [...p.findings].sort((a, b) => a.start_ts - b.start_ts)[0];
  const steps = rootCauseSteps(p.root_cause);
  return (
    <article className="vg-prob" data-testid={`vg-prob-${p.id}`}>
      <div className="vg-sev" data-sev={sev.bar} aria-hidden />
      <div className="vg-body">
        <div className="vg-head" style={{ gap: 8 }}>
          <h3 className="vg-h3">{p.title}</h3>
          <Pill tone={sev.tone}>{sev.word} · {p.severity}</Pill>
          <Pill tone={v.tone}>{v.word}</Pill>
          {p.status !== "new" ? <Pill tone="mut">{p.status}</Pill> : null}
          {p.findings.some(isLearningBaseline) ? <LearningPill testId={`vg-prob-learning-${p.id}`} /> : null}
        </div>
        {spark ? <Spark {...spark} label={`${p.sparkline?.signal ?? "signal"} against its normal range`} /> : null}
        <div className="vg-tags">
          {[...p.regions].sort((a, b) => Number(b === first?.region) - Number(a === first?.region)).slice(0, 4).map((r) => (
            <span key={r} className="vg-tag">{first?.region === r && first.start ? `${r} first, ${first.start.slice(11, 16)}` : r}</span>
          ))}
          {p.regions.length > 4 ? <span className="vg-tag">+{p.regions.length - 4} more</span> : null}
          {first?.z !== null && first?.z !== undefined ? <span className="vg-tag">z {first.z.toFixed(1)}</span> : null}
        </div>
        {steps.length ? (
          <div className="vg-rca">
            {steps.map(([k, val], i) => <React.Fragment key={k}>{i ? <i aria-hidden>→</i> : null}<span>{k}: {val}</span></React.Fragment>)}
          </div>
        ) : null}
      </div>
      <div className="vg-side">
        <span className="vg-eyebrow">Customer impact</span>
        {p.tickets.length ? p.tickets.slice(0, 3).map((t, i) => <span key={String(t.key ?? i)}>{String(t.key ?? "")} {String(t.title ?? "")}</span>)
          : <span className="vg-s">No matching tickets</span>}
        <Btn icon={ArrowRight} testId={`vg-prob-open-${p.id}`} onClick={onOpen}>Open problem</Btn>
      </div>
    </article>
  );
}

function ProblemsView({ run, doc, error, selected, onSelect, onChanged, projectId, denied = false }: {
  run: VigilRun; doc: ReportDoc | null; error: string | null; selected: string | null; onSelect: (id: string | null) => void; onChanged: () => void;
  projectId: string; denied?: boolean;
}) {
  const problems = openProblems(doc);
  const one = selected ? problems.find((p) => p.id === selected) ?? null : null;
  // No report, no claim: "no open problems" needs a report that says so (N-4).
  if (!doc) {
    return (
      <div className="vg-col" data-testid="vg-problems">
        <ReadError error={error} what="This run's problems" />
        {error ? null : <NoReportDoc run={run} error={null} onRetry={() => {}} denied={denied} />}
      </div>
    );
  }
  if (one) return <ProblemDetail run={run} p={one} onBack={() => onSelect(null)} suspects={suspectsFromReport(doc)}
                                models={skillsFor(doc?.appendix.health_models, one.services)} onChanged={onChanged} projectId={projectId} />;
  return (
    <div className="vg-col" data-testid="vg-problems">
      <ReadError error={error} what="This run's problems" />
      <span className="vg-sub">Period {periodText(run.period_start, run.period_end)} · ranked by severity, then region priority, then customer impact</span>
      {!problems.length ? <Empty testId="vg-problems-empty">No open problems in this period: nothing passed detection and validation.</Empty>
        : problems.map((p) => <ProblemCard key={p.id} p={p} onOpen={() => onSelect(p.id)} />)}
      {doc?.pattern_shifts.length ? (
        <Card title="Weekly pattern shifts" sub="findings, not incidents" testId="vg-shifts">
          <div className="vg-tags">{doc.pattern_shifts.map((f) => <span key={f.id} className="vg-tag" title={isLearningBaseline(f) ? LEARNING_BASELINE_TIP : undefined}>{f.region} · {f.signal}{isLearningBaseline(f) ? " · learning baseline" : ""}</span>)}</div>
        </Card>
      ) : null}
    </div>
  );
}

/** Screen 7: one problem. Its findings in the order they started, each with its validation
 *  checks; tickets; the root cause and the way to ask for one. */
/** The agent's own reason a root cause failed or came back empty (S5: `reason`/`error`, else the summary). */
export function rcaReason(card: Record<string, unknown>): string {
  for (const k of ["agent_reason", "reason", "error", "detail", "summary"]) {
    const v = card[k];
    if (typeof v === "string" && v.trim()) return v.trim();
  }
  return "";
}

function ProblemDetail({ run, p, onBack, suspects = {}, models = [], onChanged = () => {}, projectId = null }: {
  run: VigilRun; p: ReportProblem; onBack: () => void; suspects?: Record<string, TimezoneSuspect>; projectId?: string | null;
  /** The health skills covering this problem's services (report appendix), for its context and fix. */
  models?: HealthSkillModel[]; onChanged?: () => void;
}) {
  const sev = severityOf(p.severity);
  const v = VERDICT[p.verdict] ?? VERDICT.unvalidated;
  const spark = sparkProps(p.sparkline);
  const findings = [...p.findings].sort((a, b) => a.start_ts - b.start_ts);
  const t0 = findings[0]?.start_ts;
  const steps = rootCauseSteps(p.root_cause);
  const checkRows = validationRows(p);
  const conn = useConnections(projectId);
  const ask = (question: string) => openDockAbout({ subject: null, question, role: null, history: "push" });
  return (
    <div className="vg-col" data-testid="vg-problem">
      <div className="vg-head">
        <Btn icon={ArrowLeft} onClick={onBack} testId="vg-problem-back" title="Back">Problems</Btn>
        <h2 className="vg-h3" style={{ fontSize: "1.05rem" }}>{p.title}</h2>
        <Pill tone={sev.tone}>{sev.word} · {p.severity}</Pill>
        <Pill tone={v.tone}>{v.word}</Pill>
        {isDryRun(run) ? <Pill tone="mut" testId="vg-problem-agent-skipped"
                               title="A preview runs the deterministic checks only: no validator agent, no root cause">{PREVIEW_AGENT_SKIPPED}</Pill> : null}
      </div>
      {run.tombstone || isDryRun(run) ? null : <FeedbackBar runId={run.run_id} p={p} hasCause={steps.length > 0} onDone={onChanged} />}
      <div className="vg-row">
        <Card title="Regions, in the order it started" testId="vg-problem-regions">
          {spark ? <Spark {...spark} label={`${p.sparkline?.signal ?? "signal"} in ${findings[0]?.region ?? "the origin region"}`} /> : null}
          <div className="vg-col" style={{ gap: 6 }}>
            {findings.map((f, i) => (
              <div key={f.id} className="vg-head" style={{ justifyContent: "space-between" }} data-testid={`vg-finding-${f.id}`}>
                <span className="vg-mono" style={{ fontSize: 12 }}>
                  {f.start?.slice(11, 16) ?? "—"} · {f.region ?? "—"} · {f.signal}{i === 0 ? " · origin" : t0 !== undefined ? ` · +${Math.round((f.start_ts - t0) / 60)} min` : ""}
                </span>
                <span className="vg-tags">
                  {f.z !== null ? <Pill tone={f.severity >= 60 ? "bad" : "warn"}>z {f.z.toFixed(1)}</Pill> : null}
                  <Pill tone={(VERDICT[f.verdict] ?? VERDICT.unvalidated).tone}>{(VERDICT[f.verdict] ?? VERDICT.unvalidated).word}</Pill>
                  {isLearningBaseline(f) ? <LearningPill testId={`vg-finding-learning-${f.id}`} /> : null}
                  {f.kind === "threshold" ? (() => {
                    const sev = String((f as { sev?: string; band?: string }).sev ?? (f as { band?: string }).band ?? "sev2");
                    return <Pill tone={sev === "sev3" ? "warn" : "bad"} testId={`vg-finding-threshold-${f.id}`}
                                 title="Past the signal's own Grafana line, sustained">{sev === "sev3" ? "Sev3" : "Sev2"} line</Pill>;
                  })() : null}
                  {f.region && suspects[f.region] ? (
                    <Pill tone="warn" testId={`vg-finding-tz-${f.id}`}
                          title={timezoneSuspect({ timezone: "UTC", timezone_suspect: suspects[f.region] })?.text}>Timezone?</Pill>
                  ) : null}
                </span>
              </div>
            ))}
          </div>
          {p.origin.reason ? <p className="vg-note">{p.origin.reason}</p> : null}
        </Card>
        <Card title="Validation" sub="deterministic checks; an agent only settles disagreements" testId="vg-problem-checks">
          {checkRows.length ? (
            <div className="vg-col" style={{ gap: 4 }}>
              {checkRows.map((c) => (
                <div key={c.check} className="vg-head" data-testid={`vg-check-${c.check}`} style={{ justifyContent: "space-between", fontSize: 12.5 }}>
                  <span title={c.detail || undefined}>{c.label}{c.regions.length ? <span className="vg-s"> · {c.regions.join(", ")}</span> : null}{c.detail ? <span className="vg-s"> · {c.detail}</span> : null}</span>
                  <span style={{ color: c.ok === false ? "var(--red)" : c.ok === true ? "var(--green)" : "var(--amber)" }}>{c.word}</span>
                </div>
              ))}
            </div>
          ) : <p className="vg-note">No validation checks recorded for this problem.</p>}
          {isDryRun(run) ? <p className="vg-note" data-testid="vg-problem-agent-skipped-note">{PREVIEW_AGENT_SKIPPED[0].toUpperCase() + PREVIEW_AGENT_SKIPPED.slice(1)}:
            the validator agent settles disagreements on a real run only.</p> : null}
          {findings.filter((f) => f.adjudicated_by).slice(0, 3).map((f) => (
            <p key={f.id} className="vg-note" data-testid={`vg-adjudicated-${f.id}`}>
              <b>Settled by {f.adjudicated_by}</b>{findings.length > 1 ? ` (${f.region})` : ""}: {f.verdict_note || "the checks disagreed"}</p>
          ))}
        </Card>
      </div>
      <div className="vg-row">
        <Card title="Root cause" testId="vg-problem-rca">
          {steps.length ? (
            <>
              {typeof p.root_cause?.confidence === "number" ? <Pill tone="info">Confidence {(p.root_cause.confidence as number).toFixed(2)}</Pill> : null}
              <div className="vg-rca">
                {steps.map(([k, val], i) => <React.Fragment key={k}>{i ? <i aria-hidden>→</i> : null}<span><b>{k}</b> · {val}</span></React.Fragment>)}
              </div>
              {typeof p.root_cause?.caveat === "string" && p.root_cause.caveat
                ? <p className="vg-note" data-testid="vg-rca-caveat">{p.root_cause.caveat as string}</p> : null}
              {typeof p.root_cause?.suggested_fix === "string" && p.root_cause.suggested_fix
                ? <p className="vg-note" data-testid="vg-rca-fix"><b>Suggested fix:</b> {p.root_cause.suggested_fix as string}</p> : null}
              {run.tombstone ? null : (
                <div className="vg-acts">
                  <CreateFix runId={run.run_id} p={p} repos={reposFor(models, p.services)} projects={projectsFor(models, p.services)} />
                  <InvestigateButton runId={run.run_id} problemId={p.id} again onDone={onChanged} />
                </div>
              )}
            </>
          ) : (
            <>
              {p.root_cause?.status === "not_investigated" ? (
                <p className="vg-note" data-testid="vg-rca-none">{String(p.root_cause.summary ?? "Not investigated.")} Press Investigate to run it now.</p>
              ) : p.root_cause ? (
                <p className="vg-err" role="status" data-testid="vg-rca-none">
                  <b>{p.root_cause.status === "failed" ? "The investigation could not run" : "The investigation found no root cause"}</b>
                  {rcaReason(p.root_cause) ? <>: {rcaReason(p.root_cause)}</> : "."}
                </p>
              ) : <p className="vg-note" data-testid="vg-rca-none">No root cause yet. Critical problems get one on their own (at most 3 a run); the rest wait for a click.</p>}
              <div className="vg-acts">
                {run.tombstone ? null : <InvestigateButton runId={run.run_id} problemId={p.id} again={Boolean(p.root_cause) && p.root_cause?.status !== "not_investigated"} onDone={onChanged} />}
                <Btn icon={ChatCircleDots} testId="vg-problem-ask-rca"
                     title="Talk it through with a BOSS agent instead: it can look at the repos, logs and hosts the health skill names"
                     onClick={() => ask(`Find the root cause of Vigil problem "${p.title}" (run ${run.run_id}, problem ${p.id}), using the health skill's repos, logs and hosts.`)}>
                  Ask BOSS</Btn>
              </div>
            </>
          )}
          {/* One card (S5 N-3 with S6): the report's card above; every attempt, newest first, with its
              reason and a link to the agent run's turns, here. */}
          {run.tombstone ? null : <RootCauseAttempts runId={run.run_id} problemId={p.id} />}
        </Card>
        <Card title="Customer impact" testId="vg-problem-tickets">
          {p.tickets.length ? p.tickets.map((t, i) => (
            <div key={String(t.key ?? i)} className="vg-head" style={{ gap: 6 }}>
              <span className="vg-mono">{String(t.key ?? "")}</span><span>{String(t.title ?? "")}</span>
              {typeof t.url === "string" ? <a className="text-link" href={t.url} target="_blank" rel="noreferrer"><ArrowSquareOut size={12} aria-hidden /></a> : null}
            </div>
          )) : conn.tickets === 0 ? (
            <NotConnected what="ticket system" testId="vg-impact-no-tickets" focus="ticket_systems"
                          means="Customer impact is read from tickets (Jira, Linear, GitHub Issues, Azure DevOps or Plane), so this problem's impact is unknown, not zero." />
          ) : <p className="vg-note">No tickets in the window share a service, region or error signature.</p>}
        </Card>
      </div>
      <SkillContextCard models={models} services={p.services} />
      <StoreLine run={run} />
    </div>
  );
}

// ── reports ──────────────────────────────────────────────────────────────────────────────────

/** Task names by id (the run index carries ids only). */
export function useTaskNames(): Record<string, string> {
  const tasks = useVigilRead<{ tasks: { id: string; name: string }[] }>(tasksUrl(), 120_000);
  return useMemo(() => Object.fromEntries((tasks.data?.tasks ?? []).map((t) => [t.id, t.name])), [tasks.data]);
}

function ReportsList({ runs, loading, onOpen, onChanged }: {
  runs: VigilRun[]; loading: boolean; onOpen: (id: string) => void; onChanged: () => void;
}) {
  const names = useTaskNames();
  if (loading) return <Skeleton testId="vg-reports-loading" />;
  if (!runs.length) return <NoReportsYet />;
  return (
    <section className="vg-card" data-testid="vg-reports">
      <div className="vg-table-wrap">
        <table className="vg-table">
          <thead><tr><th>Period</th><th>Task</th><th>State</th><th>Found</th><th>Data</th><th /></tr></thead>
          <tbody>
            {runs.map((r) => (
              <tr key={r.run_id} data-testid={`vg-report-${r.run_id}`} data-clickable={(r.available && r.status === "complete") || undefined}
                  onClick={() => { if (r.available && r.status === "complete") onOpen(r.run_id); }}>
                <td className="vg-nowrap"><div className="vg-t">{periodText(r.period_start, r.period_end)}</div><div className="vg-s">v{r.version} · {shortDate(r.created_at)}</div></td>
                <td>{names[r.task_id] ?? <span className="vg-s">a removed task</span>}</td>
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

export function RunState({ run }: { run: Pick<VigilRun, "tombstone" | "status" | "expires_at" | "legal_hold" | "restricted"> }) {
  const state = run.tombstone ? <Pill tone="mut" title={keptText(run)}>Deleted</Pill>
    : run.status === "running" ? <Pill tone="info">Running</Pill>
    : run.status === "failed" ? <Pill tone="bad">Failed</Pill>
    : <Pill tone="ok">Complete</Pill>;
  if (!run.restricted) return state;
  return (
    <span className="vg-tags">{state}
      <Pill tone="info" title="It covers restricted regions: only people allowed to see restricted regions see this run" testId="vg-run-restricted">Restricted</Pill>
    </span>
  );
}

/** "Learning baseline" on a finding (or a problem with one): hard rules only, not statistics. */
export function LearningPill({ testId }: { testId?: string }) {
  return <Pill tone="mut" title={LEARNING_BASELINE_TIP} testId={testId}>Learning baseline</Pill>;
}

const COUNT_WORDS: Record<string, string> = {
  problems_new: "new problems", problems_ongoing: "ongoing", problems_recurring: "recurring", problems_resolved: "resolved",
  pattern_shifts: "pattern shifts", rejected: "rejected", inconclusive: "inconclusive", regions_not_collected: "not collected",
  problems: "problems", findings: "findings", confirmed: "confirmed",
};

/** The counts a person reads first, in this order; the pipeline's bookkeeping (series, regions,
 *  signals, concurrency, versions) is never "what it found". */
const FOUND_ORDER = ["problems_new", "problems", "problems_ongoing", "problems_recurring", "findings", "confirmed",
                     "pattern_shifts", "regions_not_collected", "inconclusive", "rejected", "problems_resolved"];

/** The run index's counts in words: what it found, most telling first; zeros left out. */
export function countsText(c: Record<string, number>): string {
  const parts = FOUND_ORDER.filter((k) => Number.isFinite(c?.[k]) && c[k] > 0)
    .map((k) => `${c[k]} ${COUNT_WORDS[k] ?? k.replace(/_/g, " ")}`);
  return parts.length ? parts.slice(0, 3).join(" · ") : "nothing found";
}

function HoldButton({ run, onChanged }: { run: VigilRun; onChanged: () => void }) {
  const [busy, setBusy] = useState(false);
  if (run.tombstone) return null;
  const flip = async () => {
    const reason = run.legal_hold ? "" : window.prompt("Why hold this run's data past retention? (recorded in the audit log)") ?? null;
    if (reason === null) return;
    setBusy(true);
    // Through apiWrite with a press (lib/vigil.ts setLegalHold): the step-up sheet opens on this
    // press when the API asks for a fresh second factor; the change is audited.
    const got = await setLegalHold(run.run_id, !run.legal_hold, reason);
    setBusy(false);
    if (got.ok) { showToast("success", got.legalHold ? "Held: retention will not delete it" : "Hold released"); onChanged(); }
    else showToast("error", got.error);
  };
  return (
    <Btn icon={run.legal_hold ? LockOpen : Lock} permission="vigil:legal_hold" busy={busy} testId={`vg-hold-${run.run_id}`}
         title={run.legal_hold ? "Let retention delete it on schedule again" : "Keep this run's data past retention (audited)"}
         onClick={flip}>{run.legal_hold ? "Release hold" : "Legal hold"}</Btn>
  );
}

/** Screen 6: the rendered report, its versions, and what retention says about it. */
function ReportView({ run, doc, versions, onBack, onVersion, onChanged }: {
  run: VigilRun; doc: ReportDoc | null; versions: VigilRun[]; onBack: () => void; onVersion: (runId: string) => void; onChanged: () => void;
}) {
  // EVERY VERSION OF THIS RUN'S REPORT (acceptance D-10): v1, then v2 after root cause, ... each
  // opened from the run's sealed files (report/vN.*) through the same sandboxed run-file route.
  // S4's versions route; before it, the run's manifest.
  const listed = useVigilRead<{ versions: ReportVersion[] }>(run.available ? reportVersionsUrl(run.run_id) : null, 300_000);
  const manifest = useRunManifest(run.available && listed.errorStatus === 404 ? run.run_id : null);
  const [picked, setPicked] = useState<number | null>(null);
  const own = listed.data ? listed.data.versions.map((v) => v.version) : reportVersions(manifest.data?.manifest ?? null);
  const latest = own[0] ?? run.version;
  const ver = picked !== null && own.includes(picked) ? picked : latest;
  const old = ver !== latest;
  const viaApi = Boolean(listed.data);
  const oldDoc = useVigilRead<ReportDoc>(old ? (viaApi ? `${reportUrl(run.run_id, "json")}?version=${ver}` : runFileUrl(run.run_id, `report/v${ver}.json`)) : null, 300_000);
  const shown = old ? oldDoc.data ?? null : doc;
  const f = shown?.fleet;
  const fileOf = (ext: "html" | "md" | "confluence.xml") => {
    const fmt = ext === "md" ? "markdown" : ext === "confluence.xml" ? "confluence" : "html";
    if (!old) return reportUrl(run.run_id, fmt);
    return viaApi ? `${reportUrl(run.run_id, fmt)}?version=${ver}` : runFileUrl(run.run_id, `report/v${ver}.${ext}`);
  };
  const sorted = [...versions].sort((a, b) => b.version - a.version);
  return (
    <div className="vg-col" data-testid="vg-report-view">
      <div className="vg-head">
        <Btn icon={ArrowLeft} onClick={onBack} testId="vg-report-back" title="Back">Reports</Btn>
        {f ? <a href={fileOf("html") + "#scores"} target="_blank" rel="noreferrer" aria-label="Explain fleet health score"><GradeTile score={f.score} grade={f.grade} testId="vg-report-grade" /></a> : null}
        <div className="vg-col" style={{ gap: 2, flex: "1 1 320px" }}>
          <h2 className="vg-h3" style={{ fontSize: "1.05rem" }}>{doc?.task.name ?? "Report"} · {periodText(run.period_start, run.period_end)}</h2>
          <span className="vg-note">
            {f && doc ? <>Availability {availText(f.availability)} · {openProblems(doc).length} problems · {f.regions_collected}/{f.regions_total} regions · </> : null}
            <b>{keptText(run)}</b></span>
        </div>
      </div>
      <div className="vg-acts" data-testid="vg-report-actions">
        {own.length > 1 ? (
          <div className="vg-chips" role="radiogroup" aria-label="Report version" data-testid="vg-report-versions">
            {own.map((n) => (
              <Chip key={n} on={n === ver} onClick={() => setPicked(n)} testId={`vg-report-v${n}`}
                    title={n === latest ? "The current version" : n === 1 ? "As first rendered" : "An earlier version, before a later root cause or rerender"}>
                v{n}{n === latest ? " · current" : ""}</Chip>
            ))}
          </div>
        ) : <Pill tone="mut">v{latest}</Pill>}
        {sorted.length > 1 ? (
          <label className="vg-sub">Run{" "}
            <select className="input" value={run.run_id} onChange={(e) => { setPicked(null); onVersion(e.target.value); }} data-testid="vg-report-version"
                    style={{ minHeight: 30, padding: "4px 8px" }}>
              {sorted.map((r) => <option key={r.run_id} value={r.run_id}>{shortDate(r.created_at)} · v{r.version}</option>)}
            </select>
          </label>
        ) : null}
        <a className="button secondary vg-sm" href={fileOf("html")} target="_blank" rel="noreferrer" data-testid="vg-report-open-new">
          <ArrowSquareOut size={15} aria-hidden />Open on its own</a>
        <a className="button secondary vg-sm" href={fileOf("md")} download data-testid="vg-report-md"
           title="The same report as Markdown, for a repo or a wiki"><FileText size={15} aria-hidden />Markdown</a>
        <a className="button secondary vg-sm" href={fileOf("confluence.xml")} download data-testid="vg-report-confluence"
           title="Confluence storage format; publishing to Confluence goes through an approval"><FileText size={15} aria-hidden />Confluence</a>
        <HoldButton run={run} onChanged={onChanged} />
      </div>
      {old ? (
        <p className="vg-note" role="status" data-testid="vg-report-old">You are reading v{ver}, an earlier version.{" "}
          <button type="button" className="text-link" onClick={() => setPicked(null)}>Back to v{latest}</button></p>
      ) : null}
      {shown?.groups.length ? (
        <div className="vg-gcards">
          {shown.groups.slice(0, 4).map((g) => {
            const grade = gradeOfAny(g.score, g.grade);
            return (
              <section key={g.name} className="vg-card vg-gcard">
                <span className="vg-eyebrow">{g.name}</span>
                <a className="vg-gval" data-tone={GRADE_TONE[grade]} href={fileOf("html") + (g.worst_region ? "#why-" + encodeURIComponent(g.worst_region) : "#scores")} target="_blank" rel="noreferrer">{g.score === null ? "—" : Math.round(g.score)}</a>
                <span className="vg-s">{g.worst_region ? `${g.worst_region} worst · ` : ""}{availText(g.availability)}</span>
              </section>
            );
          })}
        </div>
      ) : null}
      {/* Sandboxed: the API serves it with a CSP sandbox too, so a report can run nothing. */}
      <iframe className="vg-report-frame" title={`Report ${run.task_id} ${periodText(run.period_start, run.period_end)}`}
              sandbox="allow-popups allow-popups-to-escape-sandbox" src={fileOf("html")} data-testid="vg-report-frame" />
      {shown ? (
        <p className="vg-note" data-testid="vg-report-appendix">
          <b>Appendix.</b> Health model: {shown.appendix.health_models.map((m) => `${m.name ?? "standard"} v${m.version ?? "?"}`).join(", ")}.
          {" "}Coverage: {shown.fleet.regions_collected}/{shown.fleet.regions_total} regions. Rejected: {shown.appendix.rejected.length}.
          {" "}Cost {shown.appendix.cost.usd !== undefined ? `$${Number(shown.appendix.cost.usd).toFixed(2)}` : "—"}. <b>{shown.appendix.retention}</b>
        </p>
      ) : null}
      <StoreLine run={run} />
    </div>
  );
}
