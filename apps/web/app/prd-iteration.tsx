"use client";

/**
 * DISCUSS A PRD WITH ITS AUTHOR UNTIL YOU APPROVE IT (engine services/prd_iteration.py).
 *
 * On a PRD's approval card: the PRD (any version), a "Version 3 of 3" selector with Compare, and
 * the discussion beside it (below it on a phone). A message is answered by the PRD's author
 * agent — an answer, a reasoned push-back, options, or one clarifying question; "Update PRD"
 * asks it to redraft, and a redraft arrives as a new version with "What I changed". Approve is
 * of the version shown, and only of the newest. The thread re-reads while the author is writing.
 */
import React, { useCallback, useEffect, useState } from "react";

import { Markdown } from "./markdown";
import "./prd-iteration.css";
import { PickSelect } from "../components/pick-select";
import { useGate } from "../components/gated";
import { apiWrite } from "../lib/api-write";
import {
  approvable, diffSummary, parsePrdDiff, parsePrdThread, versionLabel,
  type PrdDiff, type PrdMessage, type PrdThread,
} from "../lib/prd-iteration";

export const PRD_THREAD_POLL_MS = 2500;

function MessageRow({ m, onVersion }: { m: PrdMessage; onVersion: (v: number) => void }) {
  const mine = m.from === "person";
  const waiting = m.status === "pending" || m.status === "running";
  return (
    <li className={`prdi-msg ${mine ? "prdi-me" : "prdi-boss"}`} data-testid="prdi-message"
        data-kind={m.kind} data-status={m.status}>
      <span className="prdi-who">{mine ? "You" : "BOSS"}
        {m.kind === "question" ? <span className="prdi-tag" title="BOSS needs one answer before it changes the PRD">Question</span> : null}
        {m.kind === "redraft" && m.version ? (
          <button type="button" className="prdi-tag prdi-link" onClick={() => onVersion(m.version!)}
                  title={`Read version ${m.version}`} data-testid="prdi-message-version">v{m.version}</button>
        ) : null}
      </span>
      {waiting ? <span className="prdi-typing" data-testid="prdi-writing">BOSS is writing…</span>
        : m.status === "failed" ? <span className="prdi-failed" data-testid="prdi-failed">{m.error || "BOSS could not answer. Send it again."}</span>
        : <span className="prdi-body">{m.body}</span>}
    </li>
  );
}

function DiffView({ d }: { d: PrdDiff }) {
  const shown = d.sections.filter((s) => s.status !== "same");
  return (
    <div className="prdi-diff" data-testid="prdi-diff">
      <p className="prdi-meta">v{d.from} → v{d.to} · {diffSummary(d)}</p>
      {shown.map((s, i) => (
        <section key={`${s.heading}-${i}`} className={`prdi-sec prdi-${s.status}`} data-testid="prdi-diff-section" data-status={s.status}>
          <h5><span className="prdi-tag">{s.status}</span> {s.heading}</h5>
          <pre>{s.lines.map((l, j) => (
            <span key={j} className={l.op === "+" ? "prdi-add" : l.op === "-" ? "prdi-del" : undefined}>
              {l.op === " " ? "  " : `${l.op} `}{l.text}{"\n"}</span>
          ))}</pre>
        </section>
      ))}
      {!shown.length ? <p className="prdi-meta">These two versions are the same.</p> : null}
    </div>
  );
}

