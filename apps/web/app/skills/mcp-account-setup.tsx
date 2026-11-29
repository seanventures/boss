"use client";

import React, { useEffect, useRef, useState } from "react";
import { ArrowSquareOut, CheckCircle, IdentificationBadge, StopCircle } from "@phosphor-icons/react";
import { GatedButton } from "../../components/gated";
import { mcpApi, type McpServer } from "../../lib/kit-api";
import { shortError } from "./kit-copy";

/** Reuse the provider browser session. Every connector still gets its own personal grant. */
export function McpAccountSetup({ projectId, actor, servers, onDiscovered }: {
  projectId: string; actor: string; servers: McpServer[]; onDiscovered?: (server: McpServer) => void;
}) {
  const eligible = servers.filter(s => s.enabled && s.auth?.type === "oauth" &&
    (s.credential_policy === "per_user" || s.credential_policy === "per_user_fallback"));
  const [selected, select] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);
  const [progress, setProgress] = useState("");
  const [complete, setComplete] = useState<string[]>([]);
  const [discoveryWarnings, setDiscoveryWarnings] = useState<string[]>([]);
  const [link, setLink] = useState("");
  const run = useRef(0);
  const tab = useRef<Window | null>(null);

  function stop() {
    run.current++;
    tab.current?.close();
    tab.current = null;
  }
  useEffect(() => stop, [projectId, actor]);

  async function connect() {
    const queue = eligible.filter(s => selected.includes(s.id));
    if (busy || !queue.length) return;
    const id = ++run.current;
    setComplete([]); setDiscoveryWarnings([]); setLink(""); setBusy(true);
    try {
      tab.current = window.open("about:blank", "_blank");
      if (tab.current) tab.current.opener = null;
      for (const server of queue) {
        if (run.current !== id) return;
        setProgress("Checking " + server.name + "…");
        const active = async () => {
          const result = await mcpApi.credentials(projectId, server.id);
          if (!result.ok) throw Error(shortError(result.error));
          return result.data.credentials.some(c => c.mine && c.subject_kind === "user" && c.status === "active");
        };
        const alreadyActive = await active();
        if (!alreadyActive) {
          if (run.current !== id) return;
          const response = await mcpApi.signInMine(projectId, actor, server.id);
          if (run.current !== id) return;
          if (!response.ok) throw Error(server.name + " · " + shortError(response.error));
          setLink(response.data.redirect);
          setProgress("Waiting for " + server.name + " sign-in");
          if (tab.current && !tab.current.closed) tab.current.location.replace(response.data.redirect);
          const deadline = Date.now() + 15 * 60_000;
          while (true) {
            await new Promise(resolve => setTimeout(resolve, 2500));
            if (run.current !== id) return;
            if (await active()) break;
            if (Date.now() >= deadline) throw Error("Sign-in timed out for " + server.name + ". Start again to continue.");
          }
        }
        if (run.current !== id) return;
        setLink(""); setComplete(done => [...done, server.id]);
        if (!alreadyActive || !server.tools?.length) {
          setProgress("Discovering tools on " + server.name + "…");
          const result = await mcpApi.list(projectId, "now", server.id);
          if (run.current !== id) return;
          const checked = result.ok ? result.data.items.find(item => item.id === server.id) : undefined;
          if (checked) onDiscovered?.(checked);
          if (!checked?.reachable || !checked.tools?.length) {
            const reason = result.ok ? "No verified tools returned." : shortError(result.error);
            setDiscoveryWarnings(items => [...items, server.name + " · " + reason]);
          }
        }
      }
      setProgress("Selected accounts connected.");
    } catch (error) {
      if (run.current === id) setProgress(error instanceof Error ? error.message : "Could not complete sign-in.");
    } finally {
      if (run.current === id) {
        tab.current?.close(); tab.current = null;
        setBusy(false); setLink("");
      }
    }
  }

  if (!eligible.length) return null;
  return <details className="mcp-connect-accounts">
    <summary><IdentificationBadge size={20} aria-hidden="true"/>Connect my accounts</summary>
    <p>Choose your connectors. BOSS skips active accounts and opens each provider in the same sign-in tab.</p>
    <fieldset disabled={busy}><legend>Personal connections</legend>
      {eligible.map(s => <label key={s.id}><input type="checkbox" checked={selected.includes(s.id)}
        onChange={event => select(current => event.target.checked ? [...current, s.id] : current.filter(id => id !== s.id))}/>
        {s.name}{complete.includes(s.id) && <CheckCircle size={16} aria-label="Connected"/>}</label>)}
    </fieldset>
    <div className="mcp-account-actions">
      <GatedButton type="button" className="kit-btn kit-btn-primary" permission="connection:use_own"
        disabled={busy || !eligible.some(s => selected.includes(s.id))} onClick={() => void connect()}>
        <ArrowSquareOut size={15} aria-hidden="true"/>Connect selected
      </GatedButton>
      {busy && <button type="button" className="kit-btn" onClick={() => {
        stop(); setLink(""); setBusy(false); setProgress("Setup stopped.");
      }}><StopCircle size={15} aria-hidden="true"/>Stop setup</button>}
      {link && <a href={link} target="_blank" rel="noopener noreferrer">Continue sign-in</a>}
    </div>
    <div role="status" aria-live="polite">{progress}</div>
    {discoveryWarnings.length > 0 && <ul aria-label="Tool discovery issues">
      {discoveryWarnings.map(note => <li key={note}>{note}</li>)}
    </ul>}
  </details>;
}
