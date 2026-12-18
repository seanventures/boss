"use client";

/**
 * VIGIL SETTINGS (BOSSAPP-1678, S6; BUILD.md "Settings", decisions 8 and 10). Not in the
 * wireframes: the operator asked for it. Every knob the store holds, each with the plain-words
 * explanation from the engine's registry (GET /v1/vigil/settings/registry: S2's PARAMS plus the
 * org knobs), never a copy of that text here.
 *
 *   Detection      sensitivity ──●───── 4.0   false-discovery q   detectors that must agree   hard rules
 *                  baseline weeks   peer comparison
 *   Detectors      [availability] [latency] … → each detector on/off, its parameters
 *   Tiers          0 Critical: sensitivity, minimum duration … 3 Low
 *   Health         weights ▇▇▇▇▇ · grade cutoffs · missed-availability cap
 *   Models         validator engine + model · root-cause engine + model (apart from global routing)
 *   Data           retention default and ceiling · regions at once · cores kept free
 *                                                         [3 changes]  [Discard]  [Save]
 *
 * The org stores only what it changed (overridesFrom), with a version: a save over someone
 * else's newer one is refused (409) and says to reload.
 */
import React, { useEffect, useMemo, useState } from "react";
import { PickSelect } from "../../components/pick-select";
import {
  ArrowCounterClockwise, ClockCounterClockwise, Database, FloppyDisk, Gauge, Heartbeat, Robot, SlidersHorizontal, Stack, Ticket, X,
} from "@phosphor-icons/react";

import { Skeleton } from "../infra/kit";
import { useGate } from "../../components/gated";
import { showToast } from "../client-forms";
import {
  NOISE_PROFILES, TIER_WORDS, enginesFrom, enginesUrl, getIn, knobDoc, knobProblem, overridesFrom, settingsProblems, settingsServerErrors, paramDoc, registryUrl, setIn, settingsHistoryUrl,
  settingsUrl, storeHealthUrl,
  type EngineOption, type SettingsHistory, type SettingsObject, type SettingsRegistry, type SettingsView,
} from "../../lib/vigil";
import { Btn, Card, Chip, ReadError, useVigilRead } from "./kit";
import { vgWrite } from "./write";
import { couldNot, reasonOf } from "../../lib/action-result";
import { actorWords } from "../../lib/actor-words";
import { useIdentity } from "../../components/identity/identity-provider";

/** The browser's own IANA list, for the timezone picker's suggestions. */
const TZ_NAMES: string[] = (() => {
  try {
    const f = (Intl as unknown as { supportedValuesOf?: (k: string) => string[] }).supportedValuesOf;
    return f ? ["UTC", ...f("timeZone")] : ["UTC"];
  } catch { return ["UTC"]; }
})();

const KINDS = ["availability", "latency", "errors", "traffic", "saturation", "queue", "business", "other"];

type Ctx = {
  reg: SettingsRegistry | null;
  edited: SettingsObject;
  base: SettingsObject;
  set: (path: string, value: unknown) => void;
  canEdit: boolean;
};