export function PrdIteration({ decisionId, open: startOpen = false, pollMs = PRD_THREAD_POLL_MS }: {
  decisionId: string; open?: boolean; pollMs?: number;
}) {
  const [open, setOpen] = useState(startOpen);
  const [thread, setThread] = useState<PrdThread | null>(null);
  const [shown, setShown] = useState<number | null>(null);
  const [compareTo, setCompareTo] = useState<number | null>(null);
  const [diff, setDiff] = useState<PrdDiff | null>(null);
  const [draft, setDraft] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [sending, setSending] = useState(false);
  const base = `/api/prd-iteration/${encodeURIComponent(decisionId)}`;
  // Talking to the author and approving are the card's own answers (decision:approve).
  const gate = useGate("decision:approve");

  const load = useCallback(async () => {
    try {
      const r = await fetch(base, { cache: "no-store" });
      const body = await r.json().catch(() => ({}));
      if (!r.ok) { setError(String(body?.error || `Could not load the PRD (${r.status}).`)); return; }
      const t = parsePrdThread(body);
      if (t) { setThread(t); setError(null); }
    } catch (e) { setError(String((e as Error)?.message ?? e)); }
  }, [base]);

  useEffect(() => { if (open) void load(); }, [open, load]);
  useEffect(() => {
    if (!open || !thread?.busy) return undefined;
    const t = setTimeout(() => { void load(); }, pollMs);
    return () => clearTimeout(t);
  }, [open, thread, load, pollMs]);
  // A new version arriving moves the reader to it (they asked for it).
  const current = thread?.current ?? null;
  useEffect(() => { setShown(current); }, [current]);

  useEffect(() => {
    if (compareTo === null || shown === null || compareTo === shown) { setDiff(null); return; }
    const [from, to] = compareTo < shown ? [compareTo, shown] : [shown, compareTo];
    let live = true;
    void (async () => {
      const r = await fetch(`${base}/diff?from_version=${from}&to_version=${to}`, { cache: "no-store" });
      const body = await r.json().catch(() => ({}));
      if (live) { if (r.ok) setDiff(parsePrdDiff(body)); else setError(String(body?.error || "Could not compare.")); }
    })();
    return () => { live = false; };
  }, [compareTo, shown, base]);

  async function send(wants: "discuss" | "redraft") {
    const text = draft.trim();
    if (!text || sending) return;
    setSending(true);
    try {
      const r = await apiWrite(`${base}/messages`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ body: text, wants }),
      });
      const body = await r.json().catch(() => ({}));
      if (!r.ok) setError(String(body?.error || `Not sent (${r.status}).`));
      else { setDraft(""); setError(null); }
    } catch (e) { setError(String((e as Error)?.message ?? e)); }
    setSending(false);
    await load();
  }

  async function approve(v: number) {
    setSending(true);
    try {
      const r = await apiWrite(`${base}/approve`, {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ version: v }),
      });
      const body = await r.json().catch(() => ({}));
      if (!r.ok) setError(String(body?.error || `Not approved (${r.status}).`));
    } catch (e) { setError(String((e as Error)?.message ?? e)); }
    setSending(false);
    await load();
  }

  const count = thread?.messages.length ?? 0;
  const v = shown ?? thread?.current ?? 1;
  const version = thread?.versions.find((x) => x.version === v) ?? null;
  return (
    <details className="prdi" open={open} onToggle={(e) => setOpen((e.currentTarget as HTMLDetailsElement).open)}
             data-testid="prd-iteration">
      <summary title="Not happy with it? Talk it through with BOSS; it can rewrite the PRD for you">
        Discuss &amp; revise{count ? ` · ${count} message${count === 1 ? "" : "s"}` : ""}
        {thread && thread.current > 1 ? ` · v${thread.current}` : ""}
      </summary>
      {!thread ? <p className="prdi-meta">{error ?? "Loading…"}</p> : (
        <div className="prdi-grid">
          <div className="prdi-doc">
            <div className="prdi-bar">
              <PickSelect value={String(v)} label="Version" testId="prdi-version" tip="Pick a version to read"
                          choices={thread.versions.map((x) => ({ value: String(x.version), label: versionLabel(thread, x.version) }))}
                          onChange={(x) => setShown(Number(x))} />
              {thread.versions.length > 1 ? (
                <PickSelect value={compareTo === null ? "" : String(compareTo)} label="Compare" testId="prdi-compare"
                            tip="Show what changed between two versions"
                            choices={[{ value: "", label: "Compare…" },
                                      ...thread.versions.filter((x) => x.version !== v)
                                        .map((x) => ({ value: String(x.version), label: `with v${x.version}` }))]}
                            onChange={(x) => setCompareTo(x ? Number(x) : null)} />
              ) : null}
              <span style={{ flex: 1 }} />
              {thread.status === "approved" ? (
                <span className="prdi-tag prdi-ok" data-testid="prdi-approved" title="The build uses exactly this version">
                  Approved · v{thread.approvedVersion}</span>
              ) : approvable(thread, v) ? (
                <button type="button" className="dq-btn approve" disabled={sending || thread.busy || !gate.allowed}
                        onClick={() => void approve(v)} data-testid="prdi-approve"
                        title={`Approve version ${v}; the build uses exactly this text`} {...gate.props}>Approve v{v}</button>
              ) : v !== thread.current ? (
                <span className="prdi-meta" title="Only the newest version can be approved">Older version</span>
              ) : null}
            </div>
            {version?.changeNote && !diff ? (
              <details className="prdi-changed" data-testid="prdi-what-changed">
                <summary>What I changed</summary>
                <Markdown text={version.changeNote} />
              </details>
            ) : null}
            {diff ? <DiffView d={diff} /> : (
              <div className="prdi-md" data-testid="prdi-markdown"><Markdown text={version?.markdown ?? ""} /></div>
            )}
          </div>
          <div className="prdi-talk" aria-label="Discussion with BOSS">
            <ol className="prdi-thread" data-testid="prdi-thread">
              {thread.messages.length ? thread.messages.map((m) => <MessageRow key={m.id} m={m} onVersion={(x) => { setCompareTo(null); setShown(x); }} />)
                : <li className="prdi-meta">Ask why something is in the PRD, or say what to change.</li>}
            </ol>
            {error ? <p className="prdi-failed" role="alert" data-testid="prdi-error">{error}</p> : null}
            <textarea className="textarea" rows={3} value={draft} maxLength={4000}
                      onChange={(e) => setDraft(e.target.value)} aria-label="Message to BOSS"
                      placeholder={thread.canRedraft ? "e.g. Why 25 minutes? · Add a dark mode" : "Ask about the approved PRD"}
                      data-testid="prdi-input" />
            <div className="prdi-send">
              <button type="button" className="dq-btn neutral" disabled={!draft.trim() || sending || thread.busy || !gate.allowed}
                      onClick={() => void send("discuss")} data-testid="prdi-send"
                      title="BOSS answers, pushes back or offers options; it changes the PRD only if you ask" {...gate.props}>Send</button>
              {thread.canRedraft ? (
                <button type="button" className="dq-btn approve" disabled={!draft.trim() || sending || thread.busy || !gate.allowed}
                        onClick={() => void send("redraft")} data-testid="prdi-redraft"
                        title="BOSS rewrites the PRD with this feedback (or asks one question first)" {...gate.props}>Update PRD</button>
              ) : null}
            </div>
          </div>
        </div>
      )}
    </details>
  );
}

export default PrdIteration;
