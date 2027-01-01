"use client";
/** One control: the obligations it maps to, how it is implemented, its evidence, the attestation
 * history (signer, checker, digest) and the audit trail. Admins and the lead assign the owner here. */
import { useState } from "react";

import { ApiError, type RegApi } from "../lib/api/client";
import { fmtDate, LEVEL_NAME, shortHash } from "../lib/format";
import { useLoad } from "../lib/use-load";
import { AttBadge, Failed, Heading, Loading, StatusBadge, Tip } from "./ui";

export function ControlDetailView({ api, controlId, canAssign, onBack }: {
  api: RegApi; controlId: string; canAssign: boolean; onBack: () => void;
}) {
  const detail = useLoad(() => api.control(controlId), controlId);
  const [owner, setOwner] = useState("");
  const [msg, setMsg] = useState<{ ok: boolean; text: string } | null>(null);

  if (detail.state === "loading") return <Loading what="the control" />;
  if (detail.state === "error") return <Failed message={detail.message} onRetry={detail.reload} />;
  const d = detail.data;

  async function assign(e: React.FormEvent) {
    e.preventDefault();
    if (!owner.trim()) { setMsg({ ok: false, text: "Name the owner." }); return; }
    try {
      await api.assignOwner(controlId, owner.trim());
      setMsg({ ok: true, text: `Owner set to ${owner.trim()}.` });
      setOwner("");
      detail.reload();
    } catch (err) {
      setMsg({ ok: false, text: err instanceof ApiError ? err.message : "Could not assign the owner." });
    }
  }

  return (
    <article aria-labelledby="ra-control-h" className="ra-detail">
      <button type="button" className="ra-btn ra-btn-ghost" onClick={onBack}>← Back</button>
      <Heading id="ra-control-h">{d.control.id} {d.control.name}</Heading>
      <dl className="ra-facts">
        <div><dt>Status</dt><dd><StatusBadge status={d.status} /></dd></div>
        <div><dt>Owner</dt><dd>{d.owner_id ?? <span className="ra-muted">None</span>}</dd></div>
        <div><dt>Cadence</dt><dd>{d.cadence}</dd></div>
        <div><dt>Four-eyes</dt><dd><Tip text="Maker-checker: a second person reviews each attestation">{d.maker_checker ? "Yes" : "No"}</Tip></dd></div>
      </dl>
      {d.control.description && <p>{d.control.description}</p>}

      {canAssign && (
        <form className="ra-form ra-form-row" onSubmit={assign} aria-label="Assign the owner">
          <label><span>New owner</span>
            <input value={owner} onChange={(e) => setOwner(e.target.value)} autoComplete="off" />
          </label>
          <button type="submit" className="ra-btn">Assign</button>
          {msg && <p role={msg.ok ? "status" : "alert"} className={msg.ok ? "ra-ok" : "ra-err"}>{msg.text}</p>}
        </form>
      )}

      <h2>Mapped obligations</h2>
      <ul className="ra-list">
        {d.obligations.map((o) => (
          <li key={o.obligation.id}>
            <span className="ra-mono">{o.obligation.citation}</span> {o.obligation.title}
            <span className="ra-muted"> · {o.obligation.regulation} {o.obligation.version}</span>
            {o.rationale && <div className="ra-muted">{o.rationale}</div>}
          </li>
        ))}
      </ul>

      <h2>Implementation</h2>
      {d.implementations.length === 0 ? <p className="ra-muted">None recorded.</p> : (
        <ul className="ra-list">
          {d.implementations.map((i) => (
            <li key={i.ref}><span className="ra-tag">{i.kind}</span> <span className="ra-mono ra-wrap">{i.ref}</span>
              {i.description && <div className="ra-muted">{i.description}</div>}</li>
          ))}
        </ul>
      )}

      <h2>Evidence</h2>
      {d.evidence.length === 0 ? <p className="ra-muted">No evidence yet.</p> : (
        <ul className="ra-list">
          {d.evidence.map((e) => (
            <li key={e.id}><span className="ra-tag">{e.kind}</span> {e.title}
              <span className="ra-muted"> · {e.id} · {fmtDate(e.captured_at)}{e.source ? ` · ${e.source}` : ""}</span></li>
          ))}
        </ul>
      )}

      {d.gaps.length > 0 && (
        <>
          <h2>Gaps</h2>
          <ul className="ra-list">
            {d.gaps.map((g) => <li key={g.id}>{g.id} · {g.summary} <span className="ra-tag">{g.status}</span>
              {g.remediation_build && <span className="ra-muted"> · build {g.remediation_build}</span>}</li>)}
          </ul>
        </>
      )}

      <h2>Attestation history</h2>
      {d.history.length === 0 ? <p className="ra-muted">No attestation opened yet.</p> : (
        <table className="ra-table ra-cards">
          <caption className="ra-sr">Attestation history for {d.control.id}</caption>
          <thead><tr><th scope="col">Period</th><th scope="col">Status</th><th scope="col">Due</th><th scope="col">Signed by</th><th scope="col">Checked by</th><th scope="col">Digest</th><th scope="col">Escalation</th></tr></thead>
          <tbody>
            {d.history.map((a) => (
              <tr key={a.id}>
                <td data-label="Period">{a.period}</td>
                <td data-label="Status"><AttBadge status={a.status} />{a.outcome === "exception" && a.status === "attested" && <span className="ra-tag">exception closed by {a.exception_closed_by}</span>}</td>
                <td data-label="Due">{fmtDate(a.due)}</td>
                <td data-label="Signed by">{a.signer_id ?? "–"}{a.signed_at && <span className="ra-muted"> {fmtDate(a.signed_at)}</span>}</td>
                <td data-label="Checked by">{a.checker_id ?? (a.maker_checker ? "–" : "n/a")}</td>
                <td data-label="Digest"><Tip text={a.payload_sha256 ?? "not signed"}><span className="ra-mono">{shortHash(a.payload_sha256)}</span></Tip></td>
                <td data-label="Escalation">{a.escalation_level ? LEVEL_NAME[a.escalation_level] : "–"}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}

      <details className="ra-audit">
        <summary>Audit trail ({d.audit.length})</summary>
        <ol className="ra-list">
          {d.audit.map((e) => (
            <li key={e.seq}><span className="ra-mono">{fmtDate(e.ts)}</span> {e.action} · {e.actor_id}
              <span className="ra-muted ra-mono"> #{e.seq} {shortHash(e.hash)}</span></li>
          ))}
        </ol>
      </details>
    </article>
  );
}
