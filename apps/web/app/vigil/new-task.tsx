"use client";

/**
 * NEW TASK (wireframe screen 3; DESIGN §9.3). The import pattern on every step: one input → BOSS
 * reads → confirm the pre-picked chips → one button.
 *
 *   1 What it does · 2 Signals · 3 Regions · 4 Health model · 5 Try it · 6 When · 7 Where it goes ·
 *   8 Data & retention · 9 Review
 *
 * Regions resolve live against the catalogue (POST /v1/vigil/regions/resolve: the count, by group
 * and tier, in run order); Data & retention reads the org's settings (default, ceiling, store);
 * the health model offers the project's health skills.
 */
import React, { useEffect, useMemo, useState } from "react";
import { PickSelect } from "../../components/pick-select";
import {
  ArrowLeft, ArrowRight, Broadcast, CalendarBlank, Check, Database, Flask, Heartbeat, MagnifyingGlass, Play, Plus, Pulse, UploadSimple, X,
} from "@phosphor-icons/react";

import {
  NOISE_PROFILES, PREVIEW_AGENT_SKIPPED, previewPickedText, SOURCE_KINDS, breachWords, getIn, groupsUrl, healthSkillsUrl, reportUrl, runCost, signalPreviews, signalSetUrl, thresholdWords,
  type ReportDoc, type ReportProblem, regionsUrl, scheduleOf, selectorText, settingsUrl, signalSetsUrl, sourcesUrl, storeHealthUrl,
  taskRunsUrl, taskUrl, tasksUrl, timezoneSuspect, withSuspect,
  type RegionSelector, type ResolvedSelector, type SettingsView, type SignalDraft, type SignalSet, type SourceKind, type TaskDefinition,
  type HealthSkillItem, type TaskRun, type VigilGroup, type VigilRegion, type VigilSource, type VigilTask,
  sourceProfilesUrl, sourceTestBody, sourceTestUrl, sourceTestWords, sourceUrl, pickableSources, type DatasourceChoice, type SourceProfile, type SourceTestResult,
} from "../../lib/vigil";
import { Btn, Card, Chip, Pill, ReadError, Spark, useHere, useVigilRead } from "./kit";
import { DraftSheet } from "./skill-editor";
import { NotConnected, useConnections } from "./connections";
import { vgWrite } from "./write";
import { useTimezoneSuspects } from "./health-home";

export const STEP_NAMES = ["What it does", "Signals", "Regions", "Health model", "Try it", "When", "Where it goes", "Data & retention", "Review"] as const;

export type Schedule = { kind: "on_demand" | "daily" | "weekly"; time: string; day: number; tz: string };
export const DAYS = ["Mondays", "Tuesdays", "Wednesdays", "Thursdays", "Fridays", "Saturdays", "Sundays"];

/** A schedule in words, as the Tasks list shows it ("Mondays 07:00 · Europe/London"). */
export function scheduleText(s: Schedule): string {
  if (s.kind === "on_demand") return "On demand";
  if (s.kind === "daily") return `Every day ${s.time} · ${s.tz}`;
  return `${DAYS[s.day] ?? "Mondays"} ${s.time} · ${s.tz}`;
}

/** The schedule as a 5-field cron (minute hour * * weekday), as workflow schedules take it. */
export function scheduleCron(s: Schedule): string | null {
  if (s.kind === "on_demand") return null;
  const [h, m] = s.time.split(":").map((x) => Number(x) || 0);
  return s.kind === "daily" ? `${m} ${h} * * *` : `${m} ${h} * * ${(s.day + 1) % 7}`;
}

export type Draft = {
  name: string;
  purpose: string;
  dashboard: string;
  sourceId: string;
  signalSet: SignalSet | null;
  /** More dashboards the same task reviews (v1.5.3: a task holds several signal sets). */
  extraSets?: string[];
  selector: RegionSelector;
  schedule: Schedule;
  confluence: boolean;
  confluenceSpace: string;
  confluenceTitle: string;
  retentionDays: number | null;
  budget: number | null;
  periodDays: number;
  stepSeconds?: number;
  /** The task's noise profile (P1: strict, balanced or sensitive), when it differs from the org's. */
  noise?: string | null;
  /** Health skills attached (S5: references to the Operations project's skills, current version at each run). */
  skills: string[];
  /** Set once the task exists (Try it makes it, on demand, so the dry run has something to run). */
  taskId: string | null;
  taskVersion: number | null;
};

/** The task definition S4 takes (vigil/tasks.py validate_definition) from the form. */
export function definitionOf(d: Draft): TaskDefinition {
  const conf = d.confluence && d.confluenceSpace.trim()
    ? { space: d.confluenceSpace.trim(), ...(d.confluenceTitle.trim() ? { title: d.confluenceTitle.trim() } : {}) } : null;
  return {
    name: d.name.trim(), description: d.purpose.trim(), signal_set_id: d.signalSet?.id ?? "",
    signal_set_ids: d.signalSet ? [d.signalSet.id, ...(d.extraSets ?? []).filter((x) => x !== d.signalSet?.id)] : [],
    source_id: d.sourceId || undefined,
    region_selector: d.selector, health_model: { standard: true, skills: (d.skills ?? []).map((k) => ({ skill_key: k })) }, period: { days: d.periodDays, ...(d.stepSeconds ? { step_s: d.stepSeconds } : {}) },
    outputs: { internal: true, confluence: conf }, retention_days: d.retentionDays, budget_usd: d.budget,
    run_as: "service", approval: { publish: conf ? "person" : "auto" }, schedule: scheduleOf(d.schedule),
    ...(d.noise ? { settings: { noise: { profile: d.noise } } } : {}),
  };
}

/** What still stops the task being made, in words (empty when it can be). */
export function draftProblems(d: Draft): string[] {
  const out: string[] = [];
  if (!d.name.trim()) out.push("Give it a name (step 1).");
  if (!d.sourceId) out.push("Pick the metric source (step 2).");
  if (!d.signalSet) out.push("Import a dashboard or pick a signal set (step 2).");
  const sel = d.selector;
  if (!sel.all && !(sel.groups?.length || sel.tiers?.length || sel.include?.length)) out.push("Pick the regions (step 3).");
  if (d.confluence && !d.confluenceSpace.trim()) out.push("Name the Confluence space (step 7).");
  return out;
}

