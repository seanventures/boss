"use client";
/** The evidence pack preview (SPEC §7.2): versions, the 14 sections, the hash manifest, Verify. */
import { useState } from "react";

import type { EvidencePack, VerifyResult } from "../lib/api/types";
import { errorText, useApp, useLoad } from "../lib/app-context";
import { Empty, Failed, Loading, Time } from "./ui";

export function EvidencePreview({ caseId }: { caseId: string }) {
  const { api } = useApp();
  const load = useLoad(() => api.evidencePacks(caseId), `ep-${caseId}`);
  const [picked, setPicked] = useState<string | null>(null);
  if (load.status === "loading") return <Loading what="evidence packs" />;
  if (load.status === "error") return <Failed message={load.message} onRetry={load.reload} />;
  const packs = [...load.data].sort((a, b) => b.version - a.version);
  return (
    <section className="cm-page" aria-labelledby="ep-title">
      <div className="cm-page-head">
        <h1 id="ep-title">Evidence · <span className="cm-mono">{caseId}</span></h1>
        <a className="cm-link" href={`/cases/${caseId}`}>Back to case</a>
      </div>
      {!packs.length
        ? <Empty>No evidence pack yet. One is built when the case closes.</Empty>
        : (
          <>
            {packs.length > 1 && (
              <label>Version
                <select value={picked ?? packs[0].pack_id} onChange={(e) => setPicked(e.target.value)}>
                  {packs.map((p) => <option key={p.pack_id} value={p.pack_id}>v{p.version}{p.superseded_by ? " (superseded)" : ""}</option>)}
                </select>
              </label>
            )}
            <Pack pack={packs.find((p) => p.pack_id === picked) ?? packs[0]} />
          </>
        )}
    </section>
  );
}

function Pack({ pack }: { pack: EvidencePack }) {
  const { api } = useApp();
  const [result, setResult] = useState<VerifyResult | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  return (
    <div className="cm-ep">
      <dl className="cm-facts">
        <dt>Version</dt><dd>v{pack.version}{pack.superseded_by && <span className="cm-badge"> Superseded</span>}</dd>
        <dt>Built</dt><dd><Time iso={pack.built_at} /></dd>
        <dt>Manifest</dt><dd className="cm-mono cm-break" title="SHA-256 of manifest.json">{pack.manifest_sha256}</dd>
      </dl>
      <div className="cm-row cm-wrap">
        <a className="cm-btn" href={`/v1/packs/case-mgmt/evidence-packs/${pack.pack_id}/download`} download>Download zip</a>
        <button type="button" className="cm-btn cm-btn-primary" disabled={busy} onClick={async () => {
          setBusy(true); setErr(null);
          try { setResult(await api.verifyPack(pack.pack_id)); } catch (e) { setErr(errorText(e)); } finally { setBusy(false); }
        }}>Verify</button>
        <span aria-live="polite">
          {result && <span className={`cm-badge ${result.valid ? "cm-ok" : "cm-band-critical"}`}>{result.valid ? "✓ " : "✕ "}{result.detail}</span>}
        </span>
      </div>
      {err && <p className="cm-flash cm-flash-err" role="alert">{err}</p>}
      <div className="cm-ep-grid">
        <section aria-labelledby="ep-sections">
          <h2 id="ep-sections" className="cm-h3">evidence.pdf · {pack.sections.length} sections</h2>
          <ol className="cm-ep-sections">
            {pack.sections.map((s) => <li key={s.n}><strong>{s.title}</strong> <span className="cm-sub">{s.summary}</span></li>)}
          </ol>
        </section>
        <section aria-labelledby="ep-files">
          <h2 id="ep-files" className="cm-h3">Files</h2>
          <table className="cm-table cm-compact">
            <thead><tr><th scope="col">Path</th><th scope="col">SHA-256</th><th scope="col" className="cm-num">KB</th></tr></thead>
            <tbody>
              {pack.files.map((f) => (
                <tr key={f.path}><td className="cm-mono">{f.path}</td><td className="cm-mono" title={f.sha256}>{f.sha256.slice(0, 16)}…</td><td className="cm-num">{Math.round(f.size / 1024)}</td></tr>
              ))}
            </tbody>
          </table>
        </section>
      </div>
    </div>
  );
}
