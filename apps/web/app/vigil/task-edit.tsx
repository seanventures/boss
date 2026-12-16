"use client";

/**
 * EDIT A TASK (BOSSAPP-1688): name, regions (groups and single regions), the signal set, the
 * schedule, the noise profile, outputs and root cause, on top of the task's current definition
 * (everything this sheet does not show is kept as it is). Save goes through the validated task API
 * (PUT /v1/vigil/tasks/{id} with the version it was opened at), which makes a new version; the
 * old one stays restorable under Versions.
 */
import React, { useState } from "react";
import { Check, X } from "@phosphor-icons/react";

import { Sheet } from "../infra/kit";
import {
  NOISE_PROFILES, groupsUrl, pickableSources, regionsUrl, signalSetsUrl, sourcesUrl, taskUrl,
  type SignalSet, type TaskDefinition, type TaskSchedule, type VigilGroup, type VigilRegion, type VigilSource, type VigilTask,
} from "../../lib/vigil";
import { Btn, Chip, useVigilRead } from "./kit";
import { vgWrite } from "./write";

const DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
type Cadence = "weekly" | "daily" | "none" | "custom";

type RootCause = { auto_severity?: number; max_per_run?: number; budget_usd?: number; weekly_analysis?: boolean };

/** The definition the sheet saves: the task's own, with only the edited fields changed. */
export function editedDefinition(d: TaskDefinition, e: {
  name: string; groups: string[]; include: string[]; all: boolean; setId: string; sourceId?: string; cadence: Cadence; weekday: number; hour: number;
  timezone: string; noise: string | null; confluence: { space: string; title: string } | null; rootCause: RootCause;
}): TaskDefinition {
  const settings = { ...(d.settings ?? {}) } as Record<string, unknown>;
  if (e.noise) settings.noise = { ...((settings.noise as Record<string, unknown>) ?? {}), profile: e.noise };
  else delete settings.noise;
  const rc = Object.fromEntries(Object.entries(e.rootCause).filter(([, v]) => v !== undefined && !(typeof v === "number" && Number.isNaN(v))));
  if (Object.keys(rc).length) settings.root_cause = { ...((settings.root_cause as Record<string, unknown>) ?? {}), ...rc };
  const schedule: TaskSchedule | null = e.cadence === "custom" ? (d.schedule ?? null) : e.cadence === "none" ? null
    : { cadence: e.cadence, minute: 0, hour: e.hour, ...(e.cadence === "weekly" ? { weekday: e.weekday } : {}), timezone: e.timezone || "UTC" };
  const conf = e.confluence && e.confluence.space.trim() ? { space: e.confluence.space.trim(), ...(e.confluence.title.trim() ? { title: e.confluence.title.trim() } : {}) } : null;
  return {
    ...d, name: e.name.trim(), signal_set_id: e.setId, ...(e.sourceId ? { source_id: e.sourceId } : {}),
    region_selector: e.all ? { all: true, ...(d.region_selector?.exclude?.length ? { exclude: d.region_selector.exclude } : {}) }
      : { ...(e.groups.length ? { groups: e.groups } : {}), ...(e.include.length ? { include: e.include } : {}) },
    schedule, settings,
    outputs: { internal: true, confluence: conf },
    // Publishing to Confluence always waits for a person; the internal report never does.
    approval: { publish: conf ? "person" : (d.approval?.publish ?? "auto") },
  };
}

