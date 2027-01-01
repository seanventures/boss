"use client";
/** The attestation inbox: what the signed-in person has to attest, review, or chase. One card per
 * attestation; attesting takes a statement and evidence, reviewing approves or returns with a reason. */
import { useState } from "react";

import { ApiError, type RegApi } from "../lib/api/client";
import type { InboxItem } from "../lib/api/types";
import { daysLate, fmtDate, LEVEL_NAME } from "../lib/format";
import { useLoad } from "../lib/use-load";
import { AttBadge, Empty, Failed, Heading, Loading } from "./ui";

const WHY = { attest: "To attest", review: "To review", escalated: "Escalated to you" } as const;

export function AttestationInbox({ api, onOpenControl, today }: {
  api: RegApi; onOpenControl: (id: string) => void; today?: Date;
}) {
  const inbox = useLoad(() => api.inbox(), "inbox");
  const [done, setDone] = useState<string | null>(null);
  return (
    <section aria-labelledby="ra-inbox-h">
      <Heading id="ra-inbox-h">Attestation inbox</Heading>
      <p role="status" aria-live="polite" className="ra-ok">{done ?? ""}</p>
      {inbox.state === "loading" && <Loading what="your attestations" />}
      {inbox.state === "error" && <Failed message={inbox.message} onRetry={inbox.reload} />}
      {inbox.state === "ready" && (inbox.data.items.length === 0 ? <Empty>Nothing waiting on you.</Empty> : (
        <ul className="ra-cardlist">
          {inbox.data.items.map((it) => (
            <li key={it.attestation.id}>
              <InboxCard api={api} item={it} minEvidence={inbox.data.min_evidence} today={today}
                onOpenControl={onOpenControl}
                onDone={(text) => { setDone(text); inbox.reload(); }} />
            </li>
          ))}
        </ul>
      ))}
    </section>
  );
}

function InboxCard({ api, item, minEvidence, today, onOpenControl, onDone }: {
  api: RegApi; item: InboxItem; minEvidence: number; today?: Date;
  onOpenControl: (id: string) => void; onDone: (text: string) => void;
}) {
  const a = item.attestation;
  const late = daysLate(a.due, today);
  const titleId = `ra-card-${a.id}`;
  return (
    <article className="ra-card" aria-labelledby={titleId}>
      <header className="ra-card-head">
        <span className={`ra-why ra-why-${item.why}`}>{WHY[item.why]}</span>
        <h2 id={titleId} className="ra-card-title">
          <button type="button" className="ra-link" onClick={() => onOpenControl(a.control_id)}>{a.control_id}</button>{" "}
          {item.control?.name ?? ""} · {a.period}
        </h2>
        <AttBadge status={a.status} />
      </header>
      <p className={late > 0 ? "ra-err" : "ra-muted"}>
        Due {fmtDate(a.due)}{late > 0 ? ` · ${late} day(s) overdue` : ""}
        {a.escalation_level > 0 && ` · ${LEVEL_NAME[a.escalation_level]}`}
      </p>
      {a.status === "returned" && a.review_note && <p className="ra-note"><strong>Returned:</strong> {a.review_note}</p>}
      {item.why === "attest" && <AttestForm api={api} item={item} minEvidence={minEvidence} onDone={onDone} />}
      {item.why === "review" && <ReviewForm api={api} item={item} onDone={onDone} />}
      {item.why === "escalated" && <p>Owner: {a.owner_id}. Chase the owner or reassign the control.</p>}
    </article>
  );
}

function AttestForm({ api, item, minEvidence, onDone }: {
  api: RegApi; item: InboxItem; minEvidence: number; onDone: (t: string) => void;
}) {
  const a = item.attestation;
  const [statement, setStatement] = useState(a.statement);
  const [picked, setPicked] = useState<string[]>(a.evidence_links.filter((l) => item.evidence_options.some((e) => e.id === l)));
  const [links, setLinks] = useState(a.evidence_links.filter((l) => !item.evidence_options.some((e) => e.id === l)).join("\n"));
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const sid = `ra-st-${a.id}`;
  const lid = `ra-ln-${a.id}`;
  const eid = `ra-er-${a.id}`;

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    const all = [...picked, ...links.split(/\s+/).filter(Boolean)];
    if (!statement.trim()) { setError("Write the attestation statement."); return; }
    if (all.length < minEvidence) { setError(`Attach at least ${minEvidence} evidence link(s).`); return; }
    setBusy(true);
    setError(null);
    try {
      const out = await api.submit(a.id, statement, all);
      onDone(out.status === "pending_review" ? `${a.control_id} signed; sent for review.` : `${a.control_id} attested.`);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Could not submit.");
    } finally {
      setBusy(false);
    }
  }

  return (
    <form className="ra-form" onSubmit={submit} aria-describedby={error ? eid : undefined} noValidate>
      <label htmlFor={sid}><span>Statement</span></label>
      <textarea id={sid} value={statement} onChange={(e) => setStatement(e.target.value)} rows={3}
        required aria-invalid={error?.includes("statement") || undefined} maxLength={8000} />
      {item.evidence_options.length > 0 && (
        <fieldset>
          <legend>Evidence on file</legend>
          {item.evidence_options.map((ev) => (
            <label key={ev.id} className="ra-check">
              <input type="checkbox" checked={picked.includes(ev.id)}
                onChange={(e) => setPicked((p) => (e.target.checked ? [...p, ev.id] : p.filter((x) => x !== ev.id)))} />
              <span>{ev.title} <span className="ra-muted">({ev.id})</span></span>
            </label>
          ))}
        </fieldset>
      )}
      <label htmlFor={lid}><span>Other evidence links <span className="ra-muted">(https:// or boss://, one per line)</span></span></label>
      <textarea id={lid} value={links} onChange={(e) => setLinks(e.target.value)} rows={2} />
      {error && <p id={eid} role="alert" className="ra-err">{error}</p>}
      <div className="ra-actions">
        <button type="submit" className="ra-btn ra-btn-primary" disabled={busy}>
          {a.maker_checker ? "Sign and send for review" : "Sign attestation"}
        </button>
      </div>
    </form>
  );
}

function ReviewForm({ api, item, onDone }: { api: RegApi; item: InboxItem; onDone: (t: string) => void }) {
  const a = item.attestation;
  const [note, setNote] = useState("");
  const [error, setError] = useState<string | null>(null);
  const nid = `ra-nt-${a.id}`;

  async function decide(approve: boolean) {
    if (!approve && !note.trim()) { setError("Say why it goes back to the owner."); return; }
    setError(null);
    try {
      await api.review(a.id, approve, note);
      onDone(approve ? `${a.control_id} approved.` : `${a.control_id} returned to ${a.owner_id}.`);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Could not record the review.");
    }
  }

  return (
    <div className="ra-form">
      <blockquote className="ra-quote">{a.statement}</blockquote>
      <p className="ra-muted">Signed by {a.signer_id} on {fmtDate(a.signed_at)} · evidence: {a.evidence_links.join(", ") || "none"}</p>
      <label htmlFor={nid}><span>Note <span className="ra-muted">(required to return)</span></span></label>
      <textarea id={nid} value={note} onChange={(e) => setNote(e.target.value)} rows={2} maxLength={2000} />
      {error && <p role="alert" className="ra-err">{error}</p>}
      <div className="ra-actions">
        <button type="button" className="ra-btn ra-btn-primary" onClick={() => decide(true)}>Approve</button>
        <button type="button" className="ra-btn" onClick={() => decide(false)}>Return</button>
      </div>
    </div>
  );
}
