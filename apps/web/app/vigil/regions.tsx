"use client";

/**
 * REGIONS (wireframe screen 4; DESIGN §3.1): one catalogue for the whole org.
 *
 *   Regions   214 regions · 6 groups        [Discover from metrics] [Import CSV] [+ Group rule]
 *   Region      Groups        Tier        Traffic share  Status      │ Group rules
 *   us-east-1   Highest traffic US      0 Critical  14.2%          ● Active    │ Highest traffic   top 6 by traffic
 *   …                                                                │ EU      region =~ ^eu-
 *                                                                    │ Manual edits win over rules.
 *
 * Regions come in by discovery or import (the import pattern: one input → BOSS reads → confirm
 * the pre-picked regions → one button), groups are assigned by rules, and a person's edit wins
 * over a rule (`manual_fields`). Restricted groups are hidden by the API from whoever may not see
 * them, so this screen never has to.
 */
import React, { useMemo, useRef, useState } from "react";
import { PickSelect } from "../../components/pick-select";
import {
  ArrowsClockwise, Broadcast, FileCsv, ListChecks, MagnifyingGlass, PencilSimple, Plus, Trash, UploadSimple,
} from "@phosphor-icons/react";

import { Drawer, DrawerSection, Empty, FindBox, Sheet, Skeleton } from "../infra/kit";
import {
  pickableSources, discoveredGroupName, HOLDING_GROUP, type DiscoverInto,
  REGION_STATUSES, STATUS_TONE, STATUS_WORD, TIER_WORDS, groupsUrl, parseRegionInput, pct, sourcesUrl, timezoneSuspect, validRegionKey, withSuspect,
  groupSamplesUrl, regionsUrl, ruleMatches, ruleText, tierLabel, trafficShares,
  type DiscoverResult, type GroupRule, type GroupSample, type RegionStatus, type VigilGroup, type VigilRegion, type VigilSource,
} from "../../lib/vigil";
import { Btn, Card, Chip, Pill, ReadError, useVigilRead } from "./kit";
import { vgWrite } from "./write";
import { useTimezoneSuspects } from "./health-home";
import { showToast } from "../client-forms";
import { useNow } from "../agents/live-util";

type RegionsAnswer = { regions: VigilRegion[] };
type GroupsAnswer = { groups: VigilGroup[] };

export function useCatalogue() {
  const regions = useVigilRead<RegionsAnswer>(regionsUrl());
  const groups = useVigilRead<GroupsAnswer>(groupsUrl());
  return { regions, groups, refresh: () => { regions.refresh(); groups.refresh(); } };
}