export function NewTask({ projectId, onClose, onCreated, prefill = null }: {
  projectId: string; actor: string; onClose: () => void; onCreated: (taskId: string) => void;
  /** From Start from a dashboard: the imported signal set, its source, the noise profile; opens at Try it. */
  prefill?: { setId: string | null; sourceId: string | null; noise: string | null; alsoSetIds?: string[] } | null;
}) {
  const [step, setStep] = useState(prefill?.setId ? 4 : 0);
  const [done, setDone] = useState<Set<number>>(new Set());
  const tz = typeof Intl !== "undefined" ? Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC" : "UTC";
  const [d, setD] = useState<Draft>({
    name: "Weekly health & anomaly report", purpose: "", dashboard: "", sourceId: "", signalSet: null,
    selector: { groups: [] }, schedule: { kind: "weekly", time: "07:00", day: 0, tz },
    confluence: false, confluenceSpace: "", confluenceTitle: "", retentionDays: null, budget: null, periodDays: 7, skills: [],
    taskId: null, taskVersion: null,
  });
  const patch = (p: Partial<Draft>) => setD((cur) => ({ ...cur, ...p }));
  // Prefilled from a dashboard: the signal set (read once it arrives), its source, every region
  // (fleets come later), and the noise profile chosen in "what we understood".
  const pre = useVigilRead<{ signal_set: SignalSet }>(prefill?.setId ? signalSetUrl(prefill.setId) : null, 600_000);
  const [prefilled, setPrefilled] = useState(false);
  useEffect(() => {
    const ss = pre.data?.signal_set;
    if (prefilled || !ss) return;
    setPrefilled(true);
    setDone(new Set([0, 1, 2, 3]));
    patch({ signalSet: ss, extraSets: (prefill?.alsoSetIds ?? []).filter((x) => x && x !== ss.id),
            sourceId: prefill?.sourceId || ss.source_id || "", selector: { all: true },
            noise: prefill?.noise || null, name: `${ss.name}: weekly health` });
  }, [pre.data, prefilled]); // eslint-disable-line react-hooks/exhaustive-deps
  const next = () => { setDone((s) => new Set(s).add(step)); setStep((s) => Math.min(STEP_NAMES.length - 1, s + 1)); };
  const back = () => setStep((s) => Math.max(0, s - 1));

  return (
    <div className="vg-col" data-testid="vg-new-task">
      <div className="vg-head">
        <Btn icon={ArrowLeft} onClick={onClose} testId="vg-new-close" title="Back">Tasks</Btn>
        <h2 className="vg-h3" style={{ fontSize: "1.05rem" }}>New task</h2>
        <span className="vg-sub">{d.name}</span>
      </div>
      <nav className="vg-stepper" aria-label="Steps">
        {STEP_NAMES.map((n, i) => (
          <button key={n} type="button" className="vg-step" aria-current={i === step ? "step" : undefined}
                  data-s={done.has(i) && i !== step ? "done" : undefined} data-testid={`vg-step-${i + 1}`}
                  onClick={() => setStep(i)}>{i + 1} {n}</button>
        ))}
      </nav>
      {step === 0 ? <WhatStep d={d} patch={patch} /> : null}
      {step === 1 ? <SignalsStep d={d} patch={patch} /> : null}
      {step === 2 ? <RegionsStep d={d} patch={patch} /> : null}
      {step === 3 ? <ModelStep d={d} patch={patch} projectId={projectId} /> : null}
      {step === 4 ? <TryStep d={d} patch={patch} /> : null}
      {step === 5 ? <WhenStep d={d} patch={patch} /> : null}
      {step === 6 ? <WhereStep d={d} patch={patch} projectId={projectId} /> : null}
      {step === 7 ? <DataStep d={d} patch={patch} /> : null}
      {step === 8 ? <ReviewStep d={d} patch={patch} onCreated={onCreated} /> : null}
      <div className="vg-acts">
        {step > 0 ? <Btn icon={ArrowLeft} testId="vg-new-back" onClick={back}>Back</Btn> : <Btn icon={X} onClick={onClose}>Cancel</Btn>}
        <span className="vg-spacer" />
        {step < STEP_NAMES.length - 1 ? <Btn icon={ArrowRight} primary testId="vg-new-next" onClick={next}>Next: {STEP_NAMES[step + 1]}</Btn> : null}
      </div>
    </div>
  );
}

type StepProps = { d: Draft; patch: (p: Partial<Draft>) => void };

function WhatStep({ d, patch }: StepProps) {
  return (
    <Card title="1 · What it does" testId="vg-new-what">
      <div className="vg-chips">
        <Chip on testId="vg-template-health" title="Fleet health grade, anomalies found by statistics, confirmed by a second agent, root cause for the critical ones">
          <Heartbeat size={13} aria-hidden /> Health &amp; anomaly report</Chip>
      </div>
      <div className="vg-form">
        <label className="field"><span>Name</span>
          <input className="input" value={d.name} data-testid="vg-new-name" onChange={(e) => patch({ name: e.target.value })} /></label>
        <label className="field" style={{ gridColumn: "span 2" }}><span>For whom, about what (optional)</span>
          <input className="input" value={d.purpose} placeholder="Checkout platform, weekly review for the SRE leads" data-testid="vg-new-purpose"
                 onChange={(e) => patch({ purpose: e.target.value })} /></label>
      </div>
    </Card>
  );
}

