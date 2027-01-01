"use client";
/**
 * The SAR/STR draft editor (SPEC J1 step 8): the MLRO edits the generated fields, marks it
 * ready, exports the filing file, then records the external reference. v1 never transmits.
 * A viewer who may not know a SAR exists gets the same "not found" as a missing case (AT-16).
 */
import { useState } from "react";

import type { SarReport } from "../lib/api/types";
import { errorText, useApp, useLoad } from "../lib/app-context";
import { label } from "../lib/format";
import { Empty, Failed, Loading } from "./ui";

export function SarEditor({ caseId }: { caseId: string }) {
  const { api } = useApp();
  const load = useLoad(() => api.sar(caseId), `sar-${caseId}`);
  if (load.status === "loading") return <Loading what="the report" />;
  if (load.status === "error") return <Failed message={load.message} onRetry={load.reload} />;
  if (!load.data) return <Empty>Not found.</Empty>;
  return <Editor caseId={caseId} sar={load.data} onChange={load.set} />;
}

function Editor({ caseId, sar, onChange }: { caseId: string; sar: SarReport; onChange: (s: SarReport) => void }) {
  const { api, me } = useApp();
  const [values, setValues] = useState<Record<string, string>>(() => Object.fromEntries(sar.fields.map((f) => [f.key, f.value])));
  const [ref, setRef] = useState("");
  const [filedOn, setFiledOn] = useState("");
  const [msg, setMsg] = useState<{ kind: "ok" | "err"; text: string } | null>(null);
  const isMlro = me.roles.includes("mlro");
  const editable = isMlro && sar.state === "draft";
  const missing = sar.fields.filter((f) => f.required && !values[f.key]?.trim()).map((f) => f.label);
  const dirty = sar.fields.some((f) => f.value !== values[f.key]);

  async function run(fn: () => Promise<unknown>, ok: string) {
    setMsg(null);
    try { await fn(); setMsg({ kind: "ok", text: ok }); } catch (e) { setMsg({ kind: "err", text: errorText(e) }); }
  }
  const save = () => run(async () => onChange(await api.saveSar(sar.sar_id, values)), "Saved");
  const markReady = () => run(async () => {
    if (dirty) onChange(await api.saveSar(sar.sar_id, values));
    await api.transitionCase(caseId, "mark_ready");
    onChange({ ...sar, fields: sar.fields.map((f) => ({ ...f, value: values[f.key] })), state: "ready" });
  }, "Marked ready to file");
  const record = () => run(async () => {
    await api.transitionCase(caseId, "record_filing", { external_ref: ref.trim(), filed_at: filedOn });
    onChange({ ...sar, state: "filed", external_ref: ref.trim(), filed_at: filedOn });
  }, "Filing recorded");

  return (
    <section className="cm-page" aria-labelledby="sar-title">
      <div className="cm-page-head">
        <h1 id="sar-title">SAR <span className="cm-mono">{sar.sar_id}</span></h1>
        <span className="cm-badge cm-state">{label(sar.state)}</span>
        <span className="cm-sub" title="Jurisdiction template">{sar.template}</span>
        <a className="cm-link" href={`/cases/${caseId}`}>Back to {caseId}</a>
      </div>
      {!isMlro && <p className="cm-hint">Read only: the MLRO edits and files.</p>}
      <form className="cm-form cm-sar" onSubmit={(e) => { e.preventDefault(); if (editable) void save(); }}>
        {sar.fields.map((f) => (
          <label key={f.key}>
            <span>{f.label}{f.required && <span aria-hidden="true"> *</span>}
              {f.source && <span className="cm-sub" title="Prefilled from this record"> · {f.source}</span>}</span>
            {f.multiline
              ? <textarea rows={6} required={f.required} readOnly={!editable} value={values[f.key] ?? ""} onChange={(e) => setValues((v) => ({ ...v, [f.key]: e.target.value }))} />
              : <input required={f.required} readOnly={!editable} value={values[f.key] ?? ""} onChange={(e) => setValues((v) => ({ ...v, [f.key]: e.target.value }))} />}
          </label>
        ))}
        {editable && missing.length > 0 && <p className="cm-why">Missing: {missing.join(", ")}</p>}
        {editable && (
          <div className="cm-form-actions">
            <button type="submit" className="cm-btn" disabled={!dirty}>Save</button>
            <button type="button" className="cm-btn cm-btn-primary" disabled={missing.length > 0} onClick={markReady}>Ready to file</button>
          </div>
        )}
      </form>

      {isMlro && sar.state === "ready" && (
        <section className="cm-card" aria-labelledby="file-title">
          <h2 id="file-title" className="cm-h3">File it</h2>
          <p className="cm-hint">Export the filing file, submit it to the regulator yourself, then record the reference here.</p>
          <div className="cm-row cm-wrap">
            <a className="cm-btn" href={`/v1/packs/case-mgmt/sar/${sar.sar_id}/export?format=json`} download>Export JSON</a>
            <a className="cm-btn" href={`/v1/packs/case-mgmt/sar/${sar.sar_id}/export?format=pdf`} download>Export PDF</a>
          </div>
          <form className="cm-form" onSubmit={(e) => { e.preventDefault(); if (ref.trim() && filedOn) void record(); }}>
            <label>External reference<input required value={ref} onChange={(e) => setRef(e.target.value)} /></label>
            <label>Filed on<input type="date" required value={filedOn} onChange={(e) => setFiledOn(e.target.value)} /></label>
            <div className="cm-form-actions"><button type="submit" className="cm-btn cm-btn-primary" disabled={!ref.trim() || !filedOn}>Record filing</button></div>
          </form>
        </section>
      )}
      {sar.state === "filed" && <p className="cm-flash">Filed · ref <span className="cm-mono">{sar.external_ref}</span>{sar.filed_at ? ` · ${sar.filed_at.slice(0, 10)}` : ""}</p>}
      <div aria-live="polite" className="cm-flash-slot">
        {msg && <p className={msg.kind === "ok" ? "cm-flash" : "cm-flash cm-flash-err"} role={msg.kind === "err" ? "alert" : undefined}>{msg.text}</p>}
      </div>
    </section>
  );
}