export function RegionsTab() {
  const { regions, groups, refresh } = useCatalogue();
  const [query, setQuery] = useState("");
  const [editing, setEditing] = useState<string | null>(null);
  const [adding, setAdding] = useState<null | "discover" | "csv">(null);
  const [rule, setRule] = useState<null | { group: VigilGroup | null }>(null);
  // The latest report's suspicions join the catalogue rows (S2 writes them into findings).
  const suspects = useTimezoneSuspects();
  const all = useMemo(() => (regions.data?.regions ?? []).map((r) => withSuspect(r, suspects)), [regions.data, suspects]);
  const gs = groups.data?.groups ?? [];
  const shares = useMemo(() => trafficShares(all), [all]);
  const q = query.trim().toLowerCase();
  const shown = q ? all.filter((r) => r.key.toLowerCase().includes(q) || r.display_name.toLowerCase().includes(q)
    || r.groups.some((g) => g.toLowerCase().includes(q))) : all;
  const region = editing ? all.find((r) => r.key === editing) ?? null : null;

  return (
    <div className="vg-col" data-testid="vg-regions">
      <div className="vg-head">
        <h2 className="vg-h3" style={{ fontSize: "1.05rem" }}>Regions</h2>
        <span className="vg-sub" data-testid="vg-regions-count">
          {regions.loading ? "…" : `${all.length} region${all.length === 1 ? "" : "s"} · ${gs.length} group${gs.length === 1 ? "" : "s"}`}
        </span>
        <FindBox value={query} onChange={setQuery} label="Find a region" testId="vg-regions-find" />
        <span className="vg-spacer" />
        <Btn icon={Broadcast} permission="vigil:manage" testId="vg-discover"
             title="Read the region label's values from your metrics and add the new ones"
             onClick={() => setAdding("discover")}>Discover from metrics</Btn>
        <Btn icon={FileCsv} permission="vigil:manage" testId="vg-import-csv"
             title="Add regions from a CSV file: key, display name, labels"
             onClick={() => setAdding("csv")}>Import CSV</Btn>
        <Btn icon={Plus} primary permission="vigil:manage" testId="vg-add-rule"
             title="A group and the rule that fills it, so hundreds of regions need no tagging by hand"
             onClick={() => setRule({ group: null })}>Group rule</Btn>
      </div>
      <ReadError error={regions.error} onRetry={regions.refresh} what="The region catalogue" />
      <div className="vg-row">
        <section className="vg-card" style={{ flex: "2 1 560px" }} aria-label="Region catalogue">
          {regions.loading ? <Skeleton testId="vg-regions-loading" /> : !all.length ? (
            <Empty testId="vg-regions-empty">
              No regions yet. <b>Discover from metrics</b> reads the region label your metrics already carry,
              or <b>Import CSV</b> adds a list.
            </Empty>
          ) : (
            <div className="vg-table-wrap">
              <table className="vg-table" data-testid="vg-regions-table">
                <thead><tr><th>Region</th><th>Groups</th><th>Priority</th><th title="Days and hours of week are counted in this zone">Timezone</th><th title="Share of the catalogue's request volume, last 4 weeks">Traffic share</th><th>Status</th></tr></thead>
                <tbody>
                  {shown.map((r) => (
                    <tr key={r.key} data-clickable="true" tabIndex={0} data-testid={`vg-region-${r.key}`}
                        onClick={() => setEditing(r.key)} onKeyDown={(e) => { if (e.key === "Enter") setEditing(r.key); }}
                        title="Open to edit its groups, priority and status">
                      <td className="vg-nowrap"><span className="vg-mono">{r.key}</span>{r.display_name !== r.key ? <div className="vg-s">{r.display_name}</div> : null}</td>
                      <td><span className="vg-tags">{r.groups.length ? r.groups.map((g) => <span key={g} className="vg-tag">{g}</span>) : <span className="vg-s">—</span>}</span></td>
                      <td className="vg-nowrap">{tierLabel(r.tier)}{r.manual_fields.includes("tier") ? <span className="vg-s" title="Set by hand: rules leave it alone"> ✎</span> : null}</td>
                      <td className="vg-nowrap"><TimezoneCell region={r} /></td>
                      <td className="vg-mono">{r.status === "retired" ? "—" : pct(shares[r.key] ?? 0)}</td>
                      <td><Pill tone={STATUS_TONE[r.status]}>{STATUS_WORD[r.status]}</Pill></td>
                    </tr>
                  ))}
                  {!shown.length ? <tr><td colSpan={6} className="vg-s">No region matches “{query}”.</td></tr> : null}
                </tbody>
              </table>
            </div>
          )}
        </section>
        <GroupRules groups={gs} loading={groups.loading} error={groups.error} onRetry={groups.refresh}
                    onOpen={(g) => setRule({ group: g })} onApplied={refresh} />
      </div>
      {region ? <RegionDrawer region={region} groups={gs} onClose={() => setEditing(null)} onSaved={refresh} /> : null}
      {adding ? <AddRegionsSheet mode={adding} known={all} onClose={() => setAdding(null)} onDone={refresh} /> : null}
      {rule ? <GroupRuleSheet group={rule.group} regions={all} existing={gs} onClose={() => setRule(null)} onDone={refresh} /> : null}
    </div>
  );
}

/** A region's timezone, and the engine's doubt about it when it has one. */
export function TimezoneCell({ region }: { region: Pick<VigilRegion, "key" | "timezone" | "timezone_suspect" | "manual_fields"> }) {
  const doubt = timezoneSuspect(region);
  return (
    <span className="vg-tags" style={{ alignItems: "center" }}>
      <span className="vg-mono vg-s">{region.timezone || "UTC"}{region.manual_fields.includes("timezone") ? " ✎" : ""}</span>
      {doubt ? <Pill tone="warn" title={doubt.text} testId={`vg-tz-suspect-${region.key}`}>{doubt.short ? `Timezone? ${doubt.short}` : "Timezone?"}</Pill> : null}
    </span>
  );
}

// ── group rules card ─────────────────────────────────────────────────────────────────────────

function GroupRules({ groups, loading, error, onRetry, onOpen, onApplied }: {
  groups: VigilGroup[]; loading: boolean; error: string | null; onRetry: () => void;
  onOpen: (g: VigilGroup) => void; onApplied: () => void;
}) {
  const [busy, setBusy] = useState(false);
  const apply = async () => {
    setBusy(true);
    const got = await vgWrite<{ changed: number }>("/v1/vigil/groups/apply-rules", {}, "Apply group rules", "POST", { quiet: true });
    setBusy(false);
    if (got.ok) {
      showToast("success", `Rules applied: ${got.body?.changed ?? 0} region${got.body?.changed === 1 ? "" : "s"} changed`);
      onApplied();
    }
  };
  return (
    <Card title="Group rules" testId="vg-group-rules"
          actions={<Btn icon={ArrowsClockwise} permission="vigil:manage" busy={busy} testId="vg-apply-rules"
                        title="Run every rule over the catalogue now (manual edits are left alone)" onClick={apply}>Apply</Btn>}>
      <ReadError error={error} onRetry={onRetry} what="Region groups" />
      {loading ? <Skeleton testId="vg-groups-loading" /> : !groups.length ? (
        <p className="vg-note">No groups yet. A rule such as <span className="vg-mono">top 6 by traffic</span> or <span className="vg-mono">region =~ ^eu-</span> fills a group by itself.</p>
      ) : (
        <div className="vg-col" style={{ gap: 4 }} role="list">
          {groups.map((g) => (
            <button key={g.name} type="button" role="listitem" className="vg-li" style={{ borderRadius: 6 }}
                    data-testid={`vg-group-${g.name}`} onClick={() => onOpen(g)} title="Edit this group and its rule">
              <span className="vg-head" style={{ gap: 8 }}>
                <b>{g.name}</b>
                {g.tier !== null ? <span className="vg-s">priority {g.tier}</span> : null}
                {g.restricted ? <Pill tone="info" title="Only people allowed to see restricted regions see this group">Restricted view</Pill> : null}
                {g.timezone ? <span className="vg-s vg-mono" title="Its members' timezone, unless set by hand">{g.timezone}</span> : null}
                <span className="vg-spacer" /><PencilSimple size={13} aria-hidden />
              </span>
              <span className="vg-mono vg-s">{ruleText(g.rule)}</span>
            </button>
          ))}
        </div>
      )}
      <p className="vg-note">Manual edits win over rules. A region in several groups takes the priority of the first group in order, unless its priority is set by hand.</p>
    </Card>
  );
}