export function EditTask({ task, onClose, onSaved }: { task: VigilTask; onClose: () => void; onSaved: () => void }) {
  const d = (task.definition ?? {}) as TaskDefinition;
  const groups = useVigilRead<{ groups: VigilGroup[] }>(groupsUrl(), 300_000);
  const regions = useVigilRead<{ regions: VigilRegion[] }>(regionsUrl(), 300_000);
  const sets = useVigilRead<{ signal_sets: SignalSet[] }>(signalSetsUrl(), 300_000);
  const sources = useVigilRead<{ sources: VigilSource[] }>(sourcesUrl(), 300_000);
  const [sourceId, setSourceId] = useState(d.source_id ?? "");
  const sch = d.schedule ?? null;
  const rc0 = ((d.settings ?? {}) as { root_cause?: RootCause }).root_cause ?? {};
  const noise0 = (((d.settings ?? {}) as { noise?: { profile?: string } }).noise?.profile) ?? null;
  const [name, setName] = useState(d.name ?? task.name);
  const [all, setAll] = useState(Boolean(d.region_selector?.all));
  const [pickedGroups, setGroups] = useState<string[]>(d.region_selector?.groups ?? []);
  const [include, setInclude] = useState<string[]>(d.region_selector?.include ?? []);
  const [setId, setSetId] = useState(d.signal_set_id ?? "");
  const [cadence, setCadence] = useState<Cadence>(!sch ? "none" : sch.cron ? "custom" : sch.cadence === "daily" ? "daily" : "weekly");
  const [weekday, setWeekday] = useState(Number(sch?.weekday ?? 0));
  const [hour, setHour] = useState(Number(sch?.hour ?? 6));
  const [timezone, setTimezone] = useState(sch?.timezone ?? "UTC");
  const [noise, setNoise] = useState<string | null>(noise0);
  const [confOn, setConfOn] = useState(Boolean(d.outputs?.confluence));
  const [space, setSpace] = useState(d.outputs?.confluence?.space ?? "");
  const [title, setTitle] = useState(d.outputs?.confluence?.title ?? "");
  const [rc, setRc] = useState<RootCause>(rc0);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const toggle = (list: string[], v: string) => (list.includes(v) ? list.filter((x) => x !== v) : [...list, v]);
  const noRegions = !all && !pickedGroups.length && !include.length;
  const save = async () => {
    setBusy(true); setError(null);
    const definition = editedDefinition(d, { name, groups: pickedGroups, include, all, setId, sourceId, cadence, weekday, hour, timezone, noise,
                                             confluence: confOn ? { space, title } : null, rootCause: rc });
    const got = await vgWrite(taskUrl(task.id), { definition, expected_version: task.version }, `Save ${name.trim()}`, "PUT",
                              { done: `Saved as version ${task.version + 1}`, ownError: true });
    setBusy(false);
    if (got.ok) onSaved(); else setError(got.error);
  };
  const num = (v: string) => (v.trim() === "" ? undefined : Number(v));
  return (
    <Sheet title={`Edit ${task.name}`} testId="vg-task-edit" onClose={onClose} wide>
      <div className="vg-col" style={{ gap: 12 }}>
        <p className="vg-note">Saving makes version {task.version + 1}; version {task.version} stays under Versions, restorable.</p>
        <label className="field"><span>Name</span>
          <input className="input" value={name} data-testid="vg-edit-name" onChange={(e) => setName(e.target.value)} /></label>
        <div className="field"><span>Regions</span>
          <div className="vg-chips" data-testid="vg-edit-groups">
            <Chip on={all} testId="vg-edit-all" onClick={() => setAll(!all)}>All active</Chip>
            {(groups.data?.groups ?? []).map((g) => (
              <Chip key={g.name} on={!all && pickedGroups.includes(g.name)} disabled={all} testId={`vg-edit-group-${g.name}`}
                    onClick={() => setGroups(toggle(pickedGroups, g.name))}>{g.name}</Chip>))}
          </div>
          <details><summary className="vg-sub">Single regions ({include.length})</summary>
            <div className="vg-chips" data-testid="vg-edit-regions" style={{ maxHeight: 160, overflow: "auto" }}>
              {(regions.data?.regions ?? []).filter((r) => r.status !== "retired").map((r) => (
                <Chip key={r.key} on={include.includes(r.key)} disabled={all} testId={`vg-edit-region-${r.key}`}
                      onClick={() => setInclude(toggle(include, r.key))}>{r.key}</Chip>))}
            </div>
          </details>
          {noRegions ? <span className="vg-err">Pick all, a group, or a region.</span> : null}
        </div>
        <div className="field"><span>Metric source</span>
          <div className="vg-chips" data-testid="vg-edit-sources">
            {pickableSources(sources.data?.sources, d.source_id ?? null).map((x) => (
              <Chip key={x.id} on={sourceId === x.id} testId={`vg-edit-source-${x.id}`}
                    title={x.archived ? "Archived: this task keeps it, but no other task can pick it" : undefined}
                    onClick={() => setSourceId(x.id)}>{x.name}{x.archived ? " · archived" : ""}</Chip>))}
          </div>
        </div>
        <div className="field"><span>Signal set</span>
          <div className="vg-chips" data-testid="vg-edit-sets">
            {(sets.data?.signal_sets ?? []).map((x) => (
              <Chip key={x.id} on={setId === x.id} testId={`vg-edit-set-${x.id}`} onClick={() => setSetId(x.id)}>{x.name} · {x.signal_count}</Chip>))}
          </div>
        </div>
        <div className="field"><span>Schedule</span>
          <div className="vg-chips" data-testid="vg-edit-cadence">
            {sch?.cron ? <Chip on={cadence === "custom"} testId="vg-edit-cadence-custom" title={`cron ${sch.cron}`} onClick={() => setCadence("custom")}>
              Custom ({sch.cron})</Chip> : null}
            {(["weekly", "daily", "none"] as const).map((k) => (
              <Chip key={k} on={cadence === k} testId={`vg-edit-cadence-${k}`} onClick={() => setCadence(k)}>
                {k === "none" ? "On demand" : k === "weekly" ? "Weekly" : "Daily"}</Chip>))}
          </div>
          {cadence === "weekly" || cadence === "daily" ? (
            <div className="vg-head" style={{ gap: 8, flexWrap: "wrap" }}>
              {cadence === "weekly" ? (
                <div className="vg-chips">{DAYS.map((x, i) => <Chip key={x} on={weekday === i} testId={`vg-edit-day-${i}`} onClick={() => setWeekday(i)}>{x}</Chip>)}</div>
              ) : null}
              <label className="field"><span>Hour</span>
                <input className="input" type="number" min={0} max={23} value={hour} data-testid="vg-edit-hour" onChange={(e) => setHour(Math.max(0, Math.min(23, Number(e.target.value) || 0)))} /></label>
              <label className="field"><span>Timezone</span>
                <input className="input vg-mono" value={timezone} data-testid="vg-edit-tz" onChange={(e) => setTimezone(e.target.value)} /></label>
            </div>
          ) : null}
        </div>
        <div className="field"><span>Noise profile</span>
          <div className="vg-chips" data-testid="vg-edit-noise">
            <Chip on={!noise} testId="vg-edit-noise-org" title="The organization's setting" onClick={() => setNoise(null)}>Org default</Chip>
            {NOISE_PROFILES.map((p) => (
              <Chip key={p.key} on={noise === p.key} title={`${p.rule}. ${p.words}`} testId={`vg-edit-noise-${p.key}`} onClick={() => setNoise(p.key)}>{p.name}</Chip>))}
          </div>
        </div>
        <div className="field"><span>Outputs</span>
          <span className="vg-s">The HTML report in Health &amp; Reports, always.</span>
          <Chip on={confOn} testId="vg-edit-confluence" onClick={() => setConfOn(!confOn)}>Also publish to Confluence (a person approves)</Chip>
          {confOn ? (
            <div className="vg-head" style={{ gap: 8 }}>
              <label className="field"><span>Space</span><input className="input" value={space} data-testid="vg-edit-space" onChange={(e) => setSpace(e.target.value)} /></label>
              <label className="field"><span>Title (optional)</span><input className="input" value={title} onChange={(e) => setTitle(e.target.value)} /></label>
            </div>
          ) : null}
        </div>
        <div className="field"><span>Root cause</span>
          <div className="vg-head" style={{ gap: 8, flexWrap: "wrap" }} data-testid="vg-edit-rootcause">
            <label className="field" title="Problems at or above this severity get a root cause automatically"><span>From severity</span>
              <input className="input" type="number" min={0} max={100} value={rc.auto_severity ?? ""} placeholder="org default" data-testid="vg-edit-rc-severity"
                     onChange={(e) => setRc({ ...rc, auto_severity: num(e.target.value) })} /></label>
            <label className="field"><span>At most per run</span>
              <input className="input" type="number" min={0} max={50} value={rc.max_per_run ?? ""} placeholder="org default" data-testid="vg-edit-rc-max"
                     onChange={(e) => setRc({ ...rc, max_per_run: num(e.target.value) })} /></label>
            <label className="field"><span>Budget per run ($)</span>
              <input className="input" type="number" min={0} step={0.5} value={rc.budget_usd ?? ""} placeholder="org default" data-testid="vg-edit-rc-budget"
                     onChange={(e) => setRc({ ...rc, budget_usd: num(e.target.value) })} /></label>
            <Chip on={rc.weekly_analysis !== false} testId="vg-edit-rc-weekly" title="The model-written weekly review (spends tokens on every weekly run)"
                  onClick={() => setRc({ ...rc, weekly_analysis: rc.weekly_analysis === false })}>Weekly written review</Chip>
          </div>
        </div>
        {error ? <p className="vg-err" role="alert" data-testid="vg-edit-error">{error}</p> : null}
        <div className="vg-acts">
          <Btn icon={Check} primary permission="vigil:manage" busy={busy} disabled={!name.trim() || noRegions || !setId || (confOn && !space.trim())}
               testId="vg-edit-save" onClick={save}>Save as version {task.version + 1}</Btn>
          <Btn icon={X} onClick={onClose}>Cancel</Btn>
        </div>
      </div>
    </Sheet>
  );
}