export function SettingsTab({ projectId }: { projectId: string }) {
  const view = useVigilRead<SettingsView>(settingsUrl(), 120_000);
  const reg = useVigilRead<SettingsRegistry>(registryUrl(), 600_000);
  const engineList = useVigilRead<unknown>(enginesUrl(), 600_000);
  const gate = useGate("vigil:manage");
  const viewer = useIdentity().me?.principal_id ?? null;
  const [edited, setEdited] = useState<SettingsObject | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string[] | null>(null);
  const [showHistory, setShowHistory] = useState(false);
  const base = view.data?.effective ?? null;
  // A fresh answer replaces the form only while nothing is being edited.
  useEffect(() => { if (base && edited === null) setEdited(base); }, [base, edited]);
  const engines = useMemo(() => enginesFrom(engineList.data), [engineList.data]);

  if (view.loading || !edited || !base) {
    return (
      <div className="vg-col" data-testid="vg-settings">
        <ReadError error={view.error} onRetry={view.refresh} what="Vigil settings" />
        {view.error ? null : <Skeleton testId="vg-settings-loading" />}
      </div>
    );
  }
  const defaults = view.data?.defaults ?? {};
  const overrides = overridesFrom(defaults, edited);
  // `tiers` and `series_overrides` are replaced whole when saved (settings.py _FREE_FORM).
  if ("tiers" in overrides) overrides.tiers = edited.tiers;
  const dirty = JSON.stringify(edited) !== JSON.stringify(base);
  const changedPaths = dirty ? countLeaves(overridesFrom(base, edited)) : 0;
  // CHECKED HERE FIRST (acceptance D-14): the registry's ranges, before anything is sent.
  const problems = settingsProblems(reg.data, edited);
  const ctx: Ctx = {
    reg: reg.data, edited, base, canEdit: gate.allowed,
    set: (path, value) => { setError(null); setEdited((cur) => setIn(cur ?? base, path, value)); },
  };
  const save = async () => {
    setBusy(true);
    setError(null);
    const got = await vgWrite<{ org: SettingsView["org"] }>("/v1/vigil/settings",
      { settings: overrides, expected_version: view.data?.org.version ?? 0 }, "Save Vigil settings", "PUT",
      { done: "Vigil settings saved", ownError: true });
    setBusy(false);
    if (got.ok) { setEdited(null); view.refresh(); } else setError(settingsServerErrors(got.error, reg.data));
  };
  const org = view.data?.org;

  return (
    <div className="vg-col" data-testid="vg-settings">
      <div className="vg-head">
        <h2 className="vg-h3" style={{ fontSize: "1.05rem" }}>Vigil settings</h2>
        <span className="vg-sub" data-testid="vg-settings-version">
          {org && org.version ? `version ${org.version} · saved by ${actorWords(org.updated_by, null, viewer)} · ${org.updated_at?.slice(0, 10) ?? ""}` : "the shipped defaults"}
          {" · "}{countLeaves(view.data?.org.settings ?? {})} changed from the defaults
        </span>
        <span className="vg-spacer" />
        <Btn icon={ClockCounterClockwise} testId="vg-settings-history" title="Every saved version, and who saved it"
             onClick={() => setShowHistory((v) => !v)}>History</Btn>
        <Btn icon={ArrowCounterClockwise} permission="vigil:manage" testId="vg-settings-reset"
             title="Put every knob back to the shipped defaults (saved only when you press Save)"
             onClick={() => setEdited(defaults)}>Defaults</Btn>
      </div>
      <ReadError error={reg.error} onRetry={reg.refresh} what="The settings explanations" />
      {showHistory ? <HistoryCard onRestore={(s) => { setEdited(mergeOver(defaults, s)); setShowHistory(false); }} /> : null}

      <DetectionCard {...ctx} />
      <DetectorsCard {...ctx} />
      <TiersCard {...ctx} />
      <HealthCard {...ctx} />
      <ModelsCard {...ctx} engines={engines} enginesError={engineList.error} />
      <GroupingCard {...ctx} />
      <ImpactCard {...ctx} />
      <DataCard {...ctx} engines={engines} />

      {dirty ? (
        <div className="vg-savebar" data-testid="vg-settings-savebar" role="region" aria-label="Unsaved changes">
          <b>{changedPaths} change{changedPaths === 1 ? "" : "s"}</b>
          <span className="vg-sub">Saved as the org's settings. Tasks can still override any of them.</span>
          {problems.length ? (
            <div className="vg-err" role="alert" data-testid="vg-settings-problems">
              <b>Fix {problems.length === 1 ? "this" : `these ${problems.length}`} before saving:</b>
              <ul style={{ margin: "2px 0 0", paddingLeft: 18 }}>{problems.slice(0, 6).map((x) => <li key={x.path}>{x.label}: {x.text}</li>)}</ul>
            </div>
          ) : error?.length ? (
            <div className="vg-err" role="alert" data-testid="vg-settings-error">
              <b>Couldn't save: BOSS refused {error.length === 1 ? "this value" : "these values"}.</b>
              <ul style={{ margin: "2px 0 0", paddingLeft: 18 }}>{error.map((x) => <li key={x}>{x}</li>)}</ul>
            </div>
          ) : null}
          <span className="vg-spacer" />
          <Btn icon={X} testId="vg-settings-discard" onClick={() => { setEdited(base); setError(null); }}>Discard</Btn>
          <Btn icon={FloppyDisk} primary permission="vigil:manage" busy={busy} disabled={problems.length > 0} testId="vg-settings-save" onClick={save}
               title={problems.length ? "Fix the values marked in red first" : undefined}>Save</Btn>
        </div>
      ) : null}
    </div>
  );
}

function countLeaves(o: unknown): number {
  if (!o || typeof o !== "object" || Array.isArray(o)) return 1;
  return Object.values(o as Record<string, unknown>).reduce<number>((n, v) => n + countLeaves(v), 0);
}

function mergeOver(base: SettingsObject, over: SettingsObject): SettingsObject {
  let out = base;
  const walk = (o: Record<string, unknown>, prefix: string) => {
    for (const [k, v] of Object.entries(o)) {
      const p = prefix ? `${prefix}.${k}` : k;
      if (v && typeof v === "object" && !Array.isArray(v)) walk(v as Record<string, unknown>, p);
      else out = setIn(out, p, v);
    }
  };
  walk(over, "");
  return out;
}

// ── one knob ─────────────────────────────────────────────────────────────────────────────────

function Knob({ path, ctx, children, label }: { path: string; ctx: Ctx; children: React.ReactNode; label?: string }) {
  const doc = knobDoc(ctx.reg, path);
  const changed = JSON.stringify(getIn(ctx.edited, path)) !== JSON.stringify(getIn(ctx.base, path));
  const problem = knobProblem(ctx.reg, path, getIn(ctx.edited, path));
  return (
    <div className="vg-knob" data-changed={changed || undefined} data-testid={`vg-knob-${path}`}>
      <div className="vg-knob-l" title={`Setting: ${path}`}>{label ?? doc?.label ?? path}</div>
      <div className="vg-knob-c">
        <div className="vg-knob-in">{children}</div>
        {problem ? <p className="vg-err" role="alert" data-testid={`vg-bad-${path}`}>{problem}</p> : null}
        {doc?.doc ? <p className="vg-doc">{doc.doc}</p> : null}
      </div>
    </div>
  );
}