// ── one region ───────────────────────────────────────────────────────────────────────────────

function RegionDrawer({ region, groups, onClose, onSaved }: {
  region: VigilRegion; groups: VigilGroup[]; onClose: () => void; onSaved: () => void;
}) {
  const [display, setDisplay] = useState(region.display_name);
  const [tier, setTier] = useState(region.tier);
  const [status, setStatus] = useState<RegionStatus>(region.status);
  const [picked, setPicked] = useState<string[]>(region.groups);
  const [zone, setZone] = useState(region.timezone || "UTC");
  const [busy, setBusy] = useState(false);
  const doubt = timezoneSuspect(region);
  const body: Record<string, unknown> = {};
  if (zone.trim() && zone.trim() !== (region.timezone || "UTC")) body.timezone = zone.trim();
  if (display !== region.display_name) body.display_name = display;
  if (tier !== region.tier) body.tier = tier;
  if (status !== region.status) body.status = status;
  if (JSON.stringify([...picked].sort()) !== JSON.stringify([...region.groups].sort())) body.groups = picked;
  const changed = Object.keys(body).length > 0;
  const save = async () => {
    setBusy(true);
    const got = await vgWrite(`/v1/vigil/regions/${encodeURIComponent(region.key)}`, body, `Save ${region.key}`, "PATCH");
    setBusy(false);
    if (got.ok) { onSaved(); onClose(); }
  };
  const handBack = async () => {
    setBusy(true);
    const got = await vgWrite(`/v1/vigil/regions/${encodeURIComponent(region.key)}`, { manual_fields: [] },
                              `Hand ${region.key} back to the rules`, "PATCH");
    if (got.ok) await vgWrite("/v1/vigil/groups/apply-rules", {}, "Apply group rules", "POST", { quiet: true });
    setBusy(false);
    if (got.ok) { onSaved(); onClose(); }
  };
  const remove = async () => {
    if (!window.confirm(`Remove ${region.key} from the catalogue? Tasks stop collecting it.`)) return;
    setBusy(true);
    const got = await vgWrite(`/v1/vigil/regions/${encodeURIComponent(region.key)}`, {}, `Remove ${region.key}`, "DELETE");
    setBusy(false);
    if (got.ok) { onSaved(); onClose(); }
  };
  return (
    <Drawer label={`Region ${region.key}`} testId="vg-region-drawer" onClose={onClose}
            head={<span className="vg-head"><b className="vg-mono">{region.key}</b><Pill tone={STATUS_TONE[region.status]}>{STATUS_WORD[region.status]}</Pill></span>}>
      <DrawerSection label="Region" testId="vg-region-edit">
        <div className="vg-form">
          <label className="field"><span>Display name</span>
            <input className="input" value={display} onChange={(e) => setDisplay(e.target.value)} data-testid="vg-region-display" />
          </label>
          <label className="field" title="Sets run order, thresholds and weight in the health score"><span>Priority</span>
            <PickSelect label="Priority" testId="vg-region-tier" value={String(tier)} onChange={(v) => setTier(Number(v))}
                        choices={TIER_WORDS.map((w, i) => ({ value: String(i), label: `${i} ${w}` }))} />
          </label>
          <label className="field" title="An IANA name such as Europe/Dublin: the region's days and hours of week are counted in it"><span>Timezone</span>
            <input className="input vg-mono" value={zone} list="vg-tz-list" data-testid="vg-region-timezone" onChange={(e) => setZone(e.target.value)} />
          </label>
          <label className="field" title="A retired region is never collected"><span>Status</span>
            <PickSelect label="Status" testId="vg-region-status" value={status} onChange={(v) => setStatus(v as RegionStatus)}
                        choices={REGION_STATUSES.map((s) => ({ value: s, label: STATUS_WORD[s] }))} />
          </label>
        </div>
      </DrawerSection>
      <datalist id="vg-tz-list">{TZ_NAMES.map((z) => <option key={z} value={z} />)}</datalist>
      {doubt ? (
        <div className="vg-card vg-pad vg-col" style={{ borderColor: "var(--amber)", marginTop: 8 }} role="note" data-testid="vg-region-tz-suspect">
          <span><b>Timezone?</b> {doubt.text}</span>
          {doubt.suggest && doubt.suggest !== zone ? (
            <div className="vg-acts"><Btn icon={ArrowsClockwise} testId="vg-region-tz-use" onClick={() => setZone(doubt.suggest as string)}>Use {doubt.suggest}</Btn></div>
          ) : null}
        </div>
      ) : null}
      <DrawerSection label="Groups" testId="vg-region-groups">
        {groups.length ? (
          <div className="vg-chips">
            {groups.map((g) => (
              <Chip key={g.name} on={picked.includes(g.name)} testId={`vg-region-group-${g.name}`}
                    onClick={() => setPicked((p) => (p.includes(g.name) ? p.filter((x) => x !== g.name) : [...p, g.name]))}>
                {g.name}
              </Chip>
            ))}
          </div>
        ) : <p className="vg-note">No groups yet: add one with a group rule.</p>}
      </DrawerSection>
      <DrawerSection label="Where it came from" testId="vg-region-source">
        <dl className="vg-kv">
          <dt>Source</dt><dd>{region.source ?? "—"}</dd>
          <dt>Traffic weight</dt><dd className="vg-mono">{region.traffic_weight}</dd>
          <dt>Set by hand</dt><dd>{region.manual_fields.length ? region.manual_fields.join(", ") : "nothing (rules decide)"}</dd>
          {Object.keys(region.labels).length ? <><dt>Labels</dt><dd className="vg-mono">{Object.entries(region.labels).map(([k, v]) => `${k}=${v}`).join(" ")}</dd></> : null}
        </dl>
      </DrawerSection>
      <div className="vg-acts" style={{ marginTop: 12 }}>
        <Btn icon={ListChecks} primary permission="vigil:manage" busy={busy} disabled={!changed} testId="vg-region-save"
             title={changed ? "Save: each field you change is kept by hand, rules leave it alone" : "Nothing changed yet"}
             onClick={save}>Save</Btn>
        {region.manual_fields.length ? (
          <Btn icon={ArrowsClockwise} permission="vigil:manage" busy={busy} testId="vg-region-handback"
               title="Forget the hand edits; let the group rules set groups and priority again" onClick={handBack}>Back to rules</Btn>
        ) : null}
        <span className="vg-spacer" />
        <Btn icon={Trash} permission="vigil:manage" busy={busy} testId="vg-region-delete" title="Remove from the catalogue" onClick={remove}>Remove</Btn>
      </div>
    </Drawer>
  );
}