function SignalsStep({ d, patch }: StepProps) {
  const sources = useVigilRead<{ sources: VigilSource[] }>(sourcesUrl(), 120_000);
  const sets = useVigilRead<{ signal_sets: SignalSet[] }>(signalSetsUrl(), 120_000);
  const [adding, setAdding] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const file = React.useRef<HTMLInputElement>(null);
  const list = pickableSources(sources.data?.sources, d.sourceId || null);
  const source = list.find((x) => x.id === d.sourceId) ?? null;
  // One source and none picked yet: pre-pick it (the import pattern's pre-picked chips).
  useEffect(() => { if (!d.sourceId && list.length === 1) patch({ sourceId: list[0].id }); }, [list.length]); // eslint-disable-line react-hooks/exhaustive-deps
  const read = async () => {
    setError(null);
    const text = d.dashboard.trim();
    let body: Record<string, unknown>;
    if (text.startsWith("{")) {
      try { body = { dashboard: JSON.parse(text) }; } catch { setError("That is not valid dashboard JSON."); return; }
      if (source?.kind === "grafana" || source?.kind === "mcp") body.source_id = source.id;
    } else if (source?.kind === "grafana" || source?.kind === "mcp") {
      body = { source_id: source.id, url: text };
    } else {
      setError("Choose a Grafana or MCP source to read the URL, or paste the dashboard JSON.");
      return;
    }
    setBusy(true);
    const got = await vgWrite<{ signal_set: SignalSet }>("/v1/vigil/signal-sets/import", body, "Read the dashboard", "POST", { quiet: true });
    setBusy(false);
    if (got.ok && got.body) { patch({ signalSet: got.body.signal_set }); sets.refresh(); } else setError(got.error);
  };
  const ss = d.signalSet;
  const review = new Set(ss?.needs_review ?? []);
  return (
    <div className="vg-row">
      <Card title="2 · Signals" testId="vg-new-signals">
        <dl className="vg-kv">
          <dt>Metric source</dt>
          <dd>
            <div className="vg-chips">
              {list.map((x) => (
                <Chip key={x.id} on={d.sourceId === x.id} testId={`vg-new-source-${x.id}`} title={SOURCE_KINDS.find((k) => k.kind === x.kind)?.tip}
                      onClick={() => patch({ sourceId: x.id })}>{x.name} · {SOURCE_KINDS.find((k) => k.kind === x.kind)?.label ?? x.kind}</Chip>
              ))}
              <Chip on={false} testId="vg-new-source-add" onClick={() => setAdding(true)}><Plus size={12} aria-hidden /> Add a source</Chip>
            </div>
          </dd>
        </dl>
        {adding ? <AddSource onDone={(id) => { setAdding(false); sources.refresh(); if (id) patch({ sourceId: id }); }} /> : null}
        {source && !adding ? <SourceTest sourceId={source.id} /> : null}
        {(sets.data?.signal_sets ?? []).length ? (
          <div className="vg-col" style={{ gap: 6 }}>
            <span className="vg-sub">Use a signal set already imported</span>
            <div className="vg-chips">
              {(sets.data?.signal_sets ?? []).map((x) => (
                <Chip key={x.id} on={ss?.id === x.id} testId={`vg-new-set-${x.id}`}
                      onClick={async () => {
                        const r = await fetch(`/v1/vigil/signal-sets/${encodeURIComponent(x.id)}`, { cache: "no-store" });
                        const b = await r.json().catch(() => null) as { signal_set?: SignalSet } | null;
                        if (r.ok && b?.signal_set) patch({ signalSet: b.signal_set, sourceId: d.sourceId || b.signal_set.source_id || "" });
                      }}>{x.name} · {x.signal_count}</Chip>
              ))}
            </div>
            {ss && (sets.data?.signal_sets ?? []).some((x) => x.id !== ss.id) ? (
              <>
                <span className="vg-sub" title="One task, one report, a section per dashboard; each query is read once">Also review in the same report</span>
                <div className="vg-chips" data-testid="vg-new-extra-sets">
                  {(sets.data?.signal_sets ?? []).filter((x) => x.id !== ss.id).map((x) => {
                    const on = (d.extraSets ?? []).includes(x.id);
                    return (
                      <Chip key={x.id} on={on} testId={`vg-new-extra-${x.id}`}
                            onClick={() => patch({ extraSets: on ? (d.extraSets ?? []).filter((y) => y !== x.id) : [...(d.extraSets ?? []), x.id] })}>
                        {x.name} · {x.signal_count}</Chip>
                    );
                  })}
                </div>
              </>
            ) : null}
          </div>
        ) : null}
        <p className="vg-note">Or import a Grafana dashboard: paste its URL to read through your Grafana or MCP source, or paste its JSON. BOSS reads its panels,
          queries, units and the <span className="vg-mono">$region</span> variable and proposes a kind and direction for each panel.</p>
        <textarea className="textarea" rows={4} value={d.dashboard} data-testid="vg-new-dashboard"
                  placeholder="https://grafana.example.com/d/checkout-slo   or the dashboard JSON"
                  onChange={(e) => patch({ dashboard: e.target.value })} />
        <div className="vg-acts">
          <Btn icon={Broadcast} primary={!ss} permission="vigil:manage" busy={busy} disabled={!d.dashboard.trim()} testId="vg-new-import"
               title="BOSS reads the dashboard (rules only, nothing is queried) and saves it as a signal set" onClick={read}>Read the dashboard</Btn>
          <input ref={file} type="file" accept=".json,application/json" hidden
                 onChange={async (e) => { const f = e.target.files?.[0]; if (f) patch({ dashboard: await f.text() }); }} />
          <Btn icon={UploadSimple} onClick={() => file.current?.click()} testId="vg-new-dashboard-file">Upload the JSON</Btn>
        </div>
        {error ? <p className="vg-err" role="alert">{error}</p> : null}
      </Card>
      {ss ? (
        <Card title={`Imported: ${ss.name}`} sub={`${ss.signal_count} signals${ss.region_variable ? ` · $${ss.region_variable} mapped to the region catalogue` : ""}`} testId="vg-new-signal-set">
          {ss.signals?.length ? (
            <div className="vg-table-wrap">
              <table className="vg-table">
                <thead><tr><th>Panel</th><th>Kind</th><th>Direction</th></tr></thead>
                <tbody>
                  {ss.signals.slice(0, 12).map((x: SignalDraft) => (
                    <tr key={x.id} data-testid={`vg-new-signal-${x.id}`}>
                      <td>{x.panel_title || x.title}{x.unit ? <div className="vg-s">{x.unit}</div> : null}</td>
                      <td><span className="vg-chip" data-on={!review.has(x.id) && !x.needs_review} title={x.reasons.join("; ")}>
                        {x.kind}{x.plane ? ` · ${x.plane} plane` : ""}{review.has(x.id) || x.needs_review ? " · needs you" : ""}</span></td>
                      <td>{x.direction === "up_bad" ? "higher is bad" : x.direction === "down_bad" ? "lower is bad" : "both"}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : null}
          <span className="vg-note">
            {(ss.signals?.length ?? 0) > 12 ? `${(ss.signals?.length ?? 0) - 12} more classified by unit and query shape` : ""}
            {review.size ? ` · ${review.size} need you: change them under Signals` : ""}
            {ss.skipped?.length ? ` · ${ss.skipped.length} panels skipped (no query to watch)` : ""}
          </span>
        </Card>
      ) : null}
    </div>
  );
}

/** + Add a source: a name, a kind and where it is; a credential only as a stored secret
 *  reference (never the credential itself). */
/** Test a source: one read-only range query over the hour before "at" (default now; POST
 *  /sources/{id}/test). A pinned sample with no recent data is tested at a time it has data. */
export function SourceTest({ sourceId }: { sourceId: string }) {
  const [busy, setBusy] = useState(false);
  const [got, setGot] = useState<SourceTestResult | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [at, setAt] = useState("");
  useEffect(() => { setGot(null); setError(null); }, [sourceId]);
  const run = async () => {
    setBusy(true); setError(null);
    const r = await vgWrite<SourceTestResult>(sourceTestUrl(sourceId), sourceTestBody(at), "Test the source", "POST", { quiet: true });
    setBusy(false);
    if (r.ok && r.body) setGot(r.body); else { setGot(null); setError(r.error); }
  };
  return (
    <div className="vg-head" style={{ gap: 8 }} data-testid="vg-source-test">
      <label className="vg-sub" title="Test the hour before this time (UTC). Empty is now.">at{" "}
        <input type="datetime-local" value={at} onChange={(e) => setAt(e.target.value)} data-testid="vg-source-test-at" aria-label="Test at (UTC), empty for now" />
      </label>
      <Btn icon={Pulse} permission="vigil:manage" busy={busy} testId="vg-source-test-btn" title="One read-only query over the hour before 'at' (now when empty); saves nothing" onClick={run}>Test</Btn>
      {got ? <span className="vg-sub" data-testid="vg-source-test-result">{sourceTestWords(got)}</span> : null}
      {error ? <span className="vg-err" role="alert">{error}</span> : null}
    </div>
  );
}

/** Config keys the form rewrites (so an edit never keeps a stale tool name beside a datasource). */
const EDIT_REPLACED = new Set(["dashboard_tool", "query_tool", "profile_options", "grafana_url", "alternate_source_id"]);
/** Kinds a direct alternate source may be (a Prometheus-compatible API that answers PromQL itself). */
const ALTERNATE_KINDS = new Set(["prometheus", "victoriametrics", "mimir", "thanos"]);

export function AddSource({ onDone, defaultProject = "", editing = null }: { onDone: (sourceId: string | null) => void;
  /** BOSS metrics' project, prefilled (the Operations project, where the demo fleet lands): never typed by hand. */
  defaultProject?: string;
  /** Edit this source in place (PATCH): the same form, its kind fixed (v1.5.3). */
  editing?: VigilSource | null }) {
  const c = (editing?.config ?? {}) as Record<string, unknown>;
  const str = (v: unknown) => (typeof v === "string" ? v : "");
  const opts = (c.profile_options ?? {}) as Record<string, unknown>;
  const [kind, setKind] = useState<SourceKind>(editing?.kind ?? "prometheus");
  const [name, setName] = useState(editing?.name ?? "");
  const [url, setUrl] = useState(str(c.base_url));
  const [project, setProject] = useState(str(c.project_id) || defaultProject);
  const [server, setServer] = useState(str(c.server_id));
  const [grafanaUrl, setGrafanaUrl] = useState(str(c.grafana_url));
  const [alternate, setAlternate] = useState(str(c.alternate_source_id));
  const others = useVigilRead<{ sources: VigilSource[] }>(kind === "mcp" ? sourcesUrl() : null, 300_000);
  const alternates = (others.data?.sources ?? []).filter((x) => ALTERNATE_KINDS.has(x.kind) && !x.archived && x.id !== editing?.id);
  const [profile, setProfile] = useState(str(c.profile) || "standard");
  const [dashboardTool, setDashboardTool] = useState(str(c.dashboard_tool));
  const [queryTool, setQueryTool] = useState(str(c.query_tool));
  const [secret, setSecret] = useState(str(editing?.secret_ref));
  const [busy, setBusy] = useState(false);
  const [datasource, setDatasource] = useState(str(opts.datasource_uid));
  const [found, setFound] = useState<DatasourceChoice[] | null>(null);
  const [detecting, setDetecting] = useState(false);
  const [detectError, setDetectError] = useState<string | null>(null);
  const profiles = useVigilRead<{ profiles: SourceProfile[] }>(kind === "mcp" ? sourceProfilesUrl() : null, 3_600_000);
  const picked = (profiles.data?.profiles ?? []).find((p) => p.name === profile);
  // A profile that knows its tools (Grafana MCP) needs a datasource, not tool names.
  const customProfile = picked ? !picked.built_in : false;
  const toolsReady = Boolean(dashboardTool.trim() && queryTool.trim()) ||
    (customProfile && !dashboardTool.trim() && !queryTool.trim());
  const needsDatasource = picked?.needs_datasource ?? profile === "grafana_mcp";
  const detect = async () => {
    setDetecting(true); setDetectError(null);
    const got = await vgWrite<{ datasources: DatasourceChoice[]; default: string | null }>("/v1/vigil/sources/detect-datasources",
      { server_id: server.trim(), profile }, "Detect datasources", "POST", { quiet: true });
    setDetecting(false);
    if (got.ok && got.body) { setFound(got.body.datasources); if (!datasource && got.body.default) setDatasource(got.body.default); }
    else setDetectError(got.error);
  };
  const save = async () => {
    setBusy(true);
    const config: Record<string, unknown> = kind === "mcp"
      ? { server_id: server.trim(), profile: profile.trim(), ...(grafanaUrl.trim() ? { grafana_url: grafanaUrl.trim() } : {}),
          ...(alternate ? { alternate_source_id: alternate } : {}),
          ...(needsDatasource ? { profile_options: { datasource_uid: datasource.trim() } }
            : { dashboard_tool: dashboardTool.trim(), query_tool: queryTool.trim() }) }
      : kind === "boss_floor" ? { project_id: project.trim() } : { base_url: url.trim() };
    // Editing keeps what the form does not show (timeouts, rate limits, other profile options).
    const kept = editing ? Object.fromEntries(Object.entries(c).filter(([k]) => !(k in config) && !EDIT_REPLACED.has(k))) : {};
    const merged = editing && kind === "mcp" && needsDatasource ? { ...config, profile_options: { ...opts, datasource_uid: datasource.trim() } } : config;
    const got = editing
      ? await vgWrite<{ source: VigilSource }>(sourceUrl(editing.id),
          { name: name.trim(), kind, config: { ...kept, ...merged }, ...(kind !== "mcp" && kind !== "boss_floor" ? { secret_ref: secret.trim() || null } : {}) },
          `Save source ${name.trim()}`, "PATCH")
      : await vgWrite<{ source: VigilSource }>("/v1/vigil/sources",
          { name: name.trim(), kind, config, ...(kind !== "mcp" && secret.trim() ? { secret_ref: secret.trim() } : {}) }, `Add source ${name.trim()}`, "POST");
    setBusy(false);
    if (got.ok) onDone(got.body?.source?.id ?? null);
  };
  return (
    <div className="vg-card vg-pad vg-col" data-testid="vg-add-source">
      <div className="vg-chips">
        {SOURCE_KINDS.map((k) => <Chip key={k.kind} on={kind === k.kind} title={editing ? "A source's kind cannot change: add a new source of that kind" : k.tip}
                                       disabled={Boolean(editing) && kind !== k.kind}
                                       testId={`vg-source-kind-${k.kind}`} onClick={() => { if (!editing) setKind(k.kind); }}>{k.label}</Chip>)}
      </div>
      <div className="vg-form">
        <label className="field"><span>Name</span><input className="input" value={name} placeholder="Production Prometheus" data-testid="vg-source-name" onChange={(e) => setName(e.target.value)} /></label>
        {kind === "mcp" ? <>
          <label className="field">Operations MCP server ID<input className="input" value={server} onChange={e => setServer(e.target.value)} /></label>
          <div className="field"><span>Metric profile</span>
            <div className="vg-chips" data-testid="vg-source-profiles">
              {(profiles.data?.profiles ?? [{ name: "standard", label: "Standard", built_in: true, needs_datasource: false }]).map((p) => (
                <Chip key={p.name} on={profile === p.name} title={p.label} testId={`vg-source-profile-${p.name}`} onClick={() => setProfile(p.name)}>
                  {p.name === "grafana_mcp" ? "Grafana MCP" : p.name === "standard" ? "Standard" : p.name}</Chip>))}
            </div>
          </div>
          {needsDatasource ? (
            <div className="field" title="The Prometheus-compatible datasource Vigil queries through Grafana"><span>Datasource</span>
              <div className="vg-head" style={{ gap: 6 }}>
                <input className="input vg-mono" value={datasource} placeholder="datasource UID" data-testid="vg-source-datasource" onChange={(e) => setDatasource(e.target.value)} />
                <Btn icon={MagnifyingGlass} permission="vigil:manage" busy={detecting} disabled={!server.trim()} testId="vg-source-detect" onClick={detect}>Detect</Btn>
              </div>
              {found ? (found.length ? (
                <div className="vg-chips" data-testid="vg-source-datasources">
                  {found.map((d) => <Chip key={d.uid} on={datasource === d.uid} testId={`vg-source-ds-${d.uid}`} onClick={() => setDatasource(d.uid)}>{d.name}{d.default ? " · default" : ""}</Chip>)}
                </div>) : <span className="vg-sub">No Prometheus datasource on that server.</span>) : null}
              {detectError ? <span className="vg-err" role="alert">{detectError}</span> : null}
            </div>
          ) : <>
            <label className="field">Dashboard read tool<input className="input" value={dashboardTool} onChange={e => setDashboardTool(e.target.value)} /></label>
            <label className="field">Metric query tool<input className="input" value={queryTool} onChange={e => setQueryTool(e.target.value)} /></label>
          </>}
          <label className="field">Grafana browser URL (optional)<input className="input" type="url" placeholder="https://grafana.example.com" value={grafanaUrl} onChange={e => setGrafanaUrl(e.target.value)} /></label>
          <div className="field" title="Validation re-reads a finding's window from this direct Prometheus or VictoriaMetrics API (the same PromQL) and compares. Add it as a Prometheus source first."
               data-testid="vg-source-alternate"><span>Alternate source for validation (optional)</span>
            {alternates.length ? (
              <div className="vg-chips">
                <Chip on={!alternate} testId="vg-source-alternate-none" onClick={() => setAlternate("")}>None</Chip>
                {alternates.map((x) => <Chip key={x.id} on={alternate === x.id} testId={`vg-source-alternate-${x.id}`} onClick={() => setAlternate(x.id)}>{x.name}</Chip>)}
              </div>
            ) : <span className="vg-sub">Add the datasource's own Prometheus or VictoriaMetrics address as a source to use it here.</span>}
          </div>
        </> : kind === "boss_floor" ? (
          <label className="field" title="The project whose metrics BOSS stores (OTLP, remote write, the demo fleet)"><span>Project</span>
            <input className="input vg-mono" value={project} placeholder="project id" data-testid="vg-source-project" onChange={(e) => setProject(e.target.value)} /></label>
        ) : (
          <label className="field"><span>Address</span><input className="input vg-mono" value={url} placeholder="https://prometheus.example.com" data-testid="vg-source-url" onChange={(e) => setUrl(e.target.value)} /></label>
        )}
        {kind !== "boss_floor" && kind !== "mcp" ? (
          <label className="field" title="A secret stored in BOSS (Setup › Secrets), by its reference: never the token itself"><span>Credential (secret ref)</span>
            <input className="input vg-mono" value={secret} placeholder="sr_… (optional)" data-testid="vg-source-secret" onChange={(e) => setSecret(e.target.value)} /></label>
        ) : null}
      </div>
      <div className="vg-acts">
        <Btn icon={Check} primary permission="vigil:manage" busy={busy} testId="vg-source-save"
             disabled={!name.trim() || (kind === "mcp" ? !(server.trim() && profile.trim() && (needsDatasource ? datasource.trim() : toolsReady)) : kind === "boss_floor" ? !project.trim() : !url.trim())} onClick={save}>{editing ? "Save source" : "Add source"}</Btn>
        <Btn icon={X} onClick={() => onDone(null)}>Cancel</Btn>
      </div>
    </div>
  );
}

function RegionsStep({ d, patch }: StepProps) {
  const here = useHere();
  const suspects = useTimezoneSuspects();
  const groups = useVigilRead<{ groups: VigilGroup[] }>(groupsUrl(), 300_000);
  const regions = useVigilRead<{ regions: VigilRegion[] }>(regionsUrl(), 300_000);
  const settings = useVigilRead<SettingsView>(settingsUrl(), 300_000);
  const [resolved, setResolved] = useState<ResolvedSelector | null>(null);
  const [error, setError] = useState<string | null>(null);
  const sel = d.selector;
  const key = JSON.stringify(sel);
  useEffect(() => {
    let live = true;
    const t = setTimeout(async () => {
      const got = await vgWrite<ResolvedSelector>("/v1/vigil/regions/resolve", { selector: sel }, "Count the regions", "POST", { quiet: true });
      if (!live) return;
      if (got.ok && got.body) { setResolved(got.body); setError(null); } else setError(got.error);
    }, 250);
    return () => { live = false; clearTimeout(t); };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key]);
  const gs = groups.data?.groups ?? [];
  const all = regions.data?.regions ?? [];
  const toggle = (field: "groups" | "exclude", v: string) => {
    const cur = (sel[field] ?? []) as string[];
    patch({ selector: { ...sel, all: undefined, [field]: cur.includes(v) ? cur.filter((x) => x !== v) : [...cur, v] } });
  };
  const counts = useMemo(() => {
    const out: Record<string, number> = {};
    for (const r of all) if (r.status !== "retired") for (const g of r.groups) out[g] = (out[g] ?? 0) + 1;
    return out;
  }, [all]);
  const cap = Number(getIn(settings.data?.effective, "parallelism.cap") ?? 12);
  const reserve = Number(getIn(settings.data?.effective, "parallelism.cpu_reserve") ?? 1);
  const draining = all.filter((r) => r.status === "draining");
  // Regions in this selection whose timezone the engine doubts: a wrong zone shifts every
  // hour-of-week baseline, so it is said before the task is made, with what it suggests.
  const picked = new Set((resolved?.regions ?? []).map((r) => r.key));
  const doubtful = all.filter((r) => picked.has(r.key)).map((r) => withSuspect(r, suspects))
    .map((r) => ({ r, d: timezoneSuspect(r) })).filter((x) => x.d);
  return (
    <div className="vg-row">
      <Card title="3 · Regions" testId="vg-new-regions">
        <div className="vg-chips">
          <Chip on={sel.all === true} testId="vg-sel-all" onClick={() => patch({ selector: sel.all ? { groups: [] } : { all: true, exclude: sel.exclude } })}>All active</Chip>
          {gs.map((g) => (
            <Chip key={g.name} on={!sel.all && (sel.groups ?? []).includes(g.name)} testId={`vg-sel-${g.name}`}
                  title={g.tier !== null ? `priority ${g.tier}` : undefined} onClick={() => toggle("groups", g.name)}>
              {g.name} ({counts[g.name] ?? 0})
            </Chip>
          ))}
          {!gs.length ? <span className="vg-sub">No region groups yet: pick all, or add group rules under Regions.</span> : null}
        </div>
        <div className="vg-chips" aria-label="Priorities">
          {[0, 1, 2, 3].map((t) => (
            <Chip key={t} on={(sel.tiers ?? []).includes(t)} testId={`vg-sel-tier-${t}`}
                  onClick={() => { const cur = sel.tiers ?? []; patch({ selector: { ...sel, tiers: cur.includes(t) ? cur.filter((x) => x !== t) : [...cur, t] } }); }}>
              priority {t}
            </Chip>
          ))}
        </div>
        <dl className="vg-kv">
          <dt>Exclude</dt>
          <dd><div className="vg-chips">
            {draining.length ? draining.map((r) => (
              <Chip key={r.key} on={(sel.exclude ?? []).includes(r.key)} onClick={() => toggle("exclude", r.key)}>{r.key} (draining)</Chip>
            )) : <span className="vg-sub">nothing draining</span>}
          </div></dd>
          <dt>Result</dt>
          <dd data-testid="vg-sel-result">{error ? <span className="vg-err">{error}</span> : resolved ? (
            <><b>{resolved.count} region{resolved.count === 1 ? "" : "s"}</b>
              {Object.keys(resolved.by_group).length ? <> · {Object.entries(resolved.by_group).map(([g, n]) => `${n} ${g}`).join(", ")}</> : null}
              {" "}· priority 0 first, then by traffic</>
          ) : "…"}</dd>
          {doubtful.length ? (
            <>
              <dt>Timezones</dt>
              <dd data-testid="vg-sel-tz-suspect">
                <span className="vg-err">{doubtful.length} region{doubtful.length === 1 ? "" : "s"} may have the wrong timezone:</span>
                <div className="vg-col" style={{ gap: 2, marginTop: 4 }}>
                  {doubtful.slice(0, 5).map(({ r, d }) => <span key={r.key} className="vg-s"><span className="vg-mono">{r.key}</span> ({r.timezone || "UTC"}): {d?.text}</span>)}
                  {doubtful.length > 5 ? <span className="vg-s">and {doubtful.length - 5} more</span> : null}
                  <a className="text-link" href={here({ area: "tasks", view: "regions", new: null })}>Fix in Regions</a>
                </div>
              </dd>
            </>
          ) : null}
          <dt>At once</dt><dd>Auto: free CPU cores − {reserve}, the metrics source's rate limit, at most <span className="vg-mono">{cap}</span></dd>
          <dt>If one fails</dt><dd>Retry twice, then mark it "not collected"; the report still goes out</dd>
          <dt>Peer check</dt><dd>Each region against its group's median (Settings › Detection)</dd>
        </dl>
      </Card>
    </div>
  );
}

function ModelStep({ d, patch }: StepProps & { projectId: string }) {
  // S5: the Operations project's health skills; a task holds references, read at each run's scope.
  const skills = useVigilRead<{ skills: HealthSkillItem[] }>(healthSkillsUrl(), 300_000);
  const [drafting, setDrafting] = useState(false);
  const mine = (skills.data?.skills ?? []).filter((s) => s.enabled);
  const on = d.skills ?? [];
  const toggle = (k: string) => patch({ skills: on.includes(k) ? on.filter((x) => x !== k) : [...on, k] });
  return (
    <Card title="4 · Health model" testId="vg-new-model">
      <div className="vg-chips">
        <Chip on title="Availability first: weights and grades from Vigil settings">Standard (availability first)</Chip>
        {mine.map((s) => (
          <Chip key={s.skill_key} on={on.includes(s.skill_key)} onClick={() => toggle(s.skill_key)} testId={`vg-new-skill-${s.skill_key}`}
                title={`${s.summary}${s.version ? ` · v${s.version}, the current version at every run` : ""}`}>
            skill: {s.name ?? s.skill_key}{s.services && s.services !== "*" ? ` · ${s.services.join(", ")}` : ""}</Chip>
        ))}
        <Chip on={false} testId="vg-new-skill-draft" onClick={() => setDrafting(true)}><Plus size={12} aria-hidden /> Draft a skill with BOSS</Chip>
      </div>
      <ReadError error={skills.error} onRetry={skills.refresh} what="Health skills" />
      <p className="vg-note">A health skill overrides availability for the services it names and adds the repos, log sources and hosts root cause uses.
        {mine.length ? " Each run reads the skill's current approved version and records it in the report." : " Everything uses the standard model until one is approved."}</p>
      {drafting ? <DraftSheet onClose={() => setDrafting(false)} onProposed={skills.refresh} /> : null}
    </Card>
  );
}

/** Make the task (or save the draft over it) and say so; the created id and version go back in the draft. */
async function saveTask(d: Draft, patch: (p: Partial<Draft>) => void, opts: { schedule: boolean }): Promise<VigilTask | null> {
  const def = definitionOf(d);
  if (!opts.schedule) def.schedule = null;
  const got = d.taskId
    ? await vgWrite<{ task: VigilTask }>(taskUrl(d.taskId), { definition: def, expected_version: d.taskVersion }, `Save ${def.name}`, "PUT", { quiet: true })
    : await vgWrite<{ task: VigilTask }>(tasksUrl(), { definition: def }, `Create ${def.name}`, "POST", { quiet: true });
  if (!got.ok || !got.body) return null;
  patch({ taskId: got.body.task.id, taskVersion: got.body.task.version });
  return got.body.task;
}

export function TryStep({ d, patch }: StepProps) {
  const [busy, setBusy] = useState(false);
  const [started, setStarted] = useState<string | null>(null);
  const runs = useVigilRead<{ runs: TaskRun[] }>(d.taskId && started ? taskRunsUrl(d.taskId, 10) : null, 5_000);
  const mine = (runs.data?.runs ?? []).find((r) => r.workflow_run_id === started) ?? null;
  const here = useHere();
  const problems = draftProblems(d);
  // THE PREVIEW REGIONS (P1 acceptance B2): automatic picks the regions whose signals crossed
  // their own lines most this period (else the busiest); the person can pick up to 10 instead.
  const [picked, setPicked] = useState<string[]>([]);
  const regions = useVigilRead<{ regions: VigilRegion[] }>(regionsUrl(), 300_000);
  const regionList = [...(regions.data?.regions ?? [])].sort((a, b) => a.tier - b.tier || b.traffic_weight - a.traffic_weight);
  const togglePick = (k: string) => setPicked((p) => (p.includes(k) ? p.filter((x) => x !== k) : p.length >= 10 ? p : [...p, k]));
  const body = picked.length ? { sample: picked.length, regions: picked } : { sample: 3 };
  const howMany = picked.length ? `${picked.length} region${picked.length === 1 ? "" : "s"}` : "3 regions";
  const rerun = async (profile: string) => {
    setBusy(true);
    const task = await saveTask({ ...d, noise: profile }, patch, { schedule: false });
    if (task) {
      const got = await vgWrite<{ run: { workflow_run_id: string } }>(`${taskUrl(task.id)}/dry-run`, body, "Preview again", "POST",
                                                                     { done: `Preview again with the ${profile} noise profile` });
      if (got.ok && got.body) setStarted(got.body.run.workflow_run_id);
    }
    setBusy(false);
  };
  const dry = async () => {
    setBusy(true);
    const task = await saveTask(d, patch, { schedule: false });
    if (task) {
      const got = await vgWrite<{ run: { workflow_run_id: string } }>(`${taskUrl(task.id)}/dry-run`, body, "Dry run", "POST",
                                                                     { done: `Dry run started on ${howMany}` });
      if (got.ok && got.body) setStarted(got.body.run.workflow_run_id);
    }
    setBusy(false);
  };
  return (
    <Card title="5 · Try it" testId="vg-new-try">
      <p className="vg-note">A dry run collects, detects and scores without sending anything, and is kept apart from the real reports. By default it reads
        the 3 regions whose signals crossed their own lines most this period (the busiest when none did); pick regions to preview those instead.
        The task is saved on demand first; it gets its schedule at Review.</p>
      <div className="vg-chips" data-testid="vg-new-preview-regions" aria-label="Preview regions">
        <Chip on={!picked.length} testId="vg-new-preview-auto" title="The 3 regions with the most threshold crossings this period, else the busiest"
              onClick={() => setPicked([])}>Automatic</Chip>
        {regionList.map((r) => (
          <Chip key={r.key} on={picked.includes(r.key)} testId={`vg-new-preview-region-${r.key}`} title={r.display_name}
                disabled={!picked.includes(r.key) && picked.length >= 10} onClick={() => togglePick(r.key)}>{r.key}</Chip>
        ))}
      </div>
      {problems.length ? <p className="vg-err">{problems.join(" ")}</p> : null}
      <div className="vg-acts">
        <Btn icon={Flask} primary permission="vigil:manage" busy={busy} disabled={problems.length > 0} testId="vg-new-dryrun" onClick={dry}>Dry run on {howMany}</Btn>
        {started ? (
          <span className="vg-sub" data-testid="vg-new-dryrun-state">
            {mine?.vigil_status === "complete" ? "Done." : mine?.vigil_status === "failed" || mine?.workflow_status === "failed" ? "It failed." : "Running…"}
            {" "}{mine?.vigil_run_id ? <a className="text-link" href={here({ area: "tasks", new: null, run: mine.vigil_run_id })}>Open the dry run</a>
              : <a className="text-link" href={here({ area: "delivery_workflows", new: null, view: null, wfr: started })}>Watch it in Workflows</a>}
          </span>
        ) : null}
      </div>
      {started && mine ? <DryRunNumbers counts={mine.counts ?? {}} done={mine.vigil_status === "complete"} /> : null}
      {started && mine?.vigil_status === "complete" && mine.vigil_run_id && d.signalSet ? (
        <ThresholdPreview runId={mine.vigil_run_id} signals={d.signalSet.signals ?? []} noise={d.noise ?? null}
                          onNoise={async (p) => { patch({ noise: p }); await rerun(p); }} busy={busy} />
      ) : null}
    </Card>
  );
}

/**
 * PREVIEW AGAINST YOUR OWN THRESHOLDS (wireframe screen 2): each signal green, amber or red against
 * its Grafana lines, a sparkline with the Sev2/Sev3 lines, its breaches by duration, and the
 * one-bucket spikes the noise rule ignored. "Too noisy?" changes the task's noise profile and runs
 * the preview again.
 */
export function ThresholdPreview({ runId, signals, noise, onNoise, busy }: {
  runId: string; signals: SignalDraft[]; noise: string | null; onNoise: (profile: string) => void; busy: boolean;
}) {
  const report = useVigilRead<ReportDoc>(reportUrl(runId, "json"), 600_000);
  const doc = report.data;
  const previews = signalPreviews(signals, doc);
  const preview = doc?.preview;
  const sparkOf = (signalId: string): { v: (number | null)[]; region?: string | null } | null => {
    const own = preview?.signals?.[signalId];
    if (own && own.v?.length) return own;
    for (const bucket of ["new", "ongoing", "recurring"] as const) {
      for (const pr of (doc?.problems as unknown as Record<string, ReportProblem[]> | undefined)?.[bucket] ?? []) {
        if (pr.sparkline && pr.sparkline.signal === signalId) return pr.sparkline;
      }
    }
    return null;
  };
  const current = noise ?? "balanced";
  return (
    <div className="vg-col" data-testid="vg-new-preview" style={{ gap: 8 }}>
      <div className="vg-head">
        <b>Against your thresholds</b>
        <span className="vg-sub">each signal read against its own Sev2/Sev3 lines; breaches must be sustained</span>
        <span className="vg-spacer" />
        <span className="vg-sub">Too noisy?</span>
        <span className="vg-chips" data-testid="vg-new-noise">{NOISE_PROFILES.map((p) => (
          <Chip key={p.key} on={current === p.key} title={`${p.rule}. ${p.words}`} disabled={busy}
                testId={`vg-new-noise-${p.key}`} onClick={() => { if (p.key !== current) onNoise(p.key); }}>{p.name}</Chip>))}</span>
      </div>
      {report.error ? <p className="vg-err" role="alert">Couldn't read the preview's report: {report.error}</p> : null}
      {!doc && !report.error ? <p className="vg-note">Reading the preview…</p> : null}
      {preview?.regions?.length ? (
        <p className="vg-sub" data-testid="vg-new-preview-read">
          {previewPickedText(preview)}</p>
      ) : null}
      {doc ? (
        <div className="vg-table-wrap">
          <table className="vg-table" data-testid="vg-new-preview-table">
            <thead><tr><th>Signal</th><th>Week</th><th>Against thresholds</th><th>Breaches (sustained)</th></tr></thead>
            <tbody>
              {previews.map((x) => {
                const sp = sparkOf(x.signal);
                const lines = [x.thresholds?.sev2 != null ? { value: x.thresholds.sev2, band: "sev2" as const } : null,
                               x.thresholds?.sev3 != null ? { value: x.thresholds.sev3, band: "sev3" as const } : null]
                  .filter((l): l is { value: number; band: "sev2" | "sev3" } => Boolean(l));
                return (
                  <tr key={x.signal} data-testid={`vg-preview-${x.signal}`} data-state={x.state}>
                    <td><b>{x.title}</b><div className="vg-s">{thresholdWords(x.thresholds, x.unit)}</div></td>
                    <td style={{ minWidth: 160 }} data-testid={`vg-preview-spark-${x.signal}`}>
                      {sp ? <Spark values={sp.v} label={`${x.title} this week`} lines={lines} /> : <span className="vg-s">no data this period</span>}
                      {sp?.region ? <div className="vg-s">{sp.region}</div> : null}
                    </td>
                    <td>
                      <Pill tone={x.state === "red" ? "bad" : x.state === "amber" ? "warn" : "ok"} testId={`vg-preview-state-${x.signal}`}>
                        {x.worst ? `${x.worst} crossed` : x.thresholds ? "Within" : "No thresholds"}</Pill>
                      {x.breaches.length ? (
                        <div className="vg-s" data-testid={`vg-preview-agent-${x.signal}`}
                             title="A real run has the validator agent settle findings whose checks disagree; a preview runs the deterministic checks only">
                          {PREVIEW_AGENT_SKIPPED}</div>
                      ) : null}
                    </td>
                    <td className="vg-col" style={{ gap: 2 }}>
                      {x.breaches.slice(0, 3).map((b, i) => <span key={i} className="vg-s">{breachWords(b, x.unit)}</span>)}
                      {x.breaches.length > 3 ? <span className="vg-s">+{x.breaches.length - 3} more</span> : null}
                      {!x.breaches.length ? <span className="vg-s">no sustained breach</span> : null}
                      {x.thresholds ? <span className="vg-s" data-testid={`vg-preview-spikes-${x.signal}`}>
                        {x.spikesIgnored} one-bucket spike{x.spikesIgnored === 1 ? "" : "s"} ignored</span> : null}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
          <p className="vg-note" data-testid="vg-new-preview-agent-note">
            <b>{PREVIEW_AGENT_SKIPPED[0].toUpperCase() + PREVIEW_AGENT_SKIPPED.slice(1)}:</b> the deterministic checks ran; the validator
            agent that settles disagreements, and root cause, run on a real run only (no model spend here).</p>
        </div>
      ) : null}
    </div>
  );
}

/** What the dry run found, in numbers (final acceptance: "Done. Open the dry run" said nothing):
 *  live while it runs, final once it is done. */
export function dryRunNumbers(counts: Record<string, unknown>): { label: string; value: string }[] {
  const n = (k: string) => { const v = Number(counts[k]); return Number.isFinite(v) ? v : 0; };
  const cost = runCost(counts);
  const regions = n("regions_collected") || n("regions");
  return [
    { label: "regions", value: `${regions}${n("regions_not_collected") ? ` (${n("regions_not_collected")} not collected)` : ""}` },
    { label: "series", value: String(n("series")) },
    { label: "findings", value: String(n("findings") || n("region_findings")) },
    { label: "problems", value: String(n("problems")) },
    { label: "cost", value: `$${cost.usd.toFixed(2)}${cost.tokens ? ` · ${cost.tokens.toLocaleString("en-US")} tok` : ""}` },
  ];
}

function DryRunNumbers({ counts, done }: { counts: Record<string, unknown>; done: boolean }) {
  return (
    <div className="vg-chips" data-testid="vg-new-dryrun-numbers" aria-label={done ? "What the dry run found" : "The dry run so far"}>
      {dryRunNumbers(counts).map((x) => (
        <Pill key={x.label} tone={x.label === "problems" && x.value !== "0" ? "warn" : "mut"}>{x.value} {x.label}</Pill>
      ))}
      {done ? null : <span className="vg-sub">so far</span>}
    </div>
  );
}

function WhenStep({ d, patch }: StepProps) {
  const s = d.schedule;
  const set = (p: Partial<Schedule>) => patch({ schedule: { ...s, ...p } });
  return (
    <Card title="6 · When" testId="vg-new-when">
      <div className="vg-chips">
        {(["weekly", "daily", "on_demand"] as const).map((k) => (
          <Chip key={k} on={s.kind === k} testId={`vg-when-${k}`} onClick={() => set({ kind: k })}>
            <CalendarBlank size={12} aria-hidden /> {k === "on_demand" ? "On demand" : k === "daily" ? "Every day" : "Every week"}</Chip>
        ))}
      </div>
      {s.kind !== "on_demand" ? (
        <div className="vg-form">
          {s.kind === "weekly" ? (
            <label className="field"><span>Day</span>
              <PickSelect label="Day" testId="vg-when-day" value={String(s.day)} onChange={(v) => set({ day: Number(v) })}
                          choices={DAYS.map((w, i) => ({ value: String(i), label: w }))} /></label>
          ) : null}
          <label className="field"><span>Time</span>
            <input className="input" type="time" value={s.time} onChange={(e) => set({ time: e.target.value })} data-testid="vg-when-time" /></label>
          <label className="field"><span>Time zone</span>
            <input className="input" value={s.tz} onChange={(e) => set({ tz: e.target.value })} data-testid="vg-when-tz" /></label>
        </div>
      ) : null}
      <p className="vg-note" data-testid="vg-when-words"><b>{scheduleText(s)}</b>. A weekly task reviews the previous Monday to Sunday; a daily one the previous day. Missed runs catch up once; five failures in a row pause it.</p>
    </Card>
  );
}

function WhereStep({ d, patch, projectId }: StepProps & { projectId: string }) {
  const conn = useConnections(projectId);
  const none = conn.docs === 0;
  return (
    <Card title="7 · Where it goes" testId="vg-new-where">
      <div className="vg-chips">
        <Chip on disabled title="Always: Health & Reports shows it, kept for the retention period">HTML report</Chip>
        <Chip on disabled title="Always rendered beside the HTML, for a repo or a wiki">Markdown</Chip>
        <Chip on={d.confluence} testId="vg-out-confluence" title="Published as a page; a person approves before anything leaves the team"
              onClick={() => patch({ confluence: !d.confluence })}>Confluence · needs approval</Chip>
      </div>
      {d.confluence && none ? (
        <NotConnected what="Confluence" testId="vg-out-no-confluence" focus="documents"
                      means="The report would have nowhere to go: connect Confluence first, then name its space here." />
      ) : null}
      {d.confluence ? (
        <div className="vg-form">
          <label className="field"><span>Confluence space</span>
            <input className="input vg-mono" value={d.confluenceSpace} placeholder="SRE" data-testid="vg-out-space" onChange={(e) => patch({ confluenceSpace: e.target.value })} /></label>
          <label className="field"><span>Page title (optional)</span>
            <input className="input" value={d.confluenceTitle} placeholder={`${d.name} · <period>`} onChange={(e) => patch({ confluenceTitle: e.target.value })} /></label>
        </div>
      ) : null}
      <p className="vg-note">Copies already delivered (Confluence, email) are outside BOSS's retention.</p>
    </Card>
  );
}

function DataStep({ d, patch }: StepProps) {
  const settings = useVigilRead<SettingsView>(settingsUrl(), 300_000);
  const [store, setStore] = useState<null | { ok: boolean; backend?: string; error?: string }>(null);
  useEffect(() => {
    let live = true;
    void fetch(storeHealthUrl(), { cache: "no-store" }).then(async (r) => {
      const b = await r.json().catch(() => ({}));
      if (live) setStore(r.ok ? b : { ok: false, error: String((b as { detail?: unknown }).detail ?? r.status) });
    }).catch(() => { if (live) setStore(null); });
    return () => { live = false; };
  }, []);
  const def = Number(getIn(settings.data?.effective, "retention.default_days") ?? 21);
  const ceiling = Number(getIn(settings.data?.effective, "retention.ceiling_days") ?? 90);
  const days = d.retentionDays ?? def;
  return (
    <Card title="8 · Data & retention" testId="vg-new-data">
      <dl className="vg-kv">
        <dt>Stored in</dt>
        <dd><Database size={13} aria-hidden /> The Vigil store{store?.backend ? <> · <span className="vg-mono">{String(store.backend)}</span></> : null}. <b>Not in the database.</b>
          {store && !store.ok ? <span className="vg-err"> The store did not answer: {store.error}</span> : null}</dd>
        <dt>Kept for</dt>
        <dd><span className="vg-knob-in">
          <input className="input" type="number" min={1} max={ceiling} value={days} style={{ maxWidth: 90 }} data-testid="vg-new-days"
                 onChange={(e) => { const n = Math.round(Number(e.target.value)); patch({ retentionDays: Number.isFinite(n) && n >= 1 ? Math.min(n, ceiling) : null }); }} />
          <span>days, then the run's folder is deleted (org default {def}, ceiling {ceiling})</span></span></dd>
        <dt>Baseline</dt><dd>Re-pulled from the metrics source each run; no long-lived copy</dd>
        <dt>Encryption</dt><dd><Pill tone="mut">P2</Pill> per-task key in the vault or your KMS</dd>
      </dl>
    </Card>
  );
}

function ReviewStep({ d, patch, onCreated }: StepProps & { onCreated: (taskId: string) => void }) {
  const [busy, setBusy] = useState(false);
  const problems = draftProblems(d);
  const create = async () => {
    setBusy(true);
    const task = await saveTask(d, patch, { schedule: true });
    setBusy(false);
    if (task) onCreated(task.id);
  };
  return (
    <Card title="9 · Review" testId="vg-new-review">
      <dl className="vg-kv">
        <dt>Task</dt><dd><b>{d.name}</b>{d.purpose ? <div className="vg-s">{d.purpose}</div> : null}</dd>
        <dt>Signals</dt><dd>{d.signalSet ? `${d.signalSet.name} · ${d.signalSet.signal_count} signals${(d.extraSets ?? []).length ? ` + ${(d.extraSets ?? []).length} more dashboard${(d.extraSets ?? []).length === 1 ? "" : "s"}` : ""}` : <span className="vg-s">none yet</span>}</dd>
        <dt>Regions</dt><dd>{selectorText(d.selector)}</dd>
        <dt>Health model</dt><dd data-testid="vg-review-model">{(d.skills ?? []).length
          ? `Standard + ${d.skills.length === 1 ? `skill ${d.skills[0]}` : `${d.skills.length} skills (${d.skills.join(", ")})`}`
          : "Standard (availability first)"}</dd>
        <dt>Covers</dt><dd>
          <PickSelect label="Covers" testId="vg-new-period" value={String(d.periodDays)} onChange={(v) => patch({ periodDays: Number(v) })}
                      choices={[{ value: "7", label: "the previous week" }, { value: "1", label: "the previous day" }, { value: "14", label: "two weeks" }]} /></dd>
        <dt><label htmlFor="vg-sampling-step">Metric sampling interval</label></dt><dd>
          <PickSelect id="vg-sampling-step" label="Metric sampling interval" testId="vg-sampling-step" value={String(d.stepSeconds ?? 300)}
                      onChange={(v) => patch({ stepSeconds: Number(v) })}
                      choices={[60, 120, 300, 600, 900].map((n) => ({ value: String(n), label: `${n / 60} min` }))} />
        </dd>
        <dt>When</dt><dd>{scheduleText(d.schedule)}</dd>
        <dt>Where</dt><dd>HTML and Markdown{d.confluence ? `, Confluence space ${d.confluenceSpace || "?"} (approved by a person)` : ""}</dd>
        <dt>Kept for</dt><dd>{d.retentionDays ? `${d.retentionDays} days` : "the org default"}</dd>
        <dt>Budget</dt><dd><span className="vg-knob-in">
          <input className="input" type="number" min={0} step={1} value={d.budget ?? ""} placeholder="none" style={{ maxWidth: 110 }} data-testid="vg-new-budget"
                 onChange={(e) => patch({ budget: e.target.value === "" ? null : Math.max(0, Number(e.target.value)) })} />
          <span className="vg-sub">USD a run, for validation and root cause (detection is free)</span></span></dd>
      </dl>
      {problems.length ? <p className="vg-err" data-testid="vg-new-problems">{problems.join(" ")}</p> : null}
      <div className="vg-acts">
        <Btn icon={Check} primary permission="vigil:manage" busy={busy} disabled={problems.length > 0} testId="vg-new-create" onClick={create}>
          {d.taskId ? "Save and schedule" : "Create task"}</Btn>
      </div>
    </Card>
  );
}