function num(v: string): number | null {
  if (v.trim() === "") return null;
  const n = Number(v);
  return Number.isFinite(n) ? n : null;
}

function NumberIn({ path, ctx, nullable, unit, testId }: { path: string; ctx: Ctx; nullable?: boolean; unit?: string; testId?: string }) {
  const doc = knobDoc(ctx.reg, path);
  const v = getIn(ctx.edited, path);
  return (
    <>
      <input className="input" type="number" disabled={!ctx.canEdit} data-testid={testId ?? `vg-in-${path}`}
             aria-invalid={knobProblem(ctx.reg, path, v) ? true : undefined}
             min={doc?.lo} max={doc?.hi} step={doc?.step ?? "any"} value={v === null || v === undefined ? "" : String(v)}
             placeholder={nullable ? "none" : undefined} aria-label={doc?.label ?? path}
             onChange={(e) => { const n = num(e.target.value); if (n !== null || nullable) ctx.set(path, n); }} />
      {unit ?? doc?.unit ? <span className="vg-sub">{unit ?? doc?.unit}</span> : null}
    </>
  );
}

/** A comma-separated list knob: the text stays as typed (a trailing comma included) and is
 *  stored as the list it names; a change from elsewhere (reset, reload) replaces the text. */
function ListIn({ path, ctx, placeholder, testId }: { path: string; ctx: Ctx; placeholder: string; testId: string }) {
  const list = ((getIn(ctx.edited, path) ?? []) as string[]).join(", ");
  const [text, setText] = useState(list);
  const parse = (t: string) => t.split(",").map((x) => x.trim()).filter(Boolean);
  useEffect(() => { setText((cur) => (parse(cur).join(", ") === list ? cur : list)); }, [list]);
  return (
    <input className="input vg-mono" style={{ maxWidth: 420 }} disabled={!ctx.canEdit} data-testid={testId}
           value={text} placeholder={placeholder} aria-label={knobDoc(ctx.reg, path)?.label ?? path}
           onChange={(e) => { setText(e.target.value); ctx.set(path, parse(e.target.value)); }} />
  );
}

function Toggle({ path, ctx, on, off }: { path: string; ctx: Ctx; on: string; off: string }) {
  const v = Boolean(getIn(ctx.edited, path));
  return (
    <div className="vg-chips" role="radiogroup" aria-label={knobDoc(ctx.reg, path)?.label ?? path}>
      <Chip on={v} disabled={!ctx.canEdit} testId={`vg-in-${path}-on`} onClick={() => ctx.set(path, true)}>{on}</Chip>
      <Chip on={!v} disabled={!ctx.canEdit} testId={`vg-in-${path}-off`} onClick={() => ctx.set(path, false)}>{off}</Chip>
    </div>
  );
}

// ── detection ────────────────────────────────────────────────────────────────────────────────

/** Kinds whose detector carries this parameter (to set one value everywhere). */
function kindsWith(ctx: Ctx, detector: string, field: string): string[] {
  return KINDS.filter((k) => getIn(ctx.edited, `detectors.${k}.${detector}.params.${field}`) !== undefined);
}

