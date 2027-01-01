"use client";
/**
 * The alert queue (SPEC J1 steps 3–4, §5.1): queues with their load, filters, SLA badges,
 * claim/release, close as false positive, promote. Sorted by SLA remaining, then risk.
 * Keyboard triage (§11): J/K move, C claim, F false positive, P promote.
 */
import { useEffect, useMemo, useState } from "react";

import type { Alert, AlertFilters, AlertState, AlertType, RiskBand } from "../lib/api/types";
import { useApp, useLoad, errorText } from "../lib/app-context";
import { fmtMoney, label } from "../lib/format";
import { BAND_ORDER } from "../lib/rules";
import { BandBadge, Dialog, Empty, Failed, Loading, SlaBadge, Tip } from "./ui";

const TYPES: { id: AlertType; label: string }[] = [
  { id: "aml_tm", label: "AML" }, { id: "fraud_card", label: "Card fraud" },
  { id: "fraud_payment", label: "Payment fraud" }, { id: "kyc_review", label: "KYC" },
  { id: "screening", label: "Screening" },
];

const OPEN_STATES: AlertState[] = ["new", "queued", "in_triage", "pending_fp_approval"];

export function AlertQueue(props: { initial?: AlertFilters; onOpenCase?: (caseId: string) => void }) {
  const { api, me, config } = useApp();
  const [filters, setFilters] = useState<AlertFilters>(props.initial ?? { state: "open" });
  const [cursor, setCursor] = useState(0);
  const [fpFor, setFpFor] = useState<Alert | null>(null);
  const [msg, setMsg] = useState<{ kind: "ok" | "err"; text: string } | null>(null);
  const queues = useLoad(() => api.queues(), "queues");
  const alerts = useLoad(() => api.alerts(filters), JSON.stringify(filters));

  const rows = useMemo(() => alerts.status !== "ready" ? [] : [...alerts.data.items].sort((a, b) =>
    Date.parse(a.sla_due_at) - Date.parse(b.sla_due_at) || BAND_ORDER[a.risk_band] - BAND_ORDER[b.risk_band]
    || b.risk_score - a.risk_score), [alerts]);

  const canWork = me.roles.some((r) => r === "analyst" || r === "investigator");
  const canCheck = me.roles.some((r) => r === "checker" || r === "mlro");
  const openCase = props.onOpenCase ?? ((id: string) => { window.location.href = `/cases/${id}`; });

  async function act(_a: Alert, run: () => Promise<Alert>, done: string) {
    setMsg(null);
    try {
      const next = await run();
      setMsg({ kind: "ok", text: done });
      if (next.state === "promoted" && next.case_id) openCase(next.case_id);
      alerts.reload();
      queues.reload();
    } catch (e) {
      setMsg({ kind: "err", text: errorText(e) });
    }
  }
  const claim = (a: Alert) => act(a, () => api.transitionAlert(a.alert_id, "claim"), `${a.alert_id} claimed`);
  const release = (a: Alert) => act(a, () => api.transitionAlert(a.alert_id, "release"), `${a.alert_id} released`);
  const promote = (a: Alert) => act(a, () => api.transitionAlert(a.alert_id, "promote"), `${a.alert_id} promoted`);
  const approveFp = (a: Alert) => act(a, () => api.transitionAlert(a.alert_id, "approve"), `${a.alert_id} closed`);

  useEffect(() => {
    function onKey(e: KeyboardEvent) {
      const t = e.target as HTMLElement | null;
      if (fpFor || e.metaKey || e.ctrlKey || e.altKey) return;
      if (t && /^(INPUT|SELECT|TEXTAREA)$/.test(t.tagName)) return;
      const a = rows[cursor];
      const k = e.key.toLowerCase();
      if (k === "j") setCursor((c) => Math.min(rows.length - 1, c + 1));
      else if (k === "k") setCursor((c) => Math.max(0, c - 1));
      else if (!a || !canWork) return;
      else if (k === "c" && a.state === "queued") void claim(a);
      else if (k === "f" && a.state === "in_triage" && a.assignee_id === me.user_id) setFpFor(a);
      else if (k === "p" && a.state === "in_triage" && a.assignee_id === me.user_id) void promote(a);
    }
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  });

  const set = (patch: Partial<AlertFilters>) => { setCursor(0); setFilters((f) => ({ ...f, ...patch })); };

  return (
    <section aria-labelledby="q-title" className="cm-page">
      <div className="cm-page-head">
        <h1 id="q-title">Alert queue</h1>
        <Tip text="J/K move, C claim, F close as false positive, P promote">
          <span className="cm-kbd-hint">Keys</span>
        </Tip>
      </div>

      <div className="cm-queues" role="group" aria-label="Queues">
        <button type="button" className="cm-queue" aria-pressed={!filters.queue_id} onClick={() => set({ queue_id: undefined })}>
          <span className="cm-queue-name">All queues</span>
        </button>
        {queues.status === "ready" && queues.data.map((q) => (
          <button key={q.queue_id} type="button" className="cm-queue" aria-pressed={filters.queue_id === q.queue_id}
            onClick={() => set({ queue_id: q.queue_id })}
            title={`Oldest ${q.oldest_age_hours} h · clears ${q.clearance_per_hour}/h`}>
            <span className="cm-queue-name">{q.name}</span>
            <span className="cm-queue-stats">
              <span>{q.open_count} open</span>
              {q.breaching_4h > 0 && <span className="cm-warn-text">{q.breaching_4h} breach &lt; 4 h</span>}
            </span>
          </button>
        ))}
        {queues.status === "error" && <Failed message={queues.message} onRetry={queues.reload} />}
      </div>

      <form className="cm-filters" role="search" aria-label="Filter alerts" onSubmit={(e) => e.preventDefault()}>
        <label>State
          <select value={filters.state ?? ""} onChange={(e) => set({ state: (e.target.value || undefined) as AlertFilters["state"] })}>
            <option value="open">Open</option>
            <option value="">Any</option>
            {[...OPEN_STATES, "closed_fp", "promoted"].map((s) => <option key={s} value={s}>{label(s)}</option>)}
          </select>
        </label>
        <label>Risk
          <select value={filters.band ?? ""} onChange={(e) => set({ band: (e.target.value || undefined) as RiskBand })}>
            <option value="">Any</option>
            {(["critical", "high", "medium", "low"] as RiskBand[]).map((b) => <option key={b} value={b}>{label(b)}</option>)}
          </select>
        </label>
        <label>Type
          <select value={filters.type ?? ""} onChange={(e) => set({ type: (e.target.value || undefined) as AlertType })}>
            <option value="">Any</option>
            {TYPES.map((t) => <option key={t.id} value={t.id}>{t.label}</option>)}
          </select>
        </label>
        <label>Owner
          <select value={filters.assignee ?? ""} onChange={(e) => set({ assignee: (e.target.value || undefined) as AlertFilters["assignee"] })}>
            <option value="">Anyone</option>
            <option value="me">Mine</option>
            <option value="unassigned">Unassigned</option>
          </select>
        </label>
        <label className="cm-grow">Search
          <input type="search" placeholder="Alert ID or subject" value={filters.q ?? ""} onChange={(e) => set({ q: e.target.value || undefined })} />
        </label>
      </form>

      <div aria-live="polite" className="cm-flash-slot">
        {msg && <p className={msg.kind === "ok" ? "cm-flash" : "cm-flash cm-flash-err"} role={msg.kind === "err" ? "alert" : undefined}>{msg.text}</p>}
      </div>

      {alerts.status === "loading" && <Loading what="alerts" />}
      {alerts.status === "error" && <Failed message={alerts.message} onRetry={alerts.reload} />}
      {alerts.status === "ready" && rows.length === 0 && (
        <Empty>No alerts match. <button type="button" className="cm-link" onClick={() => set({ state: "open", band: undefined, type: undefined, assignee: undefined, q: undefined })}>Clear filters</button></Empty>
      )}
      {alerts.status === "ready" && rows.length > 0 && (
        <table className="cm-table cm-alerts">
          <caption className="cm-sr">{rows.length} alerts, soonest SLA first</caption>
          <thead>
            <tr><th scope="col">Alert</th><th scope="col">Subject</th><th scope="col">Risk</th><th scope="col">Amount</th><th scope="col">SLA</th><th scope="col">State</th><th scope="col">Owner</th><th scope="col"><span className="cm-sr">Actions</span></th></tr>
          </thead>
          <tbody>
            {rows.map((a, i) => {
              const mine = a.assignee_id === me.user_id;
              return (
                <tr key={a.alert_id} aria-selected={i === cursor} className={i === cursor ? "cm-cursor" : undefined} onClick={() => setCursor(i)}>
                  <td data-label="Alert"><span className="cm-mono">{a.alert_id}</span><span className="cm-sub">{TYPES.find((t) => t.id === a.type)?.label}{a.typology_ids.length ? ` · ${a.typology_ids.join(", ")}` : ""}</span></td>
                  <td data-label="Subject">{a.subject_display}</td>
                  <td data-label="Risk"><BandBadge band={a.risk_band} score={a.risk_score} /></td>
                  <td data-label="Amount" className="cm-num">{fmtMoney(a.amount_total, a.currency || config.base_currency)}</td>
                  <td data-label="SLA"><SlaBadge start={a.ingested_at} due={a.sla_due_at} breached={a.breached} /></td>
                  <td data-label="State">{label(a.state)}</td>
                  <td data-label="Owner">{a.assignee_display ?? <span className="cm-muted">—</span>}</td>
                  <td className="cm-actions-cell"><div className="cm-actions">
                    {canWork && a.state === "queued" && <button type="button" className="cm-btn" onClick={() => claim(a)}>Claim</button>}
                    {mine && a.state === "in_triage" && <>
                      <button type="button" className="cm-btn" onClick={() => setFpFor(a)} title="Close as false positive">Close FP</button>
                      <button type="button" className="cm-btn cm-btn-primary" onClick={() => promote(a)} title="Open a case from this alert">Promote</button>
                      <button type="button" className="cm-btn cm-btn-ghost" onClick={() => release(a)}>Release</button>
                    </>}
                    {canCheck && a.state === "pending_fp_approval" && (
                      mine
                        ? <button type="button" className="cm-btn" disabled title="You are the maker">Approve</button>
                        : <button type="button" className="cm-btn cm-btn-primary" onClick={() => approveFp(a)}>Approve</button>
                    )}
                    {a.case_id && <a className="cm-link" href={`/cases/${a.case_id}`}>{a.case_id}</a>}
                  </div></td>
                </tr>
              );
            })}
          </tbody>
        </table>
      )}

      {fpFor && (
        <FpDialog alert={fpFor} onClose={() => setFpFor(null)} onSubmit={async (reason_code, note) => {
          const a = fpFor;
          setFpFor(null);
          await act(a, () => api.transitionAlert(a.alert_id, "close_fp", { reason_code, note }), `${a.alert_id} sent for FP close`);
        }} />
      )}
    </section>
  );
}

