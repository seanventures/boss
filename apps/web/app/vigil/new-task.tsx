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
import {
  ArrowLeft, ArrowRight, Broadcast, CalendarBlank, Check, Database, Heartbeat, Play, Plus, X,
} from "@phosphor-icons/react";

import {
  getIn, groupsUrl, regionsUrl, settingsUrl, storeHealthUrl, timezoneSuspect,
  type RegionSelector, type ResolvedSelector, type SettingsView, type VigilGroup, type VigilRegion,
} from "../../lib/vigil";
import { Btn, Card, Chip, Pill, useHere, useVigilRead } from "./kit";
import { HEALTH_SKILL_KIND, draftWithBoss } from "./health-models";
import { vgWrite } from "./write";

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
  selector: RegionSelector;
  skills: string[];
  schedule: Schedule;
  outputs: string[];
  retentionDays: number | null;
};

export function NewTask({ projectId, onClose }: {
  projectId: string; actor: string; onClose: () => void; onCreated: (taskId: string) => void;
}) {
  const [step, setStep] = useState(0);
  const [done, setDone] = useState<Set<number>>(new Set());
  const tz = typeof Intl !== "undefined" ? Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC" : "UTC";
  const [d, setD] = useState<Draft>({
    name: "Weekly health & anomaly report", purpose: "", dashboard: "",
    selector: { groups: [] }, skills: [],
    schedule: { kind: "weekly", time: "07:00", day: 0, tz }, outputs: ["html"], retentionDays: null,
  });
  const patch = (p: Partial<Draft>) => setD((cur) => ({ ...cur, ...p }));
  const next = () => { setDone((s) => new Set(s).add(step)); setStep((s) => Math.min(STEP_NAMES.length - 1, s + 1)); };
  const back = () => setStep((s) => Math.max(0, s - 1));

  return (
    <div className="vg-col" data-testid="vg-new-task">
      <div className="vg-head">
        <button type="button" className="text-link" onClick={onClose} data-testid="vg-new-close">← Tasks</button>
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
      {step === 4 ? <TryStep /> : null}
      {step === 5 ? <WhenStep d={d} patch={patch} /> : null}
      {step === 6 ? <WhereStep d={d} patch={patch} /> : null}
      {step === 7 ? <DataStep d={d} patch={patch} /> : null}
      {step === 8 ? <ReviewStep d={d} /> : null}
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
  return (
    <Card title="2 · Signals: import a Grafana dashboard" testId="vg-new-signals">
      <p className="vg-note">Paste a Grafana dashboard URL or its JSON. BOSS reads its panels, queries, units and the <span className="vg-mono">$region</span> variable,
        and proposes a kind and direction for each panel for you to confirm.</p>
      <textarea className="textarea" rows={4} value={d.dashboard} data-testid="vg-new-dashboard"
                placeholder="https://grafana.example.com/d/checkout-slo   or the dashboard JSON"
                onChange={(e) => patch({ dashboard: e.target.value })} />
      <div className="vg-acts">
        <Btn icon={Broadcast} primary disabled testId="vg-new-import" title="Reading a dashboard needs the Vigil pipeline API">Read the dashboard</Btn>
      </div>
    </Card>
  );
}

function RegionsStep({ d, patch }: StepProps) {
  const here = useHere();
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
  const doubtful = all.filter((r) => picked.has(r.key)).map((r) => ({ r, d: timezoneSuspect(r) })).filter((x) => x.d);
  return (
    <div className="vg-row">
      <Card title="3 · Regions" testId="vg-new-regions">
        <div className="vg-chips">
          <Chip on={sel.all === true} testId="vg-sel-all" onClick={() => patch({ selector: sel.all ? { groups: [] } : { all: true, exclude: sel.exclude } })}>All active</Chip>
          {gs.map((g) => (
            <Chip key={g.name} on={!sel.all && (sel.groups ?? []).includes(g.name)} testId={`vg-sel-${g.name}`}
                  title={g.tier !== null ? `tier ${g.tier}` : undefined} onClick={() => toggle("groups", g.name)}>
              {g.name} ({counts[g.name] ?? 0})
            </Chip>
          ))}
          {!gs.length ? <span className="vg-sub">No region groups yet: pick all, or add group rules under Regions.</span> : null}
        </div>
        <div className="vg-chips" aria-label="Tiers">
          {[0, 1, 2, 3].map((t) => (
            <Chip key={t} on={(sel.tiers ?? []).includes(t)} testId={`vg-sel-tier-${t}`}
                  onClick={() => { const cur = sel.tiers ?? []; patch({ selector: { ...sel, tiers: cur.includes(t) ? cur.filter((x) => x !== t) : [...cur, t] } }); }}>
              tier {t}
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
              {" "}· tier 0 first, then by traffic</>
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

function ModelStep({ d, patch, projectId }: StepProps & { projectId: string }) {
  const skills = useVigilRead<{ items: { id: string; kind: string; description: string }[] }>(
    projectId ? `/v1/skills?project_id=${encodeURIComponent(projectId)}` : null, 300_000);
  const mine = (skills.data?.items ?? []).filter((s) => s.kind === HEALTH_SKILL_KIND);
  return (
    <Card title="4 · Health model" testId="vg-new-model">
      <div className="vg-chips">
        <Chip on title="Availability first: weights and grades from Vigil settings">Standard (availability first)</Chip>
        {mine.map((s) => (
          <Chip key={s.id} on={d.skills.includes(s.id)} title={s.description} testId={`vg-new-skill-${s.id}`}
                onClick={() => patch({ skills: d.skills.includes(s.id) ? d.skills.filter((x) => x !== s.id) : [...d.skills, s.id] })}>
            + skill: {s.id}
          </Chip>
        ))}
        <Chip on={false} testId="vg-new-skill-draft" onClick={() => draftWithBoss()}><Plus size={12} aria-hidden /> Draft a skill with BOSS</Chip>
      </div>
      <p className="vg-note">A skill overrides availability for the services it names and adds the repos, log sources and hosts root cause uses. Everything else uses the standard model.</p>
    </Card>
  );
}

function TryStep() {
  return (
    <Card title="5 · Try it" testId="vg-new-try">
      <p className="vg-note">A dry run on a sample of regions: it collects, detects and scores without sending anything, so you see what the report will say before it is scheduled.</p>
      <div className="vg-acts"><Btn icon={Play} primary disabled testId="vg-new-dryrun" title="A dry run needs the Vigil pipeline API">Dry run on 3 regions</Btn></div>
    </Card>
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
              <select className="input" value={s.day} onChange={(e) => set({ day: Number(e.target.value) })} data-testid="vg-when-day">
                {DAYS.map((w, i) => <option key={w} value={i}>{w}</option>)}
              </select></label>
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

const OUTPUTS: { key: string; label: string; tip: string; person?: boolean }[] = [
  { key: "html", label: "HTML report", tip: "Always: Health & Reports shows it, kept for the retention period" },
  { key: "confluence", label: "Confluence", tip: "Published as a page; a person approves before anything leaves the team", person: true },
  { key: "markdown", label: "Markdown", tip: "For a repo or a wiki" },
  { key: "notify", label: "Notify the team", tip: "A short summary with the grade and new problems, through Govern › notification channels" },
];

function WhereStep({ d, patch }: StepProps) {
  return (
    <Card title="7 · Where it goes" testId="vg-new-where">
      <div className="vg-chips">
        {OUTPUTS.map((o) => (
          <Chip key={o.key} on={d.outputs.includes(o.key)} title={o.tip} testId={`vg-out-${o.key}`} disabled={o.key === "html"}
                onClick={() => patch({ outputs: d.outputs.includes(o.key) ? d.outputs.filter((x) => x !== o.key) : [...d.outputs, o.key] })}>
            {o.label}{o.person ? " · needs approval" : ""}
          </Chip>
        ))}
      </div>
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

function ReviewStep({ d }: { d: Draft }) {
  return (
    <Card title="9 · Review" testId="vg-new-review">
      <dl className="vg-kv">
        <dt>Task</dt><dd><b>{d.name}</b>{d.purpose ? <div className="vg-s">{d.purpose}</div> : null}</dd>
        <dt>Signals</dt><dd>{d.dashboard ? <span className="vg-mono">{d.dashboard.slice(0, 80)}</span> : <span className="vg-s">none yet</span>}</dd>
        <dt>Regions</dt><dd>{d.selector.all ? "All active" : [...(d.selector.groups ?? []), ...(d.selector.tiers ?? []).map((t) => `tier ${t}`)].join(", ") || <span className="vg-s">none picked</span>}
          {d.selector.exclude?.length ? <span className="vg-s"> · excluding {d.selector.exclude.join(", ")}</span> : null}</dd>
        <dt>Health model</dt><dd>Standard{d.skills.length ? ` + ${d.skills.join(", ")}` : ""}</dd>
        <dt>When</dt><dd>{scheduleText(d.schedule)}</dd>
        <dt>Where</dt><dd>{d.outputs.map((o) => OUTPUTS.find((x) => x.key === o)?.label ?? o).join(", ")}</dd>
        <dt>Kept for</dt><dd>{d.retentionDays ? `${d.retentionDays} days` : "the org default"}</dd>
      </dl>
      <div className="vg-acts">
        <Btn icon={Check} primary disabled testId="vg-new-create" title="Creating a task needs the Vigil pipeline API">Create task</Btn>
      </div>
    </Card>
  );
}
