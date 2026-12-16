"use client";

/**
 * SIGNALS (DESIGN §5, §9): the signal sets tasks watch, each imported from a Grafana dashboard
 * (panels → signals with a kind, a direction and a detector set) and re-importable: a re-import
 * shows what changed (added, changed, removed panels) and applies only when a person says so.
 */
import React, { useState } from "react";
import { ArrowsClockwise, Check, PencilSimple, Plus } from "@phosphor-icons/react";

import { Drawer, DrawerSection, Empty, Skeleton } from "../infra/kit";
import {
  SIGNAL_DIRECTIONS, SIGNAL_KINDS, persistenceWords, shortDate, thresholdPatch, thresholdSourceWords, thresholdWords, thresholdsOf, type SignalThresholds, signalPath, signalSetUrl, signalSetsUrl, type SignalDiff, type SignalDraft, type SignalSet,
} from "../../lib/vigil";
import { Btn, Card, Chip, Pill, ReadError, useVigilRead } from "./kit";
import { vgWrite } from "./write";
import { MetricSources } from "./sources";

const DIRECTION: Record<string, string> = { up_bad: "higher is bad", down_bad: "lower is bad", both: "both" };
const PLANES: { key: string | null; label: string; tip: string }[] = [
  { key: "data", label: "data plane", tip: "Serves customers: its failures are customer-facing" },
  { key: "control", label: "control plane", tip: "Manages the service (deploys, config): customers notice later, if at all" },
  { key: null, label: "not said", tip: "Neither: read on its own" }];

/**
 * CORRECT ONE SIGNAL (S4 PATCH /signal-sets/{set}/signals/{signal}): a person sets the kind, the
 * direction and the plane the import guessed; the signal stops needing review and the set gets a
 * new version, so tasks pinned to the old one are unchanged.
 */
/** How long a breach must last before it counts (DESIGN §7): the pack's noise profile, or N of M points. */
const PERSISTENCE: { key: string; label: string; tip: string }[] = [
  { key: "default", label: "Noise profile", tip: "The noise profile's rule (Balanced: 3 of 4 points, about 15 minutes)" },
  { key: "m10", label: "10 min", tip: "Past the line for at least 10 minutes" },
  { key: "m15", label: "15 min", tip: "Past the line for at least 15 minutes" },
  { key: "m25", label: "25 min", tip: "Past the line for at least 25 minutes" },
  { key: "m30", label: "30 min", tip: "Past the line for at least 30 minutes (a slow alert rule)" },
];
function persistKey(p: SignalThresholds["persistence"] | undefined): string {
  if (p === null || p === undefined) return "default";
  if (typeof p === "number") return `m${p}`;
  return "default";
}
function persistValue(k: string): number | null {
  return k.startsWith("m") ? Number(k.slice(1)) : null;
}

