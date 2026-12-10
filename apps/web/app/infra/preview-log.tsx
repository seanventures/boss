"use client";

/**
 * A preview's log (`preview=<id>`, spec §4.7). While the preview is live it streams, the way
 * Factory's startup log does (EventSource on /api/preview-logs, which proxies the API's SSE with
 * the key added server-side); once it has ended it is read once (GET /v1/previews/{id}/logs).
 */
import React, { useEffect, useRef, useState } from "react";

import { buildHref, type PreviewRow } from "../../lib/infra-view";
import { goConsole } from "./deploy-actions";
import { CopyButton, ErrorLine } from "./infra-util";
import { Drawer, DrawerSection, StateWord } from "./kit";
import { canStream, elementShown, openSideStream, type SideStream } from "../../lib/long-lived";
import { SideStreamPaused } from "../../components/side-stream-paused";

const MAX_CHARS = 64_000;

/** The text an SSE body carries: each `event: log` frame's `data:` decoded, heartbeats and the
 *  `end` frame dropped. A finished preview's log was read from the streaming route and printed
 *  its frames verbatim (`event: log`, `data: "…\n"`), escapes and all. */
export function sseText(raw: string): string {
  const out: string[] = [];
  for (const frame of raw.split(/\r?\n\r?\n/)) {
    let event = "message";
    const data: string[] = [];
    for (const line of frame.split(/\r?\n/)) {
      if (line.startsWith("event:")) event = line.slice(6).trim();
      else if (line.startsWith("data:")) data.push(line.slice(5).replace(/^ /, ""));
    }
    if (!data.length || event === "end") continue;
    const joined = data.join("\n");
    let text = joined;
    try { const v = JSON.parse(joined); text = typeof v === "string" ? v : joined; } catch { /* raw */ }
    out.push(text);
  }
  return out.join("");
}

const looksLikeSse = (raw: string) => /^(event|data):/m.test(raw) || raw.startsWith(": heartbeat");

/** The log as text from whatever the API answered: SSE text, `{lines}`, `{log}` or `{text}`. */
export function logText(body: unknown): string {
  if (typeof body === "string") return looksLikeSse(body) ? sseText(body) : body;
  const b = (body ?? {}) as { lines?: unknown; log?: unknown; text?: unknown; output?: unknown };
  if (Array.isArray(b.lines)) return b.lines.map(String).join("\n");
  for (const v of [b.log, b.text, b.output]) if (typeof v === "string") return v;
  return "";
}

function useStream(previewId: string, on: boolean, panel: { current: Element | null }) {
  const [text, setText] = useState("");
  const [state, setState] = useState<"connecting" | "streaming" | "ended" | "failed" | "paused">("connecting");
  const handle = useRef<SideStream | null>(null);
  useEffect(() => {
    if (!on || !canStream()) return undefined;
    setState("connecting");
    // A side stream (lib/long-lived.ts): one per tab, none while the tab is hidden.
    const source = openSideStream(`/api/preview-logs?preview_id=${encodeURIComponent(previewId)}`, {
      onOpen: () => setState("streaming"),
      onRestart: () => { setText(""); setState("connecting"); },
      onError: (closed) => { if (closed) setState("failed"); },
      // Another log panel took the tab's one side stream: say so, with Resume.
      onPause: (paused) => setState(paused ? "paused" : "connecting"),
      shown: () => elementShown(panel.current),
      events: {
        log: (data) => {
          setState("streaming");
          let line = data;
          try { line = String(JSON.parse(data)); } catch { /* raw */ }
          setText((t) => (t + (t && !t.endsWith("\n") && !line.startsWith("\n") ? "\n" : "") + line).slice(-MAX_CHARS));
        },
        end: () => { setState("ended"); source.close(); },
      },
    });
    handle.current = source;
    return () => { source.close(); if (handle.current === source) handle.current = null; };
  }, [previewId, on, panel]);
  return { text, state, resume: () => handle.current?.resume() };
}

