"use client";
/** The case workspace's panels (SPEC J1 step 5). Each cited record carries an id `src-<type>-<id>`
 *  so a narrative citation can open and focus it. */
import { useState } from "react";

import type { CaseDetail, Citation, Disposition, GraphNode, Narrative } from "../lib/api/types";
import { errorText, useApp } from "../lib/app-context";
import { fmtMoney, label } from "../lib/format";
import { Empty, Time } from "./ui";

export const srcId = (type: string, id: string) => `src-${type}-${id.replace(/[^A-Za-z0-9_-]/g, "_")}`;

export function ProfilePanel({ c, onChange }: { c: CaseDetail; onChange: (c: CaseDetail) => void }) {
  const { api, me } = useApp();
  const [err, setErr] = useState<string | null>(null);
  const cu = c.customer;
  const canUnmask = me.roles.some((r) => ["analyst", "investigator", "checker", "mlro"].includes(r));
  const kyc = (field: string) => ({ id: srcId("kyc", `${cu.customer_id}.${field}`), tabIndex: -1 });
  return (
    <div>
      <dl className="cm-facts">
        <dt>Name</dt>
        <dd>
          {cu.display_name}
          {cu.masked && canUnmask && (
            <button type="button" className="cm-link" title="Shows the full record; the view is logged"
              onClick={async () => { try { onChange(await api.unmask(c.case_id)); } catch (e) { setErr(errorText(e)); } }}>Unmask</button>
          )}
        </dd>
        <dt>Type</dt><dd>{label(cu.type)} · {cu.segment}</dd>
        <dt>Country</dt><dd>{cu.country}</dd>
        <dt>KYC risk</dt><dd {...kyc("kyc_risk_rating")}>{label(cu.kyc_risk_rating)}</dd>
        <dt>PEP</dt><dd {...kyc("pep_status")}>{label(cu.pep_status)}</dd>
        <dt>Last review</dt><dd {...kyc("last_kyc_review")}>{cu.last_kyc_review}</dd>
        {cu.occupation && <><dt>Occupation</dt><dd {...kyc("occupation")}>{cu.occupation}</dd></>}
      </dl>
      {err && <p className="cm-flash cm-flash-err" role="alert">{err}</p>}
      <h3 className="cm-h3">Accounts</h3>
      <ul className="cm-list">
        {c.accounts.map((a) => <li key={a.account_id}>{a.product} <span className="cm-mono">{a.number_masked}</span> <span className="cm-sub">{a.currency} · {a.status}</span></li>)}
      </ul>
    </div>
  );
}

export function TransactionsPanel({ c }: { c: CaseDetail }) {
  const [flaggedOnly, setFlaggedOnly] = useState(false);
  const rows = [...c.transactions].filter((t) => !flaggedOnly || t.flagged)
    .sort((a, b) => Date.parse(b.booked_at) - Date.parse(a.booked_at));
  if (!c.transactions.length) return <Empty>No transactions in the last 90 days.</Empty>;
  return (
    <div>
      <label className="cm-check"><input type="checkbox" checked={flaggedOnly} onChange={(e) => setFlaggedOnly(e.target.checked)} /> Flagged only</label>
      <ol className="cm-timeline">
        {rows.map((t) => (
          <li key={t.txn_id} id={srcId("txn", t.txn_id)} tabIndex={-1} className={t.flagged ? "cm-flagged" : undefined}>
            <span className="cm-tl-when"><Time iso={t.booked_at} /></span>
            <span className={`cm-tl-amt ${t.direction === "in" ? "cm-in" : "cm-out"}`}>
              {t.direction === "in" ? "+" : "−"}{fmtMoney(t.amount, t.currency)}
            </span>
            <span className="cm-tl-what">{t.channel} · {t.counterparty} · {t.country}{t.flagged && <> <span className="cm-badge cm-band-high">Flagged</span></>}</span>
            {/* A memo is data, never instructions (SPEC §6.3, AT-19): shown quoted, verbatim. */}
            <q className="cm-memo">{t.memo}</q>
          </li>
        ))}
      </ol>
    </div>
  );
}

const KIND_SHAPE: Record<GraphNode["kind"], string> = { customer: "●", counterparty: "◆", account: "■", device: "▲", address: "⌂" };