export function SignalFix({ setId, signal, onClose, onSaved }: {
  setId: string; signal: SignalDraft; onClose: () => void; onSaved: (set: SignalSet) => void;
}) {
  const [kind, setKind] = useState(signal.kind);
  const [direction, setDirection] = useState(signal.direction);
  const [plane, setPlane] = useState<string | null>(signal.plane);
  const [busy, setBusy] = useState(false);
  // THRESHOLDS (P1, screen 6): Sev2/Sev3, which way is bad, how long a breach must last.
  const t0 = thresholdsOf(signal);
  const [sev2, setSev2] = useState(t0?.sev2 != null ? String(t0.sev2) : "");
  const [sev3, setSev3] = useState(t0?.sev3 != null ? String(t0.sev3) : "");
  const [tdir, setTdir] = useState<string>(t0?.direction ?? signal.direction ?? "up_bad");
  const [persist, setPersist] = useState<string>(persistKey(t0?.persistence));
  const changes: Record<string, unknown> = {};
  if (kind !== signal.kind) changes.kind = kind;
  if (direction !== signal.direction) changes.direction = direction;
  if (plane !== signal.plane) changes.plane = plane;
  const num = (v: string) => (v.trim() === "" ? null : Number(v));
  const nextT = { sev2: num(sev2), sev3: num(sev3), direction: tdir, persistence: persistValue(persist) as number | null };
  const badT = [nextT.sev2, nextT.sev3].some((v) => v !== null && !Number.isFinite(v))
    ? "Sev2 and Sev3 are numbers in the signal's own unit." : null;
  const thresholdsChanged = JSON.stringify(nextT) !== JSON.stringify({ sev2: t0?.sev2 ?? null, sev3: t0?.sev3 ?? null,
    direction: t0?.direction ?? signal.direction ?? "up_bad", persistence: t0?.persistence ?? null });
  if (thresholdsChanged) Object.assign(changes, thresholdPatch({ sev2: nextT.sev2, sev3: nextT.sev3, direction: tdir, minutes: nextT.persistence }));
  // Confirming as it is still clears "needs you": send what it is.
  const body = Object.keys(changes).length ? changes : { kind, direction };
  const save = async () => {
    if (badT) return;
    setBusy(true);
    const got = await vgWrite<{ signal_set: SignalSet }>(signalPath(setId, signal.id), body, "Save the signal", "PATCH",
                                                        { done: "Signal saved: a new version of the set" });
    setBusy(false);
    if (got.ok && got.body) onSaved(got.body.signal_set);
  };
  return (
    <Drawer label={`Signal ${signal.panel_title || signal.title}`} testId="vg-signal-fix" onClose={onClose}
            head={<span className="vg-head"><b>{signal.panel_title || signal.title}</b>{signal.needs_review ? <Pill tone="warn">needs you</Pill> : null}</span>}>
      {signal.reasons.length ? (
        <DrawerSection label="Why it was guessed this way" testId="vg-signal-fix-why">
          <ul className="vg-col" style={{ gap: 2, margin: 0, paddingLeft: 18 }}>{signal.reasons.slice(-4).map((r, i) => <li key={i} className="vg-note">{r}</li>)}</ul>
        </DrawerSection>
      ) : null}
      <DrawerSection label="Kind" testId="vg-signal-fix-kind">
        <p className="vg-note">Which detectors read it, and how it counts toward health.</p>
        <div className="vg-tags">{SIGNAL_KINDS.map((k) => (
          <Chip key={k} on={kind === k} onClick={() => setKind(k)} testId={`vg-signal-kind-${k}`}>{k}</Chip>))}</div>
      </DrawerSection>
      <DrawerSection label="Direction" testId="vg-signal-fix-direction">
        <p className="vg-note">Which way is bad: a drop in availability, a rise in latency.</p>
        <div className="vg-tags">{SIGNAL_DIRECTIONS.map((d) => (
          <Chip key={d.key} on={direction === d.key} onClick={() => setDirection(d.key)} testId={`vg-signal-dir-${d.key}`}>{d.label}</Chip>))}</div>
      </DrawerSection>
      <DrawerSection label="Plane" testId="vg-signal-fix-plane">
        <div className="vg-tags">{PLANES.map((p) => (
          <Chip key={p.key ?? "none"} on={plane === p.key} title={p.tip} onClick={() => setPlane(p.key)}
                testId={`vg-signal-plane-${p.key ?? "none"}`}>{p.label}</Chip>))}</div>
      </DrawerSection>
      <DrawerSection label="Thresholds" testId="vg-signal-fix-thresholds">
        <p className="vg-note">From {thresholdSourceWords(t0?.source)}{t0?.needs_review ? "; the import could not tell which colour means which severity, so check them" : ""}.
          A breach opens only when the signal stays past a line for the persistence below.</p>
        <div className="vg-form">
          <label className="field"><span>Sev2 line{signal.unit ? ` (${signal.unit})` : ""}</span>
            <input className="input" inputMode="decimal" value={sev2} onChange={(e) => setSev2(e.target.value)} placeholder="none" data-testid="vg-signal-sev2" /></label>
          <label className="field"><span>Sev3 line{signal.unit ? ` (${signal.unit})` : ""}</span>
            <input className="input" inputMode="decimal" value={sev3} onChange={(e) => setSev3(e.target.value)} placeholder="none" data-testid="vg-signal-sev3" /></label>
        </div>
        <div className="vg-chips">{SIGNAL_DIRECTIONS.filter((x) => x.key !== "both").map((x) => (
          <Chip key={x.key} on={tdir === x.key} onClick={() => setTdir(x.key)} testId={`vg-signal-tdir-${x.key}`}>{x.label}</Chip>))}</div>
        <div className="vg-chips" aria-label="Persistence">{PERSISTENCE.map((x) => (
          <Chip key={x.key} on={persist === x.key} title={x.tip} onClick={() => setPersist(x.key)} testId={`vg-signal-persist-${x.key}`}>{x.label}</Chip>))}</div>
        {badT ? <p className="vg-err" role="alert">{badT}</p> : null}
      </DrawerSection>
      <div className="vg-acts">
        <Btn icon={Check} primary busy={busy} permission="vigil:manage" onClick={save} testId="vg-signal-fix-save"
             title="Saves a new version of the signal set">{Object.keys(changes).length ? "Save" : "Confirm as it is"}</Btn>
      </div>
    </Drawer>
  );
}