function DetectionCard(ctx: Ctx) {
  const sens = Number(getIn(ctx.edited, "sensitivity") ?? 4);
  const ens = String(getIn(ctx.edited, "ensemble") ?? "primary+1");
  const ensDoc = knobDoc(ctx.reg, "ensemble");
  const weekKinds = kindsWith(ctx, "baseline_how", "weeks");
  const weeks = weekKinds.length ? Number(getIn(ctx.edited, `detectors.${weekKinds[0]}.baseline_how.params.weeks`)) : 4;
  const mixedWeeks = new Set(weekKinds.map((k) => getIn(ctx.edited, `detectors.${k}.baseline_how.params.weeks`))).size > 1;
  const peerOn = KINDS.filter((k) => getIn(ctx.edited, `detectors.${k}.peers.enabled`) === true);
  const peerKinds = kindsWith(ctx, "peers", "z");
  const peerZ = peerKinds.length ? Number(getIn(ctx.edited, `detectors.${peerKinds[0]}.peers.params.z`)) : 4;
  const weeksDoc = knobDoc(ctx.reg, "baseline_weeks");
  const togglePeers = (kind: string) => {
    if (!enabledOf(ctx, kind).filter((d) => d !== "peers").length && peerOn.includes(kind)) {
      showToast("error", "At least one detector must run for each signal kind.");
      return;
    }
    ctx.set(`detectors.${kind}.peers.enabled`, !peerOn.includes(kind));
  };
  return (
    <Card title={<><SlidersHorizontal size={15} aria-hidden /> Detection</>} sub="how readily something is called an anomaly" testId="vg-set-detection">
      <Knob path="sensitivity" ctx={ctx}>
        <input type="range" min={0.1} max={10} step={0.1} value={sens} disabled={!ctx.canEdit} data-testid="vg-in-sensitivity"
               aria-label="Sensitivity" onChange={(e) => ctx.set("sensitivity", Number(e.target.value))} />
        <b className="vg-mono" data-testid="vg-sensitivity-value">{sens.toFixed(1)}</b>
        <span className="vg-sub">{sens > 4 ? "more findings" : sens < 4 ? "fewer findings" : "the default"} · thresholds ×{Math.sqrt(4 / sens).toFixed(2)}</span>
      </Knob>
      <Knob path="noise.profile" ctx={ctx} label={knobDoc(ctx.reg, "noise.profile")?.label ?? "Noise profile"}>
        <div className="vg-col" style={{ gap: 6 }}>
          <div className="vg-chips" data-testid="vg-in-noise">
            {NOISE_PROFILES.map((p) => (
              <Chip key={p.key} on={String(getIn(ctx.edited, "noise.profile") ?? "balanced") === p.key} disabled={!ctx.canEdit}
                    testId={`vg-in-noise-${p.key}`} title={p.rule} onClick={() => ctx.set("noise.profile", p.key)}>{p.name} · {p.rule}</Chip>
            ))}
          </div>
          <span className="vg-sub" data-testid="vg-noise-words">
            {NOISE_PROFILES.find((p) => p.key === String(getIn(ctx.edited, "noise.profile") ?? "balanced"))?.words}
            {" "}Every detector needs a sustained deviation; a single-bucket spike is shown as a spike, never as an incident.</span>
        </div>
      </Knob>
      <Knob path="fdr_q" ctx={ctx}><NumberIn path="fdr_q" ctx={ctx} /></Knob>
      <Knob path="ensemble" ctx={ctx}>
        <div className="vg-col" style={{ gap: 6 }}>
          <div className="vg-chips">
            {(ctx.reg?.ensembles ?? ["primary+1", "any", "majority"]).map((e) => (
              <Chip key={e} on={ens === e} disabled={!ctx.canEdit} testId={`vg-in-ensemble-${e}`} title={ensDoc?.options?.[e]}
                    onClick={() => ctx.set("ensemble", e)}>{e}</Chip>
            ))}
          </div>
          {ensDoc?.options?.[ens] ? <span className="vg-sub">{ensDoc.options[ens]}</span> : null}
        </div>
      </Knob>
      <Knob path="hard_rules" ctx={ctx}><Toggle path="hard_rules" ctx={ctx} on="On" off="Off" /></Knob>
      <Knob path="timezone" ctx={ctx}>
        <input className="input vg-mono" list="vg-set-tz" disabled={!ctx.canEdit} data-testid="vg-in-timezone" aria-label="Default timezone"
               value={String(getIn(ctx.edited, "timezone") ?? "UTC")} onChange={(e) => ctx.set("timezone", e.target.value.trim() || "UTC")} />
        <datalist id="vg-set-tz">{TZ_NAMES.map((z) => <option key={z} value={z} />)}</datalist>
      </Knob>
      <div className="vg-knob" data-testid="vg-knob-baseline_weeks">
        <div className="vg-knob-l">{weeksDoc?.label ?? "Baseline weeks"}<small>detectors.*.baseline_how.params.weeks</small></div>
        <div className="vg-knob-c">
          <div className="vg-knob-in">
            <input className="input" type="number" min={1} max={8} step={1} value={weeks} disabled={!ctx.canEdit || !weekKinds.length}
                   data-testid="vg-in-baseline-weeks" aria-label="Baseline weeks"
                   onChange={(e) => { const n = num(e.target.value); if (n !== null) for (const k of weekKinds) ctx.set(`detectors.${k}.baseline_how.params.weeks`, n); }} />
            <span className="vg-sub">weeks · for {weekKinds.length} signal kind{weekKinds.length === 1 ? "" : "s"}{mixedWeeks ? " (they differ: this sets all)" : ""}</span>
          </div>
          {weeksDoc?.doc ? <p className="vg-doc">{weeksDoc.doc}</p> : null}
        </div>
      </div>
      <div className="vg-knob" data-testid="vg-knob-peers">
        <div className="vg-knob-l">{knobDoc(ctx.reg, "peers")?.label ?? "Peer comparison"}<small>detectors.*.peers.enabled</small></div>
        <div className="vg-knob-c">
          <div className="vg-knob-in">
            <div className="vg-chips">
              {KINDS.map((k) => (
                <Chip key={k} on={peerOn.includes(k)} disabled={!ctx.canEdit} testId={`vg-in-peers-${k}`}
                      title={ctx.reg?.kinds[k]} onClick={() => togglePeers(k)}>{k}</Chip>
              ))}
            </div>
          </div>
          <div className="vg-knob-in">
            <span className="vg-sub">Outlier at</span>
            <input className="input" type="number" min={1} max={20} step={0.5} value={peerZ} disabled={!ctx.canEdit || !peerKinds.length}
                   data-testid="vg-in-peers-z" aria-label="Peer outlier z"
                   onChange={(e) => { const n = num(e.target.value); if (n !== null) for (const k of peerKinds) ctx.set(`detectors.${k}.peers.params.z`, n); }} />
            <span className="vg-sub">robust z from the group's median</span>
          </div>
          <p className="vg-doc">{knobDoc(ctx.reg, "peers")?.doc}</p>
        </div>
      </div>
    </Card>
  );
}

// ── detectors per kind ───────────────────────────────────────────────────────────────────────

/** The detectors that run for a kind (stored as {detector: {enabled, params}}). */
function enabledOf(ctx: Ctx, kind: string): string[] {
  const dets = (getIn(ctx.edited, `detectors.${kind}`) ?? {}) as Record<string, { enabled?: boolean }>;
  return Object.entries(dets).filter(([, c]) => c?.enabled).map(([d]) => d);
}