function FpDialog(props: { alert: Alert; onClose: () => void; onSubmit: (code: string, note: string) => void }) {
  const { config } = useApp();
  const codes = config.reason_codes.filter((c) => c.applies_to.includes("alert") && c.code.startsWith("FP-"));
  const [code, setCode] = useState("");
  const [note, setNote] = useState("");
  const needsChecker = props.alert.risk_band !== "low";
  return (
    <Dialog title={`Close ${props.alert.alert_id} as false positive`} onClose={props.onClose}>
      <form className="cm-form" onSubmit={(e) => { e.preventDefault(); if (code && note.trim()) props.onSubmit(code, note.trim()); }}>
        <label>Reason
          <select required value={code} onChange={(e) => setCode(e.target.value)}>
            <option value="">Choose…</option>
            {codes.map((c) => <option key={c.code} value={c.code}>{c.label}</option>)}
          </select>
        </label>
        <label>Note
          <textarea required rows={3} value={note} onChange={(e) => setNote(e.target.value)} />
        </label>
        <p className="cm-hint">{needsChecker ? "A checker approves this close." : "Low risk: closes without a checker."}</p>
        <div className="cm-form-actions">
          <button type="button" className="cm-btn cm-btn-ghost" onClick={props.onClose}>Cancel</button>
          <button type="submit" className="cm-btn cm-btn-primary" disabled={!code || !note.trim()}>{needsChecker ? "Send for approval" : "Close"}</button>
        </div>
      </form>
    </Dialog>
  );
}