// ── add regions (discover / import) ──────────────────────────────────────────────────────────

function AddRegionsSheet({ mode, known, onClose, onDone }: {
  mode: "discover" | "csv"; known: VigilRegion[]; onClose: () => void; onDone: () => void;
}) {
  const [text, setText] = useState("");
  const [read, setRead] = useState<ReturnType<typeof parseRegionInput> | null>(null);
  const [off, setOff] = useState<Set<string>>(new Set());
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<DiscoverResult | null>(null);
  const file = useRef<HTMLInputElement>(null);
  const groupsRead = useVigilRead<{ groups: VigilGroup[] }>(groupsUrl(), 300_000);
  const groupList = groupsRead.data?.groups ?? [];
  const knownKeys = useMemo(() => new Set(known.map((r) => r.key)), [known]);
  const parsed = read ?? [];
  const invalid = parsed.filter((r) => !validRegionKey(r.key));
  const fresh = parsed.filter((r) => validRegionKey(r.key) && !knownKeys.has(r.key));
  const chosen = parsed.filter((r) => validRegionKey(r.key) && !off.has(r.key));
  const title = mode === "discover" ? "Discover regions from metrics" : "Import regions from CSV";
  const sources = useVigilRead<{ sources: VigilSource[] }>(mode === "discover" ? sourcesUrl() : null, 120_000);
  const [sourceId, setSourceId] = useState("");
  const [label, setLabel] = useState("region");
  const [match, setMatch] = useState("");
  // WHERE NEW REGIONS GO (v1.5.3): never a sample group's catch-all without asking. By default a
  // new group for the day; or the "Newly discovered" holding group; or a group the person picks.
  const [destMode, setDestMode] = useState<"new" | "holding" | "group">("new");
  const [newName, setNewName] = useState(discoveredGroupName());
  const [destGroup, setDestGroup] = useState("");
  const into: DiscoverInto = destMode === "holding" ? { holding: true } : destMode === "group" ? { group: destGroup } : { new_group: newName.trim() || discoveredGroupName() };
  const destReady = destMode !== "group" || Boolean(destGroup);
  const [planned, setPlanned] = useState<DiscoverResult | null>(null);
  const sourceBody = () => ({ source_id: sourceId, label: label.trim() || "region", ...(match.trim() ? { match: match.trim() } : {}), into });
  const fromSource = async () => {
    setBusy(true);
    const got = await vgWrite<DiscoverResult>("/v1/vigil/regions/discover-from-source", { ...sourceBody(), preview: true }, title, "POST", { quiet: true });
    setBusy(false);
    if (got.ok && got.body) setPlanned(got.body);
  };
  const saveFromSource = async () => {
    setBusy(true);
    const got = await vgWrite<DiscoverResult>("/v1/vigil/regions/discover-from-source", sourceBody(), title, "POST", { quiet: true });
    setBusy(false);
    if (got.ok && got.body) { setResult(got.body); setPlanned(null); onDone(); }
  };
  const onFile = async (f: File | undefined) => {
    if (!f) return;
    const body = await f.text();
    setText(body);
    setRead(parseRegionInput(body));
  };
  const add = async () => {
    setBusy(true);
    const got = await vgWrite<DiscoverResult>("/v1/vigil/regions/discover", { values: chosen, into }, title, "POST", { quiet: true });
    setBusy(false);
    if (got.ok && got.body) { setResult(got.body); onDone(); }
  };
  return (
    <Sheet title={title} testId="vg-add-regions" onClose={onClose} wide>
      {result ? (
        <div className="vg-col" data-testid="vg-add-result">
          <p className="vg-note"><b>{result.added.length}</b> new region{result.added.length === 1 ? "" : "s"} added, {result.seen} already known
            {result.invalid ? `, ${result.invalid} skipped (not a valid key)` : ""}.
            {result.into && result.added.length ? <> The new ones are in <b>{result.into.group}</b>{result.into.create ? " (a new group)" : ""}, held there until you move them.</> : null}
            {result.rules.changed ? ` Group rules moved ${result.rules.changed} known region${result.rules.changed === 1 ? "" : "s"}.` : ""}</p>
          {result.added.length ? <div className="vg-tags">{result.added.map((k) => <span key={k} className="vg-tag">{k}</span>)}</div> : null}
          <div className="vg-acts"><Btn icon={ListChecks} primary onClick={onClose} testId="vg-add-done">Done</Btn></div>
        </div>
      ) : (
        <div className="vg-col">
          <div className="vg-col" data-testid="vg-discover-into" style={{ gap: 6 }}>
            <span className="vg-sub">New regions go into</span>
            <div className="vg-chips">
              <Chip on={destMode === "new"} testId="vg-into-new" onClick={() => setDestMode("new")}>A new group</Chip>
              <Chip on={destMode === "holding"} testId="vg-into-holding" title="Park them until you decide" onClick={() => setDestMode("holding")}>{HOLDING_GROUP}</Chip>
              <Chip on={destMode === "group"} testId="vg-into-group" onClick={() => setDestMode("group")}>A group I pick</Chip>
            </div>
            {destMode === "new" ? (
              <label className="field"><span>Group name</span>
                <input className="input" value={newName} data-testid="vg-into-name" onChange={(e) => setNewName(e.target.value)} /></label>
            ) : destMode === "group" ? (
              <div className="vg-chips" data-testid="vg-into-groups">
                {groupList.map((g) => (
                  <Chip key={g.name} on={destGroup === g.name} testId={`vg-into-group-${g.name}`}
                        title={g.rule?.kind === "others" ? "This group's rule takes every region no other rule placed; you are choosing it on purpose" : undefined}
                        onClick={() => setDestGroup(g.name)}>{g.name}{g.rule?.kind === "others" ? " · catch-all" : ""}</Chip>))}
              </div>
            ) : null}
            <span className="vg-s">They are held in that group by hand: no group rule, and no catch-all such as "All other regions", moves them without you.</span>
          </div>
          {mode === "discover" ? (
            <div className="vg-col" data-testid="vg-discover-source">
              <span className="vg-sub">Read the region label's values from a metric source</span>
              <div className="vg-chips">
                {pickableSources(sources.data?.sources).map((x) => (
                  <Chip key={x.id} on={sourceId === x.id} testId={`vg-discover-source-${x.id}`} onClick={() => setSourceId(x.id)}>{x.name}</Chip>
                ))}
                {!pickableSources(sources.data?.sources).length ? <span className="vg-s">No metric source yet: add one in New task › Signals, or paste the values below.</span> : null}
              </div>
              <div className="vg-form">
                <label className="field" title="The label that names the region in your metrics"><span>Label</span>
                  <input className="input vg-mono" value={label} data-testid="vg-discover-label" onChange={(e) => setLabel(e.target.value)} /></label>
                <label className="field" title="Optional: only values matching this regular expression"><span>Only values matching</span>
                  <input className="input vg-mono" value={match} placeholder="^(us|eu|ap)-" onChange={(e) => setMatch(e.target.value)} /></label>
              </div>
              <div className="vg-acts">
                <Btn icon={Broadcast} primary={!planned} permission="vigil:manage" busy={busy && !planned} disabled={!sourceId || !destReady} testId="vg-discover-run"
                     title="Reads the values and shows what would happen; nothing is saved yet" onClick={fromSource}>Discover</Btn>
              </div>
              {planned ? (
                <div className="vg-col" data-testid="vg-discover-plan" style={{ gap: 6 }}>
                  <span className="vg-sub">
                    <b>{planned.added.length}</b> new region{planned.added.length === 1 ? "" : "s"} {planned.added.length ? <>into <b>{planned.into?.group}</b>{planned.into?.create ? " (a new group)" : ""}</> : null}
                    {" "}· {planned.seen} already known (their labels are refreshed){planned.invalid ? ` · ${planned.invalid} not a valid key` : ""}. Nothing is saved yet.</span>
                  {planned.added.length ? <div className="vg-tags">{planned.added.slice(0, 60).map((k) => <span key={k} className="vg-tag">{k}</span>)}
                    {planned.added.length > 60 ? <span className="vg-tag">+{planned.added.length - 60} more</span> : null}</div> : null}
                  <div className="vg-acts">
                    <Btn icon={Plus} primary permission="vigil:manage" busy={busy} testId="vg-discover-save" onClick={saveFromSource}>
                      {planned.added.length ? `Add ${planned.added.length} region${planned.added.length === 1 ? "" : "s"}` : "Refresh the known regions"}</Btn>
                  </div>
                </div>
              ) : null}
              <span className="vg-sub">Or paste the values yourself:</span>
            </div>
          ) : null}
          <p className="vg-note">
            {mode === "discover"
              ? <>Paste the values of your region label (the <span className="vg-mono">region</span>, <span className="vg-mono">cluster</span> or <span className="vg-mono">datacenter</span> label), one per line or as a Prometheus <span className="vg-mono">label_values</span> answer.</>
              : <>A CSV with a header: <span className="vg-mono">key,display_name,geo,…</span>. Extra columns become labels that group rules can match.</>}
          </p>
          <textarea className="textarea" rows={7} value={text} data-testid="vg-add-input"
                    placeholder={mode === "discover" ? "us-east-1\neu-west-1\nap-south-2" : "key,display_name,geo\nus-east-1,N. Virginia,us\neu-west-1,Ireland,eu"}
                    onChange={(e) => { setText(e.target.value); setRead(null); }} />
          <div className="vg-acts">
            <Btn icon={MagnifyingGlass} primary={!read} disabled={!text.trim()} testId="vg-add-read"
                 title="BOSS reads the list and shows what it found before anything is saved"
                 onClick={() => { setRead(parseRegionInput(text)); setOff(new Set()); }}>Read</Btn>
            <input ref={file} type="file" accept=".csv,.txt,text/csv,text/plain" hidden data-testid="vg-add-file"
                   onChange={(e) => void onFile(e.target.files?.[0])} />
            <Btn icon={UploadSimple} onClick={() => file.current?.click()} testId="vg-add-upload" title="Read a file instead">Upload a file</Btn>
          </div>
          {read ? (
            <div className="vg-col" data-testid="vg-add-preview">
              <span className="vg-sub" data-testid="vg-add-plan">
                Found <b>{parsed.length}</b> · <b>{fresh.length}</b> new{fresh.length ? <>, into <b>{"group" in into ? into.group || "(pick a group)" : "holding" in into ? HOLDING_GROUP : into.new_group}</b></> : null}
                {" "}· {parsed.length - fresh.length - invalid.length} already in the catalogue
                {invalid.length ? <> · <span className="vg-err">{invalid.length} not a valid key</span></> : null}. Untick any to leave out.
              </span>
              <div className="vg-chips" style={{ maxHeight: 220, overflow: "auto" }}>
                {parsed.map((r) => (
                  <Chip key={r.key} on={validRegionKey(r.key) && !off.has(r.key)} testId={`vg-add-chip-${r.key}`} disabled={!validRegionKey(r.key)}
                        title={!validRegionKey(r.key) ? "Not a valid key: letters, digits, '.', '_', ':' or '-'" : knownKeys.has(r.key) ? "Already in the catalogue: its labels are refreshed" : "New"}
                        onClick={() => setOff((s) => { const n = new Set(s); if (n.has(r.key)) n.delete(r.key); else n.add(r.key); return n; })}>
                    {r.key}{knownKeys.has(r.key) ? " ·known" : ""}
                  </Chip>
                ))}
              </div>
              <div className="vg-acts">
                <Btn icon={Plus} primary permission="vigil:manage" busy={busy} disabled={!chosen.length || !destReady} testId="vg-add-confirm" onClick={add}>
                  Add {chosen.length} region{chosen.length === 1 ? "" : "s"}
                </Btn>
              </div>
            </div>
          ) : null}
        </div>
      )}
    </Sheet>
  );
}