function DetectorsCard(ctx: Ctx) {
  const [kind, setKind] = useState("availability");
  const dets = (getIn(ctx.edited, `detectors.${kind}`) ?? {}) as Record<string, { enabled?: boolean; params?: Record<string, unknown> }>;
  const on = enabledOf(ctx, kind);
  const primary = ctx.reg?.kind_primary[kind];
  // Running detectors first, then the rest, each in the registry's order.
  const order = Object.keys(ctx.reg?.detectors ?? {});
  const names = Object.keys(dets).sort((a, b) => (Number(on.includes(b)) - Number(on.includes(a)))
    || (order.indexOf(a) - order.indexOf(b)));
  const toggle = (d: string) => {
    const now = on.includes(d);
    if (now && on.length === 1) { showToast("error", "At least one detector must run for each signal kind."); return; }
    ctx.set(`detectors.${kind}.${d}.enabled`, !now);
  };
  return (
    <Card title={<><Stack size={15} aria-hidden /> Detectors per signal kind</>} sub="which statistics run, and their thresholds" testId="vg-set-detectors">
      <div className="vg-chips" role="tablist" aria-label="Signal kind">
        {KINDS.map((k) => (
          <Chip key={k} on={kind === k} testId={`vg-kind-${k}`} title={ctx.reg?.kinds[k]} onClick={() => setKind(k)}>
            {k} <span className="vg-s">{enabledOf(ctx, k).length}</span>
          </Chip>
        ))}
      </div>
      {ctx.reg?.kinds[kind] ? <p className="vg-note">{ctx.reg.kinds[kind]}</p> : null}
      <div className="vg-col" style={{ gap: 8 }}>
        {names.map((d) => {
          const running = on.includes(d);
          const ps = dets[d]?.params ?? {};
          return (
            <div key={d} className="vg-det" data-on={running} data-testid={`vg-det-${kind}-${d}`}>
              <div className="vg-det-h">
                <label className="check-row" title={running ? "Turn this detector off for this kind" : "Run this detector for this kind"}>
                  <input type="checkbox" checked={running} disabled={!ctx.canEdit} onChange={() => toggle(d)} data-testid={`vg-det-on-${kind}-${d}`} />
                  <b className="vg-mono">{d}</b>
                </label>
                {primary === d ? <span className="vg-tag" title="The kind's main detector: with 'primary+1' it must vote">primary</span> : null}
                <span className="vg-sub">{ctx.reg?.detectors[d]?.doc}</span>
              </div>
              {running && Object.keys(ps).length ? (
                <div className="vg-params">
                  {Object.entries(ps).map(([p, v]) => {
                    const doc = paramDoc(ctx.reg, d, p);
                    const path = `detectors.${kind}.${d}.params.${p}`;
                    const bad = knobProblem(ctx.reg, path, v);
                    return (
                      <label key={p} className="vg-param" title={doc?.doc} data-testid={`vg-param-${kind}-${d}-${p}`}>
                        <span><b className="vg-mono">{p}</b>{doc?.unit ? <span className="vg-s"> · {doc.unit}</span> : null}</span>
                        <input className="input" disabled={!ctx.canEdit} type="number" step={doc?.integer ? 1 : "any"}
                               min={doc?.lo} max={doc?.hi} value={v === null || v === undefined ? "" : String(v)} aria-invalid={bad ? true : undefined}
                               onChange={(e) => { const n = num(e.target.value); if (n !== null) ctx.set(path, n); }} />
                        {bad ? <small className="vg-err" role="alert" data-testid={`vg-bad-${path}`}>{bad}</small> : doc?.doc ? <small>{doc.doc}</small> : null}
                      </label>
                    );
                  })}
                </div>
              ) : null}
            </div>
          );
        })}
      </div>
    </Card>
  );
}

// ── tiers ────────────────────────────────────────────────────────────────────────────────────

