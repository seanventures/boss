"use client";

import React, { forwardRef, useEffect, useImperativeHandle, useRef, useState } from "react";
import { MagnifyingGlass, X } from "@phosphor-icons/react";
import { GatedButton } from "../../components/gated";
import { apiWrite } from "../../lib/api-write";
import { awaitTurn, resumeFrom, startedTurnOf } from "../../lib/chat-turn";
import { Markdown } from "../markdown";

export type ConnectedToolSearchHandle = { send: (message: string) => Promise<void> };

function MessagePair({ question, answer, agent }: { question: string; answer: string; agent: string }) {
  return <div className="ag-read-turn">
    <div className="ag-read-question" data-chat-turn="user" data-user-text><span data-chat-label>You</span><p>{question}</p></div>
    {answer && <div className="ag-read-answer" data-chat-turn="assistant" data-user-text><span data-chat-label>{agent}</span>
      <Markdown text={answer} /></div>}
  </div>;
}

export const ConnectedToolSearch = forwardRef<ConnectedToolSearchHandle, {
  projectId: string; actor: string; roleKey: string; question: string;
  actions?: boolean; agentName?: string; integrated?: boolean; onBusyChange?: (busy: boolean) => void;
}>(function ConnectedToolSearch({ projectId, actor, roleKey, question, actions = false, agentName = "Agent", integrated, onBusyChange }, ref) {
  const [open, setOpen] = useState(false);
  const [draft, setDraft] = useState("");
  const [busy, setBusy] = useState(false);
  const [reply, setReply] = useState("");
  const [error, setError] = useState("");
  const [trace, setTrace] = useState<Array<{ tool?: string; ok?: boolean }>>([]);
  const [threadId, setThreadId] = useState<string>();
  const pending = useRef(false);
  const [history, setHistory] = useState<Array<{ question: string; reply: string }>>([]);
  const [sent, setSent] = useState("");
  const interacted = useRef(false);
  const mounted = useRef(true);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  async function watch(turnId: string) {
    const params = new URLSearchParams({ project_id: projectId, actor, view: "turn", turn_id: turnId });
    const outcome = await awaitTurn(async () => {
      try {
        const response = await fetch(`/api/agent?${params}`, { cache: "no-store" });
        if ([401, 403, 404].includes(response.status)) return { status: "failed", error: "This turn is no longer accessible." };
        return response.ok ? await response.json() : null;
      } catch { return null; }
    }, turnId, { intervalMs: poll => poll < 3 ? 350 : poll < 12 ? 1200 : 2500, shouldStop: () => !mounted.current });
    if (!outcome) return;
    if (!outcome.ok) throw new Error(outcome.error);
    setReply(String(outcome.data.reply || "No answer returned."));
    setTrace(Array.isArray(outcome.data.tool_calls) ? outcome.data.tool_calls : []);
  }
  useEffect(() => {
    if (!integrated) return;
    let active = true;
    const restore = async () => {
      const params = new URLSearchParams({ project_id: projectId, actor, role: roleKey, view: "role_history" });
      const response = await fetch(`/api/agent?${params}`, { cache: "no-store" });
      if (!response.ok) return;
      const data = await response.json();
      if (!active || interacted.current || !Array.isArray(data.messages)) return;
      const turns: Array<{ question: string; reply: string }> = [];
      for (const msg of data.messages) {
        if (msg.role === "user") turns.push({ question: msg.content, reply: "" });
        if (msg.role === "assistant" && turns.length) turns[turns.length - 1].reply = msg.content;
      }
      const running = resumeFrom(data);
      setThreadId(data.thread_id);
      if (running) {
        setHistory(turns.slice(0, -1)); setSent(running.waitingFor);
        pending.current = true; setBusy(true); onBusyChange?.(true);
        try { await watch(running.turnId); }
        catch (err) { if (active) setError(err instanceof Error ? err.message : "Search failed."); }
        finally { if (active) { pending.current = false; setBusy(false); onBusyChange?.(false); } }
      } else setHistory(turns);
    };
    void restore().catch(() => {});
    return () => { active = false; };
  }, [projectId, actor, roleKey, integrated]);
  async function search(message = draft) {
    if (pending.current || !message.trim()) return;
    pending.current = true;
    interacted.current = true;
    onBusyChange?.(true);
    if (sent && (reply || error)) setHistory(previous => [...previous, { question: sent, reply: reply || error }]);
    setSent(message.trim());
    setBusy(true); setReply(""); setError(""); setTrace([]);
    try {
      const response = await apiWrite("/api/agent-chat", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ project_id: projectId, actor, role: roleKey,
          mode: actions ? "connected_action" : "connected_read", message: message.trim(), thread_id: threadId,
          agent_id: `connected-read:${roleKey}` }),
      });
      const data = await response.json();
      if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
      setThreadId(data.thread_id);
      const running = startedTurnOf(data);
      if (running) await watch(running.turnId);
      else {
        setReply(data.reply || "No answer returned.");
        setTrace(Array.isArray(data.tool_calls) ? data.tool_calls : []);
      }
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : "Connected search failed.");
    } finally { pending.current = false; setBusy(false); onBusyChange?.(false); }
  }
  useImperativeHandle(ref, () => ({ send: search }));
  return <section className="ag-connected-search" data-testid="ag-connected-search">
    {!integrated ? <GatedButton permission="assistant:chat" className="ag-btn" type="button"
      disabled={busy} onClick={() => { setOpen(!open); if (!open) setDraft(question); }}>
      {open ? <X size={15} aria-hidden="true"/> : <MagnifyingGlass size={15} aria-hidden="true"/>}
      {open ? "Close connected search" : "Search connected tools"}
    </GatedButton> : null}
    {open || integrated ? <div>
      <span>{actions ? "Actions · Uses your connected account and project approval rules" : "Read-only · Uses your connected account"}</span>
      {!integrated ? <><textarea aria-label="Connected search question" value={draft} disabled={busy}
        onChange={(event) => setDraft(event.target.value)} />
      <GatedButton permission="assistant:chat" type="button" className="ag-btn"
        disabled={busy || !draft.trim()} onClick={() => void search()}>
        <MagnifyingGlass size={15} aria-hidden="true"/>{busy ? "Searching connected tools…" : "Search"}
      </GatedButton></> : null}
      <a className="ag-link" href={`/?area=skills&project_id=${encodeURIComponent(projectId)}`}>Connection settings</a>
      {history.map((turn, index) => <MessagePair key={index} question={turn.question} answer={turn.reply} agent={agentName} />)}
      {sent && <MessagePair question={sent} answer={reply} agent={agentName} />}
      {busy && <div className="ag-search-wait" role="status" data-chat-turn="assistant">
        <span data-chat-label>{agentName}</span>
        <span className="ag-search-pulse" aria-hidden="true"><i /><i /><i /></span>
        <span>{actions ? "Working with connected tools…" : "Searching connected tools…"}</span>
        <small>If a sign-in window opens, finish signing in there. This search will keep waiting.</small>
      </div>}
      {error && <p role="alert" data-user-text>{error}</p>}
      {trace.length ? <details><summary>Tool activity · {trace.length}</summary>
        <ul>{trace.map((call, index) => <li key={index}>{call.tool} · {call.ok === false ? "Blocked or failed" : "Returned"}</li>)}</ul>
      </details> : null}
    </div> : null}
  </section>;
});