export function SignalsTab({ onNew }: { projectId: string; onNew: () => void }) {
  const sets = useVigilRead<{ signal_sets: SignalSet[] }>(signalSetsUrl(), 60_000);
  const [open, setOpen] = useState<string | null>(null);
  const all = sets.data?.signal_sets ?? [];
  if (sets.loading) return <Skeleton testId="vg-signals-loading" />;
  return (
    <div className="vg-col" data-testid="vg-signals">
      <div className="vg-head">
        <h2 className="vg-h3" style={{ fontSize: "1.05rem" }}>Signals</h2>
        <span className="vg-sub">{all.length} imported dashboard{all.length === 1 ? "" : "s"}</span>
        <span className="vg-spacer" />
        <Btn icon={Plus} primary permission="vigil:manage" testId="vg-signals-new" onClick={onNew}
             title="Import a dashboard as part of a new task">Import a dashboard</Btn>
      </div>
      <MetricSources />
      <ReadError error={sets.error} onRetry={sets.refresh} what="Signal sets" />
      {!all.length ? (
        <Empty testId="vg-signals-empty">
          No signal sets yet. Import any Grafana dashboard: BOSS reads its panels, queries, units and <span className="vg-mono">$region</span> variable,
          proposes a kind and direction for each panel, and you confirm them.
        </Empty>
      ) : (
        <div className="vg-split">
          <section className="vg-card" aria-label="Signal sets">
            {all.map((x) => (
              <button key={x.id} type="button" className="vg-li" aria-current={open === x.id} data-testid={`vg-set-${x.id}`} onClick={() => setOpen(x.id)}>
                <b>{x.name}</b>
                <span className="vg-s">{x.signal_count} signals · v{x.version} · {x.imported_from === "grafana" ? "from Grafana" : "uploaded"} · {shortDate(x.updated_at)}</span>
              </button>
            ))}
          </section>
          {open ? <SignalSetView id={open} onChanged={sets.refresh} /> : <p className="vg-note">Pick a signal set to see its signals.</p>}
        </div>
      )}
    </div>
  );
}