function TiersCard(ctx: Ctx) {
  const doc = knobDoc(ctx.reg, "tiers");
  return (
    <Card title={<><Gauge size={15} aria-hidden /> Priority overrides</>} sub={doc?.doc} testId="vg-set-tiers">
      <div className="vg-table-wrap">
        <table className="vg-table">
          <thead><tr><th>Priority</th><th title={knobDoc(ctx.reg, "tiers.sensitivity")?.doc}>Sensitivity</th><th title={knobDoc(ctx.reg, "tiers.min_dur_s")?.doc}>Minimum duration (s)</th></tr></thead>
          <tbody>
            {TIER_WORDS.map((w, t) => {
              const s = getIn(ctx.edited, `tiers.${t}.sensitivity`);
              const d = getIn(ctx.edited, `tiers.${t}.min_dur_s`);
              return (
                <tr key={w} data-testid={`vg-tier-${t}`}>
                  <td>{t} {w}</td>
                  <td><input className="input" type="number" min={0.1} max={10} step={0.1} style={{ maxWidth: 110 }} disabled={!ctx.canEdit}
                             value={s === undefined || s === null ? "" : String(s)} placeholder="org" aria-label={`Priority ${t} sensitivity`}
                             onChange={(e) => ctx.set(`tiers.${t}.sensitivity`, num(e.target.value) ?? undefined)} /></td>
                  <td><input className="input vg-mono" type="number" min={0} max={86400} step={60} style={{ maxWidth: 110 }} disabled={!ctx.canEdit}
                             value={d === undefined || d === null ? "" : String(d)} placeholder="900" aria-label={`Priority ${t} minimum duration in seconds`}
                             onChange={(e) => ctx.set(`tiers.${t}.min_dur_s`, num(e.target.value) ?? undefined)} />
                      {typeof d === "number" ? <span className="vg-s"> {Math.round(d / 60)} min</span> : null}</td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      <p className="vg-note">{knobDoc(ctx.reg, "tiers.min_dur_s")?.doc}</p>
    </Card>
  );
}

// ── health ───────────────────────────────────────────────────────────────────────────────────

const WEIGHTS = ["availability", "latency", "errors", "saturation", "anomaly"];
const CUTOFFS = ["healthy", "watch", "at_risk"];

function HealthCard(ctx: Ctx) {
  const weights = WEIGHTS.map((k) => Number(getIn(ctx.edited, `health.weights.${k}`) ?? 0));
  const total = weights.reduce((a, b) => a + b, 0);
  const max = Math.max(...weights, 0.0001);
  return (
    <Card title={<><Heartbeat size={15} aria-hidden /> Health model</>} sub="the standard model every task starts from" testId="vg-set-health">
      <p className="vg-note">{knobDoc(ctx.reg, "health.weights")?.doc} {Math.abs(total - 1) > 0.001 ? <b>They add up to {total.toFixed(2)}: scores are weighted by share.</b> : null}</p>
      <div className="vg-col" style={{ gap: 0 }}>
        {WEIGHTS.map((k, i) => (
          <Knob key={k} path={`health.weights.${k}`} ctx={ctx}>
            <NumberIn path={`health.weights.${k}`} ctx={ctx} />
            <span className="vg-weights" style={{ gridTemplateColumns: "1fr", flex: "1 1 160px", maxWidth: 260 }} aria-hidden>
              <span className="vg-w" style={{ width: `${(weights[i] / max) * 100}%` }} />
            </span>
          </Knob>
        ))}
      </div>
      <p className="vg-note">{knobDoc(ctx.reg, "health.grades")?.doc}</p>
      {CUTOFFS.map((k) => <Knob key={k} path={`health.grades.${k}`} ctx={ctx}><NumberIn path={`health.grades.${k}`} ctx={ctx} /></Knob>)}
      <Knob path="health.availability_cap" ctx={ctx}><NumberIn path="health.availability_cap" ctx={ctx} /></Knob>
      {["availability_target", "error_slo", "latency_share_target", "min_coverage", "gap_min_s"].map((k) => (
        <Knob key={k} path={`health.${k}`} ctx={ctx}><NumberIn path={`health.${k}`} ctx={ctx} /></Knob>
      ))}
    </Card>
  );
}

// ── models (validator, root cause) ───────────────────────────────────────────────────────────

function EngineModel({ prefix, ctx, engines }: { prefix: "validator" | "root_cause"; ctx: Ctx; engines: EngineOption[] }) {
  const engine = (getIn(ctx.edited, `${prefix}.engine`) as string | null) ?? "";
  const model = (getIn(ctx.edited, `${prefix}.model`) as string | null) ?? "";
  const listed = engines.find((e) => e.engine === engine);
  const listId = `vg-models-${prefix}`;
  const unknownModel = Boolean(model && listed?.listed && !listed.models.some((m) => m.toLowerCase() === model.toLowerCase()));
  return (
    <>
      <Knob path={`${prefix}.engine`} ctx={ctx}>
        <PickSelect value={engine} disabled={!ctx.canEdit} testId={`vg-in-${prefix}-engine`}
                    label={knobDoc(ctx.reg, `${prefix}.engine`)?.label ?? "Engine"} tip={listed?.description}
                    onChange={(v) => { ctx.set(`${prefix}.engine`, v); ctx.set(`${prefix}.model`, ""); }}
                    choices={[
                      ...engines.map((e) => ({ value: e.engine, label: `${e.label}${e.working ? "" : " (not set up here)"}`, tip: e.description })),
                      ...(engine && !listed ? [{ value: engine, label: `${engine} (not on this install)` }] : []),
                    ]} />
      </Knob>
      <Knob path={`${prefix}.model`} ctx={ctx}>
        <input className="input vg-mono" list={listId} value={model} disabled={!ctx.canEdit}
               placeholder="the engine's default" data-testid={`vg-in-${prefix}-model`}
               aria-label={knobDoc(ctx.reg, `${prefix}.model`)?.label}
               onChange={(e) => ctx.set(`${prefix}.model`, e.target.value.trim())} />
        <datalist id={listId}>{(listed?.models ?? []).map((m) => <option key={m} value={m} />)}</datalist>
        <span className={unknownModel ? "vg-err" : "vg-sub"}>
          {unknownModel ? `${listed?.label} does not list ${model}` : listed?.listed ? `${listed.models.length} listed by ${listed.label}`
            : listed ? "this engine cannot list its models here: the name is checked when the agent runs" : ""}
        </span>
      </Knob>
    </>
  );
}

function ModelsCard(ctx: Ctx & { engines: EngineOption[]; enginesError: string | null }) {
  return (
    <Card title={<><Robot size={15} aria-hidden /> Validation and root cause</>}
          sub="each set apart from BOSS's global routing (for example Codex for root cause)" testId="vg-set-models">
      {ctx.enginesError ? <p className="vg-note">The list of engines did not load ({ctx.enginesError}); you can still type a model.</p> : null}
      <h4 className="vg-eyebrow" style={{ margin: "6px 0 0" }}>Validator</h4>
      <EngineModel prefix="validator" ctx={ctx} engines={ctx.engines} />
      <Knob path="validator.adjudicate" ctx={ctx}><Toggle path="validator.adjudicate" ctx={ctx} on="Agent decides" off="Mark inconclusive" /></Knob>
      <Knob path="validator.budget_usd" ctx={ctx}><NumberIn path="validator.budget_usd" ctx={ctx} /></Knob>
      <h4 className="vg-eyebrow" style={{ margin: "10px 0 0" }}>Root cause</h4>
      <EngineModel prefix="root_cause" ctx={ctx} engines={ctx.engines} />
      <Knob path="root_cause.weekly_analysis" ctx={ctx}><Toggle path="root_cause.weekly_analysis" ctx={ctx} on="Model review" off="Metrics only" /></Knob>
      <Knob path="root_cause.analyze_previews" ctx={ctx}><Toggle path="root_cause.analyze_previews" ctx={ctx} on="Analyze previews" off="Metrics only" /></Knob>
      <Knob path="root_cause.auto_severity" ctx={ctx}><NumberIn path="root_cause.auto_severity" ctx={ctx} /></Knob>
      <Knob path="root_cause.max_per_run" ctx={ctx}><NumberIn path="root_cause.max_per_run" ctx={ctx} /></Knob>
      <Knob path="root_cause.budget_usd" ctx={ctx}><NumberIn path="root_cause.budget_usd" ctx={ctx} nullable /></Knob>
    </Card>
  );
}

// ── grouping, sources, per-series tuning ─────────────────────────────────────────────────────

function GroupingCard(ctx: Ctx) {
  const series = (getIn(ctx.edited, "series_overrides") ?? []) as unknown[];
  return (
    <Card title={<><Stack size={15} aria-hidden /> Problems and sources</>} sub="how findings become problems, and where metrics may come from" testId="vg-set-grouping">
      {["group.tau_s", "group.ongoing_gap_s", "group.match_jaccard"].map((k) => (
        <Knob key={k} path={k} ctx={ctx}><NumberIn path={k} ctx={ctx} /></Knob>
      ))}
      <Knob path="sources.allowed_hosts" ctx={ctx}>
        <ListIn path="sources.allowed_hosts" ctx={ctx} testId="vg-in-allowed-hosts" placeholder="prometheus.example.com, *.grafana.example.com" />
      </Knob>
      <Knob path="series_overrides" ctx={ctx}>
        <span className="vg-sub" data-testid="vg-series-overrides">{series.length ? `${series.length} series tuned` : "none yet"}</span>
      </Knob>
    </Card>
  );
}

// ── customer impact and holidays (S5) ────────────────────────────────────────────────────────

function ImpactCard(ctx: Ctx) {
  return (
    <Card title={<><Ticket size={15} aria-hidden /> Customer impact</>} sub="which tickets count as a problem's impact, and the days traffic is expected to drop" testId="vg-set-impact">
      {["impact.follow_s", "impact.min_score", "impact.spike_factor", "impact.max_tickets"].map((k) => (
        <Knob key={k} path={k} ctx={ctx}><NumberIn path={k} ctx={ctx} /></Knob>
      ))}
      <Knob path="impact.embedding_similarity" ctx={ctx}><Toggle path="impact.embedding_similarity" ctx={ctx} on="On" off="Off" /></Knob>
      <Knob path="holidays" ctx={ctx}>
        <ListIn path="holidays" ctx={ctx} testId="vg-in-holidays" placeholder="2026-12-25, 2027-01-01" />
      </Knob>
    </Card>
  );
}

// ── data, retention, parallelism ─────────────────────────────────────────────────────────────

/** What to do when the store check fails: where run data lives, and where it is configured. */
const STORE_NEXT = "Check that the volume holding BOSS_VIGIL_ROOT is mounted and writable (the local store), or, with "
  + "BOSS_VIGIL_STORE=s3, that S3_BUCKET, its region and the API's credentials can write under BOSS_VIGIL_S3_PREFIX; "
  + "then press Check the store again.";

/** Agent runs at once, per engine (parallelism.agent_slots): empty means the default (1 for a CLI
 *  engine signed in as one account, 4 for an API engine). */
function AgentSlots({ ctx, engines }: { ctx: Ctx; engines: EngineOption[] }) {
  const slots = ((getIn(ctx.edited, "parallelism.agent_slots") ?? {}) as Record<string, number>);
  const set = (engine: string, raw: string) => {
    const next = { ...slots };
    const n = num(raw);
    if (n === null) delete next[engine]; else next[engine] = n;
    ctx.set("parallelism.agent_slots", next);
  };
  if (!engines.length) return <span className="vg-sub">The engines list did not load.</span>;
  return (
    <div className="vg-params" data-testid="vg-agent-slots">
      {engines.map((e) => {
        const path = `parallelism.agent_slots.${e.engine}`;
        const bad = knobProblem(ctx.reg, path, slots[e.engine]);
        return (
          <label key={e.engine} className="vg-param" data-testid={`vg-agent-slots-${e.engine}`}>
            <span><b className="vg-mono">{e.engine}</b><span className="vg-s"> · {e.cli ? "one signed-in account" : "API"}</span></span>
            <input className="input" type="number" min={1} max={16} step={1} disabled={!ctx.canEdit}
                   value={slots[e.engine] === undefined ? "" : String(slots[e.engine])} placeholder={`${e.cli ? 1 : 4} (default)`}
                   aria-label={`${e.engine}: agent runs at once`} aria-invalid={bad ? true : undefined}
                   onChange={(ev) => set(e.engine, ev.target.value)} />
            {bad ? <small className="vg-err" role="alert">{bad}</small> : null}
          </label>
        );
      })}
    </div>
  );
}

function DataCard(ctx: Ctx & { engines?: EngineOption[] }) {
  const [health, setHealth] = useState<null | { ok: boolean; error?: string; backend?: string; [k: string]: unknown }>(null);
  const [checking, setChecking] = useState(false);
  const check = async () => {
    setChecking(true);
    try {
      const r = await fetch(storeHealthUrl(), { cache: "no-store" });
      const body = await r.json().catch(() => ({}));
      const detail = (body as { detail?: unknown }).detail;
      setHealth(r.ok ? body : { ok: false, error: typeof detail === "string" ? detail : `the API answered ${r.status}` });
    } catch (e) {
      setHealth({ ok: false, error: reasonOf(e) || "the console could not reach the API" });
    }
    setChecking(false);
  };
  return (
    <Card title={<><Database size={15} aria-hidden /> Data, retention and parallel runs</>}
          sub="run data lives in files on the Vigil store, never in the database" testId="vg-set-data"
          actions={<Btn icon={Database} permission="vigil:manage" busy={checking} testId="vg-store-check"
                        title="Write, read back and delete a probe file on the Vigil store" onClick={check}>Check the store</Btn>}>
      {health ? (
        <p className={health.ok ? "vg-note" : "vg-err"} data-testid="vg-store-health" role={health.ok ? undefined : "alert"}>
          {health.ok ? <>The store answered: write, read back and delete all worked{health.backend ? ` (${String(health.backend)})` : ""}.</>
            : couldNot("check the Vigil store (write, read back and delete a probe file)", health.error,
                       STORE_NEXT)}
        </p>
      ) : null}
      <Knob path="retention.default_days" ctx={ctx}><NumberIn path="retention.default_days" ctx={ctx} /></Knob>
      <Knob path="retention.ceiling_days" ctx={ctx}><NumberIn path="retention.ceiling_days" ctx={ctx} /></Knob>
      <Knob path="parallelism.cap" ctx={ctx}><NumberIn path="parallelism.cap" ctx={ctx} /></Knob>
      <Knob path="parallelism.cpu_reserve" ctx={ctx}><NumberIn path="parallelism.cpu_reserve" ctx={ctx} /></Knob>
      <Knob path="parallelism.agent_slots" ctx={ctx}><AgentSlots ctx={ctx} engines={ctx.engines ?? []} /></Knob>
      <p className="vg-note">Encryption at rest (a per-task key in the vault or your KMS) is planned (P2).</p>
    </Card>
  );
}

// ── history ──────────────────────────────────────────────────────────────────────────────────

function HistoryCard({ onRestore }: { onRestore: (settings: SettingsObject) => void }) {
  const viewer = useIdentity().me?.principal_id ?? null;
  const h = useVigilRead<SettingsHistory>(settingsHistoryUrl(20), 300_000);
  return (
    <Card title={<><ClockCounterClockwise size={15} aria-hidden /> History</>} sub="newest first; restoring fills the form, Save keeps it" testId="vg-settings-history-card">
      <ReadError error={h.error} onRetry={h.refresh} what="Settings history" />
      {!h.data?.history.length ? <p className="vg-note">{h.loading ? "Loading…" : "Never saved: every knob is at the shipped default."}</p> : (
        <div className="vg-table-wrap">
          <table className="vg-table">
            <thead><tr><th>Version</th><th>Saved by</th><th>When</th><th>Changed from defaults</th><th /></tr></thead>
            <tbody>
              {h.data.history.map((v) => (
                <tr key={v.version} data-testid={`vg-settings-v${v.version}`}>
                  <td className="vg-mono">v{v.version}</td>
                  <td>{actorWords(v.updated_by, null, viewer)}</td>
                  <td className="vg-mono">{v.updated_at?.replace("T", " ").slice(0, 16) ?? "—"}</td>
                  <td>{countLeaves(v.settings)} knob{countLeaves(v.settings) === 1 ? "" : "s"}</td>
                  <td><Btn icon={ArrowCounterClockwise} testId={`vg-settings-restore-${v.version}`} onClick={() => onRestore(v.settings)}>Restore</Btn></td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </Card>
  );
}
