"use client";

/**
 * START FROM A DASHBOARD (P1; DESIGN-team-packs §5, wireframe screen 1). A permanent entry in the
 * Health & Reports and Tasks headers, never only an empty state.
 *
 *   ① Dashboards: paste one or more Grafana URLs (read through a Grafana source), or upload JSON
 *   ② Here's what we understood: services · signal kinds · thresholds found (Sev2/Sev3 and the line
 *      they came from) · regions from the dashboard variables · noise profile — chips, "needs you" marks
 *   ③ Looks right → New task, prefilled, at Try it (preview), then schedule and outputs
 *
 * Reading uses no model: the import (POST /v1/vigil/signal-sets/import) parses each dashboard.
 */
import React, { useMemo, useRef, useState } from "react";
import { ArrowLeft, ArrowRight, FileArrowUp, Gauge, Lightning, SquaresFour } from "@phosphor-icons/react";

import { Sheet } from "../infra/kit";
import {
  pickableSources,
  NOISE_PROFILES, settingsUrl, signalSetsUrl, sourcesUrl, understood, getIn,
  type SettingsView, type SignalSet, type VigilSource,
} from "../../lib/vigil";
import { Btn, Chip, Pill, useHere, useVigilRead } from "./kit";
import { vgWrite } from "./write";
import { couldNot } from "../../lib/action-result";

type Read = { what: string; ok: boolean; set?: SignalSet; error?: string };

/** The largest dashboard file the console sends (the API refuses more with 413, #554 review). */
export const MAX_DASHBOARD_BYTES = 5 * 1024 * 1024;

/** Why a file cannot be uploaded, in words, or null when it can. */
export function uploadRefusal(f: { name: string; size: number }): string | null {
  return f.size > MAX_DASHBOARD_BYTES
    ? `${f.name} is ${(f.size / 1024 / 1024).toFixed(1)} MB; a dashboard can be at most 5 MB. Export just the dashboard JSON.`
    : null;
}

/** The header button, on Health & Reports and Tasks, always (Getting started never disappears). */
export function StartFromDashboardButton({ testId = "vg-start-dashboard" }: { testId?: string }) {
  const [open, setOpen] = useState(false);
  return (
    <>
      <Btn icon={SquaresFour} permission="vigil:manage" testId={testId} onClick={() => setOpen(true)}
           title="Paste a Grafana dashboard: BOSS reads its services, signals, thresholds and regions, you confirm, then preview">
        Start from a dashboard</Btn>
      {open ? <StartFromDashboard onClose={() => setOpen(false)} /> : null}
    </>
  );
}