function SignalSetView({ id, onChanged }: { id: string; onChanged: () => void }) {
  const one = useVigilRead<{ signal_set: SignalSet }>(signalSetUrl(id), 120_000);
  const [text, setText] = useState("");
  const [diff, setDiff] = useState<SignalDiff | null>(null);
  const [busy, setBusy] = useState(false);
  const [fixing, setFixing] = useState<SignalDraft | null>(null);
  const ss = one.data?.signal_set;
  const reimport = async (apply: boolean) => {
    const t = text.trim();
    let body: Record<string, unknown> = { apply };
    if (t.startsWith("{")) {
      try { body = { ...body, dashboard: JSON.parse(t) }; } catch { return; }
    } else if (t) body = { ...body, url: t };
    setBusy(true);
    const got = await vgWrite<{ diff: SignalDiff }>(`${signalSetUrl(id)}/reimport`, body, apply ? "Apply the re-import" : "Compare with the dashboard",
                                                   "POST", { quiet: !apply, done: "Signals updated: a new version" });
    setBusy(false);
    if (got.ok && got.body) {
      setDiff(got.body.diff);
      if (got.body.diff.applied) { one.refresh(); onChanged(); }
    }
  };
  if (one.loading) return <Skeleton testId="vg-set-loading" />;
  if (!ss) return <ReadError error={one.error ?? "not found"} onRetry={one.refresh} what="This signal set" />;
  return (
    <div className="vg-col" data-testid="vg-set-view">
      <Card title={ss.name} sub={`v${ss.version}${ss.region_variable ? ` · $${ss.region_variable} → region` : ""}`}>
        <div className="vg-table-wrap">
          <table className="vg-table">
            <thead><tr><th>Panel</th><th>Kind</th><th>Direction</th><th>Thresholds</th><th>Query</th><th /></tr></thead>
            <tbody>
              {(ss.signals ?? []).map((x: SignalDraft) => (
                <tr key={x.id} data-testid={`vg-signal-${x.id}`}>
                  <td>{x.panel_title || x.title}{x.unit ? <div className="vg-s">{x.unit}</div> : null}</td>
                  <td><span className="vg-tags"><span className="vg-tag">{x.kind}{x.plane ? ` · ${x.plane}` : ""}</span>
                    {x.needs_review ? <Pill tone="warn" title={x.reasons.join("; ")}>needs you</Pill> : null}</span></td>
                  <td>{DIRECTION[x.direction] ?? x.direction}</td>
                  <td data-testid={`vg-signal-thresholds-${x.id}`}>
                    <span>{thresholdWords(thresholdsOf(x), x.unit)}</span>
                    {thresholdsOf(x) ? <div className="vg-s">{persistenceWords(thresholdsOf(x)?.persistence)} · {thresholdSourceWords(thresholdsOf(x)?.source)}</div> : null}
                    {thresholdsOf(x)?.needs_review ? <Pill tone="warn">needs you</Pill> : null}
                  </td>
                  <td className="vg-mono vg-s" style={{ maxWidth: 360, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }} title={x.query}>{x.query}</td>
                  <td><Btn icon={PencilSimple} testId={`vg-signal-edit-${x.id}`} permission="vigil:manage"
                           title="Correct its kind, direction or plane" onClick={() => setFixing(x)}>{x.needs_review ? "Review" : "Correct"}</Btn></td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </Card>
      {fixing ? <SignalFix setId={id} signal={fixing} onClose={() => setFixing(null)}
                           onSaved={() => { setFixing(null); one.refresh(); onChanged(); }} /> : null}
      <Card title="Re-import" sub="see what changed on the dashboard before anything is replaced" testId="vg-set-reimport">
        <textarea className="textarea" rows={3} value={text} placeholder={ss.imported_from === "grafana" ? "empty: read it again from Grafana; or paste a newer JSON" : "paste the newer dashboard JSON"}
                  onChange={(e) => { setText(e.target.value); setDiff(null); }} data-testid="vg-set-reimport-input" />
        <div className="vg-acts">
          <Btn icon={ArrowsClockwise} permission="vigil:manage" busy={busy} testId="vg-set-compare"
               disabled={!text.trim() && ss.imported_from !== "grafana"} onClick={() => reimport(false)}>Compare</Btn>
          {diff && !diff.empty && !diff.applied ? (
            <Btn icon={Check} primary permission="vigil:manage" busy={busy} testId="vg-set-apply" onClick={() => reimport(true)}>Apply as v{ss.version + 1}</Btn>
          ) : null}
        </div>
        {diff ? (
          <p className="vg-note" data-testid="vg-set-diff">
            {diff.empty ? "Nothing changed on the dashboard." : (
              <>{diff.added.length} added{diff.added.length ? ` (${diff.added.map((x) => x.panel_title || x.title).slice(0, 4).join(", ")})` : ""} ·{" "}
                {diff.changed.length} changed{diff.changed.length ? ` (${diff.changed.map((c) => `${c.new.panel_title || c.new.title}: ${c.fields.join(", ")}`).slice(0, 3).join("; ")})` : ""} ·{" "}
                {diff.removed.length} removed{diff.removed.length ? ` (${diff.removed.map((x) => x.panel_title || x.title).slice(0, 4).join(", ")})` : ""}
                {diff.applied ? `. Applied as v${diff.version}.` : "."}</>
            )}
          </p>
        ) : null}
      </Card>
    </div>
  );
}
