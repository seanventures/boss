"use client";

/**
 * SIGNALS (DESIGN §5, §9): the signal sets tasks watch, each imported from a Grafana dashboard
 * (panels → signals with a kind, a direction and a detector set) and re-importable: a re-import
 * shows what changed (added, changed, removed panels) and applies only when a person says so.
 */
import React, { useState } from "react";
import { ArrowsClockwise, Check, Plus } from "@phosphor-icons/react";

import { Empty, Skeleton } from "../infra/kit";
import { shortDate, signalSetUrl, signalSetsUrl, type SignalDiff, type SignalDraft, type SignalSet } from "../../lib/vigil";
import { Btn, Card, Pill, ReadError, useVigilRead } from "./kit";
import { vgWrite } from "./write";

const DIRECTION: Record<string, string> = { up_bad: "higher is bad", down_bad: "lower is bad", both: "both" };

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
            <thead><tr><th>Panel</th><th>Kind</th><th>Direction</th><th>Query</th></tr></thead>
            <tbody>
              {(ss.signals ?? []).map((x: SignalDraft) => (
                <tr key={x.id} data-testid={`vg-signal-${x.id}`}>
                  <td>{x.panel_title || x.title}{x.unit ? <div className="vg-s">{x.unit}</div> : null}</td>
                  <td><span className="vg-tags"><span className="vg-tag">{x.kind}{x.plane ? ` · ${x.plane}` : ""}</span>
                    {x.needs_review ? <Pill tone="warn" title={x.reasons.join("; ")}>needs you</Pill> : null}</span></td>
                  <td>{DIRECTION[x.direction] ?? x.direction}</td>
                  <td className="vg-mono vg-s" style={{ maxWidth: 360, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }} title={x.query}>{x.query}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </Card>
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
