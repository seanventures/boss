"use client";
/**
 * The management dashboard (SPEC §8.1): headline tiles, then one-series bar lists for inflow,
 * aging, the alert→case→SAR funnel, case outcomes and SLA by queue. Each bar is labelled with
 * its value in text (no colour-only reading); each tile links to the list behind it.
 */
import { useState } from "react";

import type { Bucket, Dashboard as Data } from "../lib/api/types";
import { useApp, useLoad } from "../lib/app-context";
import { Empty, Failed, Loading, Tip } from "./ui";

export function Dashboard() {
  const { api } = useApp();
  const [range, setRange] = useState({ from: "2026-12-01", to: "2026-12-30", queue_id: "" });
  const queues = useLoad(() => api.queues(), "dash-queues");
  const load = useLoad(() => api.dashboard({ ...range, queue_id: range.queue_id || undefined }), JSON.stringify(range));
  return (
    <section className="cm-page" aria-labelledby="dash-title">
      <div className="cm-page-head">
        <h1 id="dash-title">Dashboard</h1>
        <a className="cm-link" href={`/v1/packs/case-mgmt/dashboard.csv?${new URLSearchParams({ from: range.from, to: range.to })}`} download>Export CSV</a>
      </div>
      <form className="cm-filters" aria-label="Dashboard filters" onSubmit={(e) => e.preventDefault()}>
        <label>From<input type="date" value={range.from} onChange={(e) => setRange((r) => ({ ...r, from: e.target.value }))} /></label>
        <label>To<input type="date" value={range.to} onChange={(e) => setRange((r) => ({ ...r, to: e.target.value }))} /></label>
        <label>Queue
          <select value={range.queue_id} onChange={(e) => setRange((r) => ({ ...r, queue_id: e.target.value }))}>
            <option value="">All</option>
            {queues.status === "ready" && queues.data.map((q) => <option key={q.queue_id} value={q.queue_id}>{q.name}</option>)}
          </select>
        </label>
      </form>
      {load.status === "loading" && <Loading what="metrics" />}
      {load.status === "error" && <Failed message={load.message} onRetry={load.reload} />}
      {load.status === "ready" && <Body d={load.data} />}
    </section>
  );
}

function Body({ d }: { d: Data }) {
  if (!d.tiles.length && !d.inflow.length) return <Empty>No activity in this range.</Empty>;
  return (
    <>
      <ul className="cm-tiles">
        {d.tiles.map((t) => (
          <li key={t.key}>
            <a className="cm-tile" href={t.link}>
              <span className="cm-tile-label">{t.label} <Tip text={t.hint}><span aria-hidden="true" className="cm-i">i</span></Tip></span>
              <span className="cm-tile-value">{t.value}</span>
            </a>
          </li>
        ))}
      </ul>
      <div className="cm-charts">
        <Bars title="Alert inflow by type" data={d.inflow} />
        <Bars title="Open alert aging" data={d.aging} />
        <Bars title="Alerts → cases → SARs" data={d.funnel} />
        <Bars title="Case outcomes" data={d.outcomes} />
        <section className="cm-card" aria-labelledby="sla-q">
          <h2 id="sla-q" className="cm-h3">SLA met by queue</h2>
          <table className="cm-table cm-compact">
            <thead><tr><th scope="col">Queue</th><th scope="col" className="cm-num">Met</th><th scope="col" className="cm-num">Breaches</th></tr></thead>
            <tbody>
              {d.sla_by_queue.map((q) => (
                <tr key={q.queue}><td>{q.queue}</td><td className="cm-num">{q.attainment_pct.toFixed(1)}%</td><td className="cm-num">{q.breaches}</td></tr>
              ))}
            </tbody>
          </table>
        </section>
      </div>
    </>
  );
}

function Bars({ title, data }: { title: string; data: Bucket[] }) {
  const max = Math.max(1, ...data.map((b) => b.value));
  const id = `bars-${title.replace(/\W+/g, "-").toLowerCase()}`;
  return (
    <section className="cm-card" aria-labelledby={id}>
      <h2 id={id} className="cm-h3">{title}</h2>
      {!data.length ? <Empty>No data.</Empty> : (
        <dl className="cm-bars">
          {data.map((b) => (
            <div key={b.label} className="cm-bar-row" title={`${b.label}: ${b.value.toLocaleString("en-US")}`}>
              <dt>{b.label}</dt>
              <dd>
                <span className="cm-bar" style={{ width: `${(b.value / max) * 100}%` }} aria-hidden="true" />
                <span className="cm-bar-value">{b.value.toLocaleString("en-US")}</span>
              </dd>
            </div>
          ))}
        </dl>
      )}
    </section>
  );
}