/** Why a finished preview stopped, and why no log is left (GET …/logs?stream=false, R6-3). */
export type EndedFacts = { why: string; failure: string; missing: string };
export function endedFacts(body: unknown): EndedFacts {
  const b = (body && typeof body === "object" ? body : {}) as { error?: unknown; failure_kind?: unknown; log_missing?: unknown };
  const str = (v: unknown) => (typeof v === "string" ? v.trim() : "");
  return { why: str(b.error), failure: str(b.failure_kind).replace(/_/g, " "), missing: str(b.log_missing) };
}

function useOnce(previewId: string, on: boolean) {
  const [text, setText] = useState<string | null>(null);
  const [facts, setFacts] = useState<EndedFacts | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    if (!on) return;
    let gone = false;
    void (async () => {
      try {
        // `stream=false`: the snapshot ({log}), never the live SSE route, for a preview that ended.
        const r = await fetch(`/v1/previews/${encodeURIComponent(previewId)}/logs?stream=false`, { cache: "no-store" });
        const raw = await r.text();
        if (gone) return;
        if (!r.ok) { setError(`The API answered ${r.status}.`); return; }
        let body: unknown = raw;
        try { body = JSON.parse(raw); } catch { /* text */ }
        setText(logText(body).slice(-MAX_CHARS));
        setFacts(endedFacts(body));
      } catch (e) {
        if (!gone) setError(e instanceof Error ? e.message : "The API did not answer.");
      }
    })();
    return () => { gone = true; };
  }, [previewId, on]);
  return { text, error, facts };
}

export function PreviewLogDrawer({ previewId, row, onClose }: { previewId: string; row: PreviewRow | null; onClose: () => void }) {
  const live = !!row && (row.state === "running" || row.state === "starting");
  const panel = useRef<HTMLDivElement | null>(null);
  const stream = useStream(previewId, live, panel);
  const once = useOnce(previewId, !live);
  const text = live ? stream.text : once.text ?? "";
  const head = (
    <span className="inf-dd-head">
      <strong className="inf-trunc" data-copy="data">{row ? `${row.app}${row.branch ? `, ${row.branch}` : ""}` : "Preview"}</strong>
      {row ? <StateWord w={{ word: row.word, tone: row.tone }} /> : null}
    </span>
  );
  return (
    <Drawer label="Preview log" testId="inf-preview-log" width={520} onClose={onClose} head={head}>
      <DrawerSection label="Log" testId="inf-preview-log-body" actions={(
        <span className="inf-actions">
          {text ? <CopyButton text={text} label="Copy" /> : null}
          {row?.runId ? (
            <a className="inf-link" href={buildHref(row.runId)} title="Open the build that made this"
               onClick={(e) => { if (!(e.metaKey || e.ctrlKey || e.shiftKey || e.button !== 0)) { e.preventDefault(); goConsole(buildHref(row.runId as string)); } }}>
              Build ↗
            </a>
          ) : null}
        </span>
      )}>
        <div ref={panel}>
          {live && stream.state === "paused" ? <SideStreamPaused onResume={stream.resume} testId="inf-preview-log-paused" /> : null}
          {live && stream.state === "connecting" && !text ? <span className="inf-muted">Connecting…</span> : null}
          {live && stream.state === "failed" && !text ? <span className="inf-muted">Stream closed</span> : null}
          {!live ? <ErrorLine error={once.error} /> : null}
          {/* WHY IT STOPPED (re-walk 6, R6-3): a crashed preview says so, with or without a log. */}
          {!live && once.facts?.why ? (
            <div className="inf-muted" data-testid="inf-preview-log-why">
              <strong>Why it stopped{once.facts.failure ? ` (${once.facts.failure})` : ""}:</strong> {once.facts.why}</div>) : null}
          {text ? <pre className="inf-dlog" data-copy="data" tabIndex={0} data-testid="inf-preview-log-text">{text}</pre>
            : !live && once.text !== null && once.facts?.missing
              ? <span className="inf-muted" data-testid="inf-preview-log-missing">No log was kept. {once.facts.missing}</span>
            : (!live && once.text !== null) || (live && stream.state === "ended") ? <span className="inf-muted">No log yet</span> : null}
        </div>
      </DrawerSection>
    </Drawer>
  );
}