// ── group and rule ───────────────────────────────────────────────────────────────────────────

type RuleKind = GroupRule["kind"] | "none";

function GroupRuleSheet({ group, regions, existing, onClose, onDone }: {
  group: VigilGroup | null; regions: VigilRegion[]; existing: VigilGroup[]; onClose: () => void; onDone: () => void;
}) {
  const r0 = group?.rule ?? null;
  const [name, setName] = useState(group?.name ?? "");
  const [tier, setTier] = useState<string>(group?.tier === null || group?.tier === undefined ? "" : String(group.tier));
  const [restricted, setRestricted] = useState(group?.restricted ?? false);
  const [zone, setZone] = useState(group?.timezone ?? "");
  const [kind, setKind] = useState<RuleKind>(r0?.kind ?? "regex");
  const [pattern, setPattern] = useState(r0?.kind === "regex" ? r0.pattern : "");
  const [label, setLabel] = useState(r0?.kind === "label" ? r0.label : "");
  const [equals, setEquals] = useState(r0?.kind === "label" ? (r0.in?.join(", ") ?? r0.equals ?? "") : "");
  const [n, setN] = useState(r0?.kind === "top_traffic" ? r0.n : 6);
  const [statuses, setStatuses] = useState<RegionStatus[]>(r0?.kind === "status" ? r0.in : ["building"]);
  const [days, setDays] = useState(r0?.kind === "launched_within" ? r0.days : 180);
  const [launchLabel, setLaunchLabel] = useState(r0?.kind === "launched_within" ? (r0.label ?? "launched") : "launched");
  const [keys, setKeys] = useState(r0?.kind === "list" ? r0.keys.join(", ") : "");
  const samples = useVigilRead<{ fleets: GroupSample[] }>(group ? null : groupSamplesUrl(), 3_600_000);
  const fromSample = (sample: GroupSample) => {
    const r = sample.rule;
    setName(sample.name); setTier(String(sample.tier)); setRestricted(sample.restricted); setKind(r.kind);
    if (r.kind === "regex") setPattern(r.pattern);
    if (r.kind === "label") { setLabel(r.label); setEquals(r.in?.join(", ") ?? r.equals ?? ""); }
    if (r.kind === "top_traffic") setN(r.n);
    if (r.kind === "status") setStatuses(r.in);
    if (r.kind === "launched_within") { setDays(r.days); setLaunchLabel(r.label ?? "launched"); }
    if (r.kind === "list") setKeys(r.keys.join(", "));
  };
  const [busy, setBusy] = useState(false);
  const rule: GroupRule | null = kind === "none" ? null
    : kind === "regex" ? (pattern ? { kind, pattern } : null)
    : kind === "label" ? (label ? (equals.includes(",") ? { kind, label, in: equals.split(",").map((s) => s.trim()).filter(Boolean) } : { kind, label, equals }) : null)
    : kind === "top_traffic" ? { kind, n }
    : kind === "launched_within" ? { kind, label: launchLabel.trim() || "launched", days }
    : kind === "list" ? (keys.trim() ? { kind, keys: keys.split(",").map((k) => k.trim()).filter(Boolean) } : null)
    : kind === "others" ? { kind }
    : { kind, in: statuses };
  // The console's clock (null until mounted, so the server render and hydration agree; the drawer
  // opens on a press, so it is mounted by the time anyone reads the preview).
  const now = useNow(60_000);
  const matches = ruleMatches(rule, regions, now ?? 0,
    existing.filter((g) => g.name !== group?.name).map((g) => g.rule).filter((x): x is GroupRule => Boolean(x)));
  const nameTaken = !group && existing.some((g) => g.name === name.trim());
  const save = async () => {
    setBusy(true);
    const body = { tier: tier === "" ? null : Number(tier), restricted, rule, timezone: zone.trim() || null };
    const got = group
      ? await vgWrite(`/v1/vigil/groups/${encodeURIComponent(group.name)}`, body, `Save group ${group.name}`, "PATCH")
      : await vgWrite("/v1/vigil/groups", { name: name.trim(), sort: existing.length, ...body }, `Add group ${name.trim()}`, "POST");
    if (got.ok) await vgWrite("/v1/vigil/groups/apply-rules", {}, "Apply group rules", "POST", { quiet: true });
    setBusy(false);
    if (got.ok) { onDone(); onClose(); }
  };
  const remove = async () => {
    if (!group || !window.confirm(`Delete the group ${group.name}? Its regions keep everything else.`)) return;
    setBusy(true);
    const got = await vgWrite(`/v1/vigil/groups/${encodeURIComponent(group.name)}`, {}, `Delete group ${group.name}`, "DELETE");
    setBusy(false);
    if (got.ok) { onDone(); onClose(); }
  };
  return (
    <Sheet title={group ? `Group ${group.name}` : "New group rule"} testId="vg-rule-sheet" onClose={onClose}>
      <div className="vg-col">
        {!group && samples.data?.fleets?.length ? (
          <div className="vg-chips" aria-label="Start from a sample" data-testid="vg-rule-samples">
            <span className="vg-sub">Start from a sample:</span>
            {samples.data.fleets.map((f) => (
              <Chip key={f.name} on={name === f.name} title={f.why} testId={`vg-rule-sample-${f.sort}`} onClick={() => fromSample(f)}>{f.name}</Chip>
            ))}
          </div>
        ) : null}
        <div className="vg-form">
          <label className="field"><span>Group</span>
            <input className="input" value={name} disabled={Boolean(group)} placeholder="Highest traffic" data-testid="vg-rule-name"
                   onChange={(e) => setName(e.target.value)} />
          </label>
          <label className="field" title="Regions in this group take this priority unless set by hand"><span>Priority</span>
            <PickSelect label="Priority" testId="vg-rule-tier" value={String(tier)} onChange={(v) => setTier(v)}
                        choices={[{ value: "", label: "No priority" }, ...TIER_WORDS.map((w, i) => ({ value: String(i), label: `${i} ${w}` }))]} />
          </label>
          <label className="field" title="Optional: members take this IANA timezone unless set by hand"><span>Timezone</span>
            <input className="input vg-mono" value={zone} placeholder="none" list="vg-tz-list-g" data-testid="vg-rule-timezone" onChange={(e) => setZone(e.target.value)} />
            <datalist id="vg-tz-list-g">{TZ_NAMES.map((z) => <option key={z} value={z} />)}</datalist>
          </label>
          <label className="field" title="Fills the group"><span>Rule</span>
            <PickSelect label="Rule" testId="vg-rule-kind" value={kind} onChange={(v) => setKind(v as RuleKind)}
                        choices={[
                          { value: "regex", label: "Region key matches" },
                          { value: "label", label: "A label equals" },
                          { value: "top_traffic", label: "Top N by traffic" },
                          { value: "launched_within", label: "Launched recently" },
                          { value: "list", label: "An explicit list" },
                          { value: "others", label: "All other regions" },
                          { value: "status", label: "By status" },
                          { value: "none", label: "By hand only" },
                        ]} />
          </label>
        </div>
        <div className="vg-form">
          {kind === "regex" ? (
            <label className="field"><span>Pattern</span>
              <input className="input vg-mono" value={pattern} placeholder="^eu-" data-testid="vg-rule-pattern" onChange={(e) => setPattern(e.target.value)} />
            </label>
          ) : null}
          {kind === "label" ? (
            <>
              <label className="field"><span>Label</span>
                <input className="input vg-mono" value={label} placeholder="launch_wave" data-testid="vg-rule-label" onChange={(e) => setLabel(e.target.value)} />
              </label>
              <label className="field" title="One value, or several separated by commas"><span>Equals</span>
                <input className="input vg-mono" value={equals} placeholder="restricted" data-testid="vg-rule-equals" onChange={(e) => setEquals(e.target.value)} />
              </label>
            </>
          ) : null}
          {kind === "launched_within" ? (
            <>
              <label className="field" title="The region label holding its launch date (YYYY-MM-DD)"><span>Launch label</span>
                <input className="input vg-mono" value={launchLabel} data-testid="vg-rule-launch-label" onChange={(e) => setLaunchLabel(e.target.value)} />
              </label>
              <label className="field" title="Regions launched within this many days"><span>Days</span>
                <input className="input" type="number" min={1} max={3650} value={days} data-testid="vg-rule-days" onChange={(e) => setDays(Number(e.target.value) || 1)} />
              </label>
            </>
          ) : null}
          {kind === "list" ? (
            <label className="field" title="Region keys, separated by commas"><span>Regions</span>
              <input className="input vg-mono" value={keys} placeholder="us-east-1, eu-west-1" data-testid="vg-rule-keys" onChange={(e) => setKeys(e.target.value)} />
            </label>
          ) : null}
          {kind === "top_traffic" ? (
            <label className="field" title="The heaviest regions by 4-week request volume"><span>How many</span>
              <input className="input" type="number" min={1} max={500} value={n} data-testid="vg-rule-n" onChange={(e) => setN(Number(e.target.value) || 1)} />
            </label>
          ) : null}
        </div>
        {kind === "status" ? (
          <div className="vg-chips">
            {REGION_STATUSES.map((s) => (
              <Chip key={s} on={statuses.includes(s)} onClick={() => setStatuses((p) => (p.includes(s) ? p.filter((x) => x !== s) : [...p, s]))}>{STATUS_WORD[s]}</Chip>
            ))}
          </div>
        ) : null}
        <label className="check-row" title="Only people allowed to see restricted regions (vigil:restricted_read) see this group and its regions">
          <input type="checkbox" checked={restricted} onChange={() => setRestricted((v) => !v)} data-testid="vg-rule-restricted" />
          <span>Restricted view (for example regions under a data-residency rule)</span>
        </label>
        <p className="vg-note" data-testid="vg-rule-preview">
          {rule ? <>Matches <b>{matches.length}</b> region{matches.length === 1 ? "" : "s"} now{matches.length ? `: ${matches.slice(0, 8).join(", ")}${matches.length > 8 ? "…" : ""}` : ""}.</> : "Assigned by hand only."}
          {" "}Regions set by hand keep their groups.
        </p>
        {nameTaken ? <p className="vg-err">A group with that name exists.</p> : null}
        <div className="vg-acts">
          <Btn icon={ListChecks} primary permission="vigil:manage" busy={busy} testId="vg-rule-save"
               disabled={!name.trim() || nameTaken || (kind !== "none" && !rule)} onClick={save}>{group ? "Save and apply" : "Add and apply"}</Btn>
          {group ? <Btn icon={Trash} permission="vigil:manage" busy={busy} testId="vg-rule-delete" onClick={remove}>Delete group</Btn> : null}
        </div>
      </div>
    </Sheet>
  );
}

/** The browser's own IANA list (every zone it knows), for the timezone pickers' suggestions. */
const TZ_NAMES: string[] = (() => {
  try {
    const f = (Intl as unknown as { supportedValuesOf?: (k: string) => string[] }).supportedValuesOf;
    return f ? ["UTC", ...f("timeZone")] : ["UTC"];
  } catch { return ["UTC"]; }
})();

export const _test = { GroupRuleSheet, AddRegionsSheet, RegionDrawer };