export function StartFromDashboard({ onClose }: { onClose: () => void }) {
  const here = useHere();
  const sources = useVigilRead<{ sources: VigilSource[] }>(sourcesUrl(), 120_000);
  const settings = useVigilRead<SettingsView>(settingsUrl(), 300_000);
  const [step, setStep] = useState<"dashboards" | "understood">("dashboards");
  const [urls, setUrls] = useState("");
  const [files, setFiles] = useState<{ name: string; json: unknown }[]>([]);
  const [refused, setRefused] = useState<string[]>([]);
  const [sourceId, setSourceId] = useState<string>("");
  const [busy, setBusy] = useState(false);
  const [reads, setReads] = useState<Read[]>([]);
  const [chosen, setChosen] = useState<string | null>(null);
  const [noise, setNoise] = useState<string | null>(null);
  const file = useRef<HTMLInputElement>(null);
  const list = pickableSources(sources.data?.sources);
  const grafana = list.filter((s) => s.kind === "grafana" || s.kind === "mcp");
  const src = sourceId || (grafana.length === 1 ? grafana[0].id : list.length === 1 ? list[0].id : "");
  const lines = urls.split(/\s+/).map((u) => u.trim()).filter(Boolean);
  const orgNoise = String(getIn(settings.data?.effective, "noise.profile") ?? "balanced");
  const pickedNoise = noise ?? orgNoise;
  const sets = reads.filter((r) => r.ok && r.set).map((r) => r.set as SignalSet);
  const u = useMemo(() => understood(sets), [sets]);
  const forTask = sets.find((s) => s.id === chosen) ?? sets[0] ?? null;

  const read = async () => {
    setBusy(true);
    const out: Read[] = [];
    for (const url of lines) {
      const got = await vgWrite<{ signal_set: SignalSet }>(`${signalSetsUrl()}/import`, { url, source_id: src }, "Read the dashboard", "POST",
                                                            { quiet: true, ownError: true });
      out.push(got.ok && got.body ? { what: url, ok: true, set: got.body.signal_set }
        : { what: url, ok: false, error: couldNot("read this dashboard", got.error, "Check the URL and that the Grafana source can reach it.") });
    }
    for (const f of files) {
      const got = await vgWrite<{ signal_set: SignalSet }>(`${signalSetsUrl()}/import`, { dashboard: f.json, ...(src ? { source_id: src } : {}) },
                                                            "Read the dashboard", "POST", { quiet: true, ownError: true });
      out.push(got.ok && got.body ? { what: f.name, ok: true, set: got.body.signal_set }
        : { what: f.name, ok: false, error: couldNot("read this dashboard", got.error, "Check that it is a Grafana dashboard JSON export.") });
    }
    setReads(out);
    setBusy(false);
    if (out.some((r) => r.ok)) { setChosen(out.find((r) => r.ok)?.set?.id ?? null); setStep("understood"); }
  };

  const proceed = () => {
    if (!forTask) return;
    onClose();
    // Several dashboards read: ONE task over all of them (a section per dashboard in its report).
    const also = sets.filter((x) => x.id !== forTask.id).map((x) => x.id);
    window.location.assign(here({ area: "tasks", view: null, task: null, run: null, new: "1", from: "dashboard",
                                  set: forTask.id, also: also.length ? also.join(",") : null,
                                  source: src || forTask.source_id || null, noise: pickedNoise }));
  };

  return (
    <Sheet title="Start from a dashboard" testId="vg-start-sheet" onClose={onClose} wide>
      <nav className="vg-stepper" aria-label="Steps">
        <span className="vg-step" aria-current={step === "dashboards" ? "step" : undefined}>1 Dashboards</span>
        <span className="vg-step" aria-current={step === "understood" ? "step" : undefined}>2 What we understood</span>
        <span className="vg-step">3 Preview</span>
        <span className="vg-step">4 Schedule &amp; outputs</span>
      </nav>
      {step === "dashboards" ? (
        <div className="vg-col" data-testid="vg-start-dashboards">
          <label className="field"><span>Grafana dashboard URLs, one per line</span>
            <textarea className="textarea vg-mono" rows={3} value={urls} onChange={(e) => setUrls(e.target.value)}
                      placeholder={"https://grafana.example.com/d/svc-slo\nhttps://grafana.example.com/d/svc-capacity"} data-testid="vg-start-urls" />
          </label>
          <div className="vg-acts">
            <Btn icon={FileArrowUp} testId="vg-start-upload" onClick={() => file.current?.click()}>Upload dashboard JSON</Btn>
            <input ref={file} type="file" accept=".json,application/json" multiple hidden data-testid="vg-start-file"
                   onChange={async (e) => {
                     const all = [...(e.target.files ?? [])];
                     // Too large is refused here, before it is read (and the API refuses it too).
                     setRefused(all.map(uploadRefusal).filter((x): x is string => Boolean(x)));
                     const picked = await Promise.all(all.filter((f) => !uploadRefusal(f)).map(async (f) => {
                       try { return { name: f.name, json: JSON.parse(await f.text()) as unknown }; } catch { return null; }
                     }));
                     setFiles((cur) => [...cur, ...picked.filter((x): x is { name: string; json: unknown } => Boolean(x))]);
                     e.target.value = "";
                   }} />
            {files.map((f) => <Pill key={f.name} tone="mut">{f.name}</Pill>)}
          </div>
          {refused.map((r) => <p key={r} className="vg-err" role="alert" data-testid="vg-start-too-big">{r}</p>)}
          <div className="vg-col" style={{ gap: 4 }}>
            <span className="vg-sub">Read and collect through</span>
            <div className="vg-chips" data-testid="vg-start-sources">
              {list.map((s) => <Chip key={s.id} on={src === s.id} onClick={() => setSourceId(s.id)} testId={`vg-start-src-${s.id}`}>{s.name} · {s.kind}</Chip>)}
              {!list.length ? <span className="vg-sub">No metric source yet: add one in New task › Signals, or in Getting started.</span> : null}
            </div>
            {lines.length && !grafana.some((g) => g.id === src) ? (
              <p className="vg-note">Choose a Grafana or MCP source to read the URL, or upload the dashboard JSON.</p>) : null}
          </div>
          {reads.filter((r) => !r.ok).map((r) => <p key={r.what} className="vg-err" role="alert">{r.what}: {r.error}</p>)}
          <div className="vg-acts">
            <span className="vg-spacer" />
            <Btn icon={ArrowRight} primary busy={busy} permission="vigil:manage" testId="vg-start-read"
                 disabled={(!lines.length && !files.length) || (lines.length > 0 && !grafana.some((g) => g.id === src))}
                 onClick={read}>Read {lines.length + files.length || ""} dashboard{lines.length + files.length === 1 ? "" : "s"}</Btn>
          </div>
        </div>
      ) : (
        <div className="vg-col" data-testid="vg-start-understood">
          <div className="vg-head"><h3 className="vg-h3">Here's what we understood</h3>
            {u.needsYou ? <Pill tone="warn" testId="vg-start-needs">{u.needsYou} need{u.needsYou === 1 ? "s" : ""} you</Pill> : <Pill tone="ok">all clear</Pill>}</div>
          <dl className="vg-kv">
            <dt>Dashboards</dt>
            <dd className="vg-chips">{u.sets.map((x) => <Pill key={x.id} tone="mut">{x.name} · {x.signals} signals</Pill>)}
              {reads.filter((r) => !r.ok).map((r) => <Pill key={r.what} tone="bad" title={r.error}>{r.what}: not read</Pill>)}</dd>
            <dt>Services</dt>
            <dd className="vg-chips" data-testid="vg-start-services">
              {u.services.length ? u.services.map((s) => <Chip key={s} on>{s}</Chip>)
                : <Pill tone="warn">not named in the queries · needs you</Pill>}</dd>
            <dt>Signals</dt>
            <dd className="vg-chips">{u.kinds.map(([k, n]) => <Chip key={k} on>{k} · {n}</Chip>)}</dd>
            <dt>Thresholds found</dt>
            <dd className="vg-col" style={{ gap: 4 }} data-testid="vg-start-thresholds">
              {u.thresholds.length ? u.thresholds.slice(0, 8).map((t, i) => (
                <span key={i} className="vg-tags">
                  <Chip on={!t.needs}><Gauge size={12} aria-hidden /> {t.signal}: {t.text}</Chip>
                  <span className="vg-s">from {t.source}</span>
                  {t.needs ? <Pill tone="warn">needs you</Pill> : null}
                </span>
              )) : <span className="vg-sub">None on these panels: Vigil's statistics still run, and you can set Sev2/Sev3 per signal in Tasks › Signals.</span>}
              {u.thresholds.length > 8 ? <span className="vg-sub">+{u.thresholds.length - 8} more thresholds</span> : null}
            </dd>
            <dt>Regions</dt>
            <dd className="vg-chips" data-testid="vg-start-regions">
              {u.regionVariables.length ? u.regionVariables.map((v) => <Chip key={v} on>${v} variable → matched to your regions each run</Chip>)
                : <Pill tone="warn">no region variable · needs you (Tasks › Regions)</Pill>}</dd>
            <dt>Noise</dt>
            <dd className="vg-col" style={{ gap: 4 }}>
              <span className="vg-chips" data-testid="vg-start-noise">{NOISE_PROFILES.map((p) => (
                <Chip key={p.key} on={pickedNoise === p.key} title={p.words} onClick={() => setNoise(p.key)} testId={`vg-start-noise-${p.key}`}>
                  <Lightning size={12} aria-hidden /> {p.name} · {p.rule}</Chip>))}</span>
              <span className="vg-s">{NOISE_PROFILES.find((p) => p.key === pickedNoise)?.words}</span>
            </dd>
            {sets.length > 1 ? (
              <>
                <dt>First task watches</dt>
                <dd className="vg-chips">{sets.map((s) => <Chip key={s.id} on={forTask?.id === s.id} onClick={() => setChosen(s.id)}>{s.name}</Chip>)}</dd>
              </>
            ) : null}
          </dl>
          <p className="vg-note">Signals and thresholds that need you can be corrected in Tasks › Signals at any time; the preview shows each signal against its own lines.</p>
          <div className="vg-acts">
            <Btn icon={ArrowLeft} testId="vg-start-back" onClick={() => setStep("dashboards")}>Back</Btn>
            <span className="vg-spacer" />
            <Btn icon={ArrowRight} primary permission="vigil:manage" disabled={!forTask} testId="vg-start-go"
                 title="Opens New task with this dashboard, at the preview (a dry run against your thresholds)" onClick={proceed}>Looks right</Btn>
          </div>
        </div>
      )}
    </Sheet>
  );
}
