"use client";

/**
 * THE BUILD CONVERSATION (stream build-chat): chat with the agent while it builds.
 *
 * On the running-build screen (the cockpit, in the drawer and on the build page). Ask the builder
 * a question ("what are you doing now?", "why X?") and its answer arrives here within seconds,
 * citing the files it means (each opens in the code browser); or give it guidance and it says
 * where and how it will apply it, then "Applied" with what changed. A "thinking…" line shows while
 * it answers. The thread is the build's (lib/build-chat.ts), so everyone watching sees one
 * conversation: the header's Steer and the dock's questions on a running build land here too.
 */
import { ChatCircleDots, PaperPlaneRight, SpinnerGap } from "@phosphor-icons/react";
import React, { useCallback, useEffect, useRef, useState } from "react";

import { GatedButton } from "../../components/gated";
import {
  fileHref, messageLabel, parseThread, placeholder, pollMs, type ChatMessage, type ChatThread,
} from "../../lib/build-chat";
import { postJson } from "./cockpit-actions";

type Mode = "question" | "guidance";

const path = (runId: string) => `/v1/code-tasks/${encodeURIComponent(runId)}/conversation`;

/** A message's words, with `code` spans; a span naming a cited file opens it. */
function Body({ m, projectId, branch }: { m: ChatMessage; projectId: string; branch: string | null }) {
  const files = new Set(m.refs.flatMap((r) => (r.kind === "file" ? [r.path] : [])));
  const parts = m.body.split(/(`[^`\n]+`)/g);
  return (
    <span className="fx-chat-body" data-user-text>
      {parts.map((part, i) => {
        if (!(part.startsWith("`") && part.endsWith("`") && part.length > 2)) return <React.Fragment key={i}>{part}</React.Fragment>;
        const inner = part.slice(1, -1);
        return files.has(inner)
          ? <a key={i} className="fx-chat-code" href={fileHref(projectId, inner, branch)} data-testid="fx-chat-file">{inner}</a>
          : <code key={i} className="fx-chat-code">{inner}</code>;
      })}
    </span>
  );
}

export function BuildChat({ projectId, runId, actor, live }: {
  projectId: string; runId: string; actor: string; live: boolean;
}) {
  const [thread, setThread] = useState<ChatThread | null>(null);
  const [open, setOpen] = useState(live);
  const [mode, setMode] = useState<Mode>("question");
  const [draft, setDraft] = useState("");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState("");
  const list = useRef<HTMLOListElement | null>(null);

  const read = useCallback(async () => {
    try {
      const r = await fetch(path(runId), { cache: "no-store" });
      if (!r.ok) return;
      setThread(parseThread(await r.json(), runId));
    } catch { /* the next read tries again */ }
  }, [runId]);

  useEffect(() => { void read(); }, [read]);
  // Reads again quickly while the agent is answering, slowly while it builds, never after.
  const every = pollMs(thread);
  useEffect(() => {
    if (every === null) return undefined;
    const t = window.setTimeout(() => { void read(); }, every);
    return () => window.clearTimeout(t);
  }, [every, read, thread]);
  // Opens on its own when someone else (a Steer, Ask BOSS) wrote into it.
  const count = thread?.messages.length ?? 0;
  useEffect(() => { if (count) setOpen(true); }, [count]);
  useEffect(() => { list.current?.lastElementChild?.scrollIntoView?.({ block: "nearest" }); }, [count, thread?.thinking]);

  const running = thread ? thread.live : live;
  const canGuide = running;
  const sendMode: Mode = canGuide ? mode : "question";
  const builder = thread?.builder ?? "the builder";

  const send = async () => {
    const body = draft.trim();
    if (!body || busy) return;
    setBusy(true);
    setErr("");
    const r = await postJson(path(runId), { actor, kind: sendMode, body });
    setBusy(false);
    if (!r.ok) { setErr(r.error ?? ""); return; }
    setDraft("");
    await read();
  };

  return (
    <section className="fx-chat" data-testid="fx-chat" aria-label={`Chat with ${builder}`} data-open={open || undefined}>
      <button type="button" className="fx-chat-head" aria-expanded={open} data-testid="fx-chat-toggle"
              title="Ask the builder why or what now. Guide it; it says how it will apply it."
              onClick={() => setOpen((v) => !v)}>
        <ChatCircleDots size={15} aria-hidden /> <span>Chat with the builder</span>
        {count ? <span className="fx-chat-count" data-testid="fx-chat-count">{count}</span> : null}
        {thread?.thinking ? <SpinnerGap size={12} className="ag-spin" aria-hidden /> : null}
      </button>
      {open ? (
        <>
          <ol ref={list} className="fx-chat-list" aria-live="polite" data-testid="fx-chat-list">
            {(thread?.messages ?? []).map((m) => (
              <li key={m.id} className="fx-chat-msg" data-who={m.authorKind} data-kind={m.kind} data-intent={m.intent ?? undefined}
                  data-status={m.status} data-testid="fx-chat-msg">
                <span className="fx-chat-label" data-user-text>{messageLabel(m)}</span>
                {m.body ? <Body m={m} projectId={projectId} branch={thread?.branch ?? null} /> : null}
                {m.status === "thinking" ? (
                  <span className="fx-chat-thinking" data-testid="fx-chat-thinking">
                    <SpinnerGap size={12} className="ag-spin" aria-hidden /> thinking…</span>
                ) : null}
              </li>
            ))}
            {thread && !count ? <li className="fx-muted fx-chat-empty">Ask what it's doing, or why.</li> : null}
          </ol>
          <form className="fx-chat-compose" onSubmit={(e) => { e.preventDefault(); void send(); }} data-testid="fx-chat-form">
            <span className="fx-chat-modes" role="group" aria-label="Message kind">
              <button type="button" aria-pressed={sendMode === "question"} data-testid="fx-chat-mode-question"
                      title="A question: it answers from what it has done so far" onClick={() => setMode("question")}>Ask</button>
              <button type="button" aria-pressed={sendMode === "guidance"} disabled={!canGuide} data-testid="fx-chat-mode-guidance"
                      title={canGuide ? `Guidance: read at ${thread?.readsAt ?? "the next stage"}, it says how it applies it` : "The build has ended"}
                      onClick={() => setMode("guidance")}>Guide</button>
            </span>
            <input className="input" value={draft} onChange={(e) => setDraft(e.target.value)} maxLength={4000}
                   placeholder={placeholder(sendMode, builder)} aria-label={sendMode === "question" ? "Your question" : "Your guidance"}
                   data-testid="fx-chat-input" />
            <GatedButton permission="code_task:steer" projectId={projectId} type="submit" className="ag-btn ag-btn-primary"
                         aria-label="Send" title="Send" disabled={!draft.trim() || busy} data-testid="fx-chat-send">
              {busy ? <SpinnerGap size={13} className="ag-spin" aria-hidden /> : <PaperPlaneRight size={13} aria-hidden />}
            </GatedButton>
          </form>
          {err ? <span className="fx-err" role="alert" data-user-text data-testid="fx-chat-error">{err}</span> : null}
        </>
      ) : null}
    </section>
  );
}