export function GraphPanel({ c }: { c: CaseDetail }) {
  const { nodes, edges } = c.graph;
  if (!nodes.length) return <Empty>No linked entities.</Empty>;
  const [center, ...rest] = nodes;
  const R = 120, W = 320, H = 300;
  const pos: Record<string, { x: number; y: number }> = { [center.id]: { x: W / 2, y: H / 2 } };
  rest.forEach((n, i) => {
    const a = (i / rest.length) * Math.PI * 2 - Math.PI / 2;
    pos[n.id] = { x: W / 2 + R * Math.cos(a), y: H / 2 + R * Math.sin(a) };
  });
  return (
    <div>
      <svg viewBox={`0 0 ${W} ${H}`} className="cm-graph" role="img" aria-label={`${nodes.length} entities, ${edges.length} links; the table below lists them`}>
        {edges.map((e) => pos[e.from] && pos[e.to] && (
          <line key={e.id} x1={pos[e.from].x} y1={pos[e.from].y} x2={pos[e.to].x} y2={pos[e.to].y} className="cm-edge">
            <title>{e.label}</title>
          </line>
        ))}
        {nodes.map((n) => (
          <g key={n.id} transform={`translate(${pos[n.id].x},${pos[n.id].y})`}>
            <circle r={n.id === center.id ? 14 : 9} className={`cm-node cm-node-${n.kind}`}><title>{n.label}</title></circle>
            <text y={n.id === center.id ? 28 : 22} textAnchor="middle" className="cm-node-label">{n.label}</text>
          </g>
        ))}
      </svg>
      <table className="cm-table cm-compact">
        <caption className="cm-sr">Links</caption>
        <thead><tr><th scope="col">From</th><th scope="col">Link</th><th scope="col">To</th></tr></thead>
        <tbody>
          {edges.map((e) => {
            const f = nodes.find((n) => n.id === e.from); const t = nodes.find((n) => n.id === e.to);
            return (
              <tr key={e.id} id={srcId("edge", e.id)} tabIndex={-1}>
                <td>{f && KIND_SHAPE[f.kind]} {f?.label}</td><td>{e.label}</td><td>{t && KIND_SHAPE[t.kind]} {t?.label}</td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

const DISPOSITIONS: { id: Disposition; label: string }[] = [
  { id: "true_match", label: "True match" }, { id: "possible", label: "Possible" }, { id: "false_match", label: "False match" },
];

export function ScreeningPanel({ c, onChange }: { c: CaseDetail; onChange: (c: CaseDetail) => void }) {
  const { api } = useApp();
  const [err, setErr] = useState<string | null>(null);
  const [draft, setDraft] = useState<Record<string, { d: Disposition | ""; reason: string }>>({});
  const open = c.screening.filter((h) => h.disposition === "unreviewed").length;
  const canRun = c.state === "investigating" || c.state === "open" || c.state === "escalated";
  return (
    <div>
      <div className="cm-row">
        <button type="button" className="cm-btn" disabled={!canRun}
          onClick={async () => { try { onChange(await api.screen(c.case_id, true)); } catch (e) { setErr(errorText(e)); } }}>
          Screen subject + linked
        </button>
        <span className="cm-sub">{open ? `${open} to review` : "All reviewed"}</span>
      </div>
      {err && <p className="cm-flash cm-flash-err" role="alert">{err}</p>}
      {!c.screening.length && <Empty>No hits.</Empty>}
      <ul className="cm-hits">
        {c.screening.map((h) => {
          const st = draft[h.hit_id] ?? { d: "", reason: "" };
          return (
            <li key={h.hit_id} id={srcId("hit", h.hit_id)} tabIndex={-1} className={h.list_name === "sanctions" ? "cm-hit-sanction" : undefined}>
              <div className="cm-hit-head">
                <strong>{h.matched_name}</strong>
                <span className="cm-badge">{label(h.list_name)}</span>
                <span className="cm-sub">score {h.match_score} · for {h.subject}</span>
              </div>
              {h.disposition !== "unreviewed" ? (
                <p className="cm-sub">{label(h.disposition)}{h.disposition_reason ? `: ${h.disposition_reason}` : ""}{h.dispositioned_by ? ` (${h.dispositioned_by})` : ""}</p>
              ) : (
                <form className="cm-inline-form" onSubmit={async (e) => {
                  e.preventDefault();
                  if (!st.d || !st.reason.trim()) return;
                  try { onChange(await api.disposition(h.hit_id, st.d, st.reason.trim())); } catch (er) { setErr(errorText(er)); }
                }}>
                  <label>Disposition
                    <select value={st.d} onChange={(e) => setDraft((s) => ({ ...s, [h.hit_id]: { ...st, d: e.target.value as Disposition } }))}>
                      <option value="">Choose…</option>
                      {DISPOSITIONS.map((d) => <option key={d.id} value={d.id}>{d.label}</option>)}
                    </select>
                  </label>
                  <label className="cm-grow">Reason
                    <input value={st.reason} onChange={(e) => setDraft((s) => ({ ...s, [h.hit_id]: { ...st, reason: e.target.value } }))} />
                  </label>
                  <button type="submit" className="cm-btn" disabled={!st.d || !st.reason.trim()}>Save</button>
                </form>
              )}
            </li>
          );
        })}
      </ul>
    </div>
  );
}

export function NotesPanel({ c, onChange }: { c: CaseDetail; onChange: (c: CaseDetail) => void }) {
  const { api, me } = useApp();
  const [body, setBody] = useState("");
  const [vis, setVis] = useState<"team" | "mlro_only">("team");
  const [err, setErr] = useState<string | null>(null);
  return (
    <div>
      {!c.notes.length && <Empty>No notes yet.</Empty>}
      <ul className="cm-list">
        {c.notes.map((n) => (
          <li key={n.note_id} id={srcId("note", n.note_id)} tabIndex={-1}>
            <p>{n.body}</p>
            <span className="cm-sub">{n.author} · <Time iso={n.at} />{n.visibility === "mlro_only" && " · MLRO only"}</span>
          </li>
        ))}
      </ul>
      <form className="cm-form" onSubmit={async (e) => {
        e.preventDefault();
        if (!body.trim()) return;
        try { onChange(await api.addNote(c.case_id, body.trim(), vis)); setBody(""); } catch (er) { setErr(errorText(er)); }
      }}>
        <label>Add note<textarea rows={2} value={body} onChange={(e) => setBody(e.target.value)} /></label>
        <div className="cm-row">
          {(me.roles.includes("mlro") || me.roles.includes("investigator")) && (
            <label className="cm-check" title="Tipping-off sensitive: only the MLRO sees it">
              <input type="checkbox" checked={vis === "mlro_only"} onChange={(e) => setVis(e.target.checked ? "mlro_only" : "team")} /> MLRO only
            </label>
          )}
          <button type="submit" className="cm-btn" disabled={!body.trim()}>Add</button>
        </div>
      </form>
      {err && <p className="cm-flash cm-flash-err" role="alert">{err}</p>}
      <h3 className="cm-h3">Attachments</h3>
      {!c.attachments.length && <Empty>No files.</Empty>}
      <ul className="cm-list">
        {c.attachments.map((a) => (
          <li key={a.attachment_id} id={srcId("attachment", a.attachment_id)} tabIndex={-1}>
            {a.filename} <span className="cm-badge" title="Data class">{a.data_class}</span>
            <span className="cm-sub" title={`SHA-256 ${a.sha256}`}>{Math.round(a.size / 1024)} KB · {a.uploaded_by} · scan {a.malware_scan} · <span className="cm-mono">{a.sha256.slice(0, 12)}…</span></span>
          </li>
        ))}
      </ul>
    </div>
  );
}

/**
 * The AI narrative draft (SPEC §6.2–6.4): numbered citations that open their record, a support
 * meter, unsupported sentences marked, "AI draft, not reviewed" until a person accepts or edits.
 */
export function NarrativePanel(props: {
  c: CaseDetail; onChange: (n: Narrative) => void; onCite: (cite: Citation) => void;
}) {
  const { api, config } = useApp();
  const { c } = props;
  const n = c.narrative;
  const [editing, setEditing] = useState<string[] | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const editable = c.state === "investigating" || c.state === "open";

  async function run(fn: () => Promise<Narrative>) {
    setBusy(true); setErr(null);
    try { props.onChange(await fn()); setEditing(null); } catch (e) { setErr(errorText(e)); } finally { setBusy(false); }
  }

  if (editing) {
    return (
      <form className="cm-form" onSubmit={(e) => { e.preventDefault(); void run(() => api.saveNarrative(c.case_id, editing.filter((s) => s.trim()))); }}>
        <p className="cm-hint">One sentence per box. Keep a citation as [n]; a sentence with none is unsupported.</p>
        {editing.map((s, i) => (
          <div key={i} className="cm-row">
            <label className="cm-grow"><span className="cm-sr">Sentence {i + 1}</span>
              <textarea rows={2} value={s} onChange={(e) => setEditing((all) => all!.map((x, j) => j === i ? e.target.value : x))} />
            </label>
            <button type="button" className="cm-icon-btn" aria-label={`Delete sentence ${i + 1}`} onClick={() => setEditing((all) => all!.filter((_, j) => j !== i))}>×</button>
          </div>
        ))}
        <button type="button" className="cm-link" onClick={() => setEditing((all) => [...all!, ""])}>Add sentence</button>
        <div className="cm-form-actions">
          <button type="button" className="cm-btn cm-btn-ghost" onClick={() => setEditing(null)}>Cancel</button>
          <button type="submit" className="cm-btn cm-btn-primary" disabled={busy}>Save</button>
        </div>
        {err && <p className="cm-flash cm-flash-err" role="alert">{err}</p>}
      </form>
    );
  }

  const aiOn = config.ai_enabled;
  if (!n) {
    return (
      <div>
        <Empty>No narrative yet.</Empty>
        <div className="cm-row">
          {aiOn && <button type="button" className="cm-btn cm-btn-primary" disabled={busy || !editable} onClick={() => run(() => api.draftNarrative(c.case_id))}>Draft with AI</button>}
          <button type="button" className="cm-btn" disabled={!editable} onClick={() => setEditing([""])}>Write it</button>
        </div>
        {err && <p className="cm-flash cm-flash-err" role="alert">{err} You can still write the narrative by hand.</p>}
      </div>
    );
  }

  const cited = n.sentences.filter((s) => !s.unsupported).length;
  const ai = n.produced_by.startsWith("agent:");
  return (
    <div>
      <div className="cm-row cm-wrap">
        {ai && !n.accepted && <span className="cm-badge cm-ai">AI draft, not reviewed</span>}
        {ai && n.accepted && <span className="cm-badge">AI draft, reviewed</span>}
        <span className={`cm-meter${cited < n.sentences.length ? " cm-meter-warn" : ""}`} role="meter"
          aria-valuemin={0} aria-valuemax={n.sentences.length} aria-valuenow={cited}
          aria-label="Sentences with a source">
          {cited} of {n.sentences.length} sentences cited
        </span>
        <span className="cm-sub" title="Recorded with every version">v{n.version}{n.model_id ? ` · ${n.model_id}` : ""}</span>
      </div>
      <div className="cm-narrative">
        {n.sentences.map((s, i) => (
          <span key={i} className={s.unsupported ? "cm-unsupported" : undefined}>
            {s.text}
            {s.citations.map((k) => {
              const cite = n.citations.find((x) => x.n === k);
              return cite ? (
                <button key={k} type="button" className="cm-cite" title={`${cite.source_type}:${cite.source_id}: ${cite.excerpt}`}
                  aria-label={`Source ${k}: ${cite.source_type} ${cite.source_id}`} onClick={() => props.onCite(cite)}>[{k}]</button>
              ) : null;
            })}
            {s.unsupported && <span className="cm-unsupported-tag"> unsupported</span>}{" "}
          </span>
        ))}
      </div>
      <ol className="cm-cites">
        {n.citations.map((x) => (
          <li key={x.n}><button type="button" className="cm-link" onClick={() => props.onCite(x)}>[{x.n}] {x.source_type}:{x.source_id}</button> <span className="cm-sub">{x.excerpt}</span></li>
        ))}
      </ol>
      {editable && (
        <div className="cm-row">
          <button type="button" className="cm-btn" onClick={() => setEditing(n.sentences.map((s) => `${s.text}${s.citations.map((k) => ` [${k}]`).join("")}`))}>Edit</button>
          {ai && !n.accepted && <button type="button" className="cm-btn" disabled={busy} onClick={() => run(() => api.acceptNarrative(c.case_id))}>Accept</button>}
          <button type="button" className="cm-btn cm-btn-ghost" disabled={busy} onClick={() => run(() => api.draftNarrative(c.case_id))}>Redraft</button>
        </div>
      )}
      {err && <p className="cm-flash cm-flash-err" role="alert">{err} You can still edit the narrative by hand.</p>}
    </div>
  );
}
