"use client";

import React, { useEffect, useRef, useState } from "react";
import { ArrowSquareOut, ArrowsClockwise, CheckCircle, Copy, Desktop, LinkSimple, Plug, ShieldCheck, Power, SlidersHorizontal } from "@phosphor-icons/react";
import { GatedButton } from "../../components/gated";
import { mcpApi, type McpInventoryEntry, type CrewMember, type McpServer } from "../../lib/kit-api";
import { McpConnectionRow, McpConnectionView, sourceName, transport } from "./mcp-connection-view";
import { hasPublishedReads, McpAgentSetup } from "./mcp-agent-setup";
import { StatusPill } from "./ability-card";
import "./mcp-sync.css";

const stateInfo: Record<string, [string, string]> = {
  available: ["Ready to import", "BOSS found this endpoint on your workstation."],
  needs_runtime: ["Set up runtime", "Choose the BOSS connection that serves this adapter, or enter its personal OAuth MCP endpoint."],
  unsupported: ["Set up transport", "This client configuration needs a compatible MCP endpoint before BOSS can call it."],
  binding_required: ["Choose connection", "The saved connection could not be matched to a personal MCP server in this project."],
  conflict: ["Resolve conflict", "A different connection already uses this name. Select the intended personal connection."],
  disabled: ["Disabled", "Enable this connector in the source client and sync again to import it."],
};

export function ImportDrawer({ row, servers, projectId, actor, onClose, onConnected }: {
  row: McpInventoryEntry; crew?: CrewMember[]; servers: McpServer[]; projectId: string; actor: string;
  onClose: () => void; onConnected: (id: string) => void;
}) {
  const [target, setTarget] = useState("");
  const [url, setUrl] = useState(row.properties?.url ?? "");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const mounted = useRef(true);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  const disabled = row.state === "disabled";
  const [label, detail] = stateInfo[row.state] ?? ["Sync required", "Sync again to reconcile this connection."];
  async function connect() {
    setBusy(true); setError("");
    try {
      if (row.state === "available" && !target && url === row.properties?.url) {
        const sync = await mcpApi.syncWorkstation(projectId, actor, hasPublishedReads(row) ? [row] : []);
        if (!mounted.current) return;
        if (!sync.ok) { setError(sync.error); return; }
        const issue = sync.data.agent_access?.find(access => access.error);
        if (issue) { setError(issue.error!); return; }
        const registered = sync.data.items.find(r => r.name === row.name && r.source === row.source);
        if (registered?.server_id) onConnected(registered.server_id);
        else setError("Registration needs attention. Refresh to see the current setup status.");
        return;
      }
      const res = await mcpApi.configureImport(projectId, actor, row, target || null, target ? null : url.trim());
      if (!mounted.current) return;
      if (res.ok) onConnected(res.data.server_id);
      else setError(res.error);
    } finally { if (mounted.current) setBusy(false); }
  }
  return <McpConnectionView name={row.name} imported={row} status={<StatusPill status={disabled ? "off" : "setup"} tip={label}/>}
    origin={<span className="kit-chip">{sourceName(row.source)}</span>} onClose={onClose}
    account={<p className="kit-faint mcp-description">{disabled ? detail : "Personal sign-in becomes available once the server is connected."}</p>}
    settings={<>
      {disabled ? <div className="kit-faint">Disabled in {sourceName(row.source)}</div> :
        <p className="kit-faint mcp-description">{detail}</p>}
      {row.state === "needs_runtime" && ["node_repl","cua_repl"].includes(row.name) &&
        <p>This tool uses the source client’s interactive session. A BOSS workflow needs its own compatible runtime.</p>}
      {row.properties?.launcher === "bash" && row.state === "needs_runtime" &&
        <p>The source starts a shell command. Connect the MCP endpoint that command serves.</p>}
      {!disabled && <>
        <label className="kit-field"><span className="kit-field-label">Personal connection</span><select value={target} onChange={e => setTarget(e.target.value)}>
          <option value="">Use an HTTPS endpoint</option>
          {servers.filter(s => s.credential_policy === "per_user").map(s => <option key={s.id} value={s.name}>{s.name}</option>)}
        </select></label>
        {!target && <label className="kit-field"><span className="kit-field-label">MCP endpoint</span><input type="url" placeholder="https://server.example/mcp" value={url} onChange={e => setUrl(e.target.value)} /></label>}
        <GatedButton type="button" className="kit-btn kit-btn-primary" permission="mcp_server:review" onClick={() => void connect()}
          disabled={busy || (!target && !url.trim())} title="Register this connector in the project; each person then signs in with their own account">
          <Plug size={15} aria-hidden="true"/>{busy ? "Connecting…" : "Connect to BOSS"}</GatedButton>
        {error && <p role="alert">{error}</p>}
      </>}
    </>}
    tools={row.properties?.runtime_tools?.length ? <div>Published tools · sign-in verifies discovery<ul>{row.properties.runtime_tools.map(t => <li key={t}><code>{t}</code></li>)}</ul></div> : <span className="kit-faint">{disabled ? "Tool discovery is off." : "Connect the server to discover its tools."}</span>}
    agents={hasPublishedReads(row) ? <McpAgentSetup row={row} actor={actor} projectId={projectId} onEnabled={onConnected}/>
      : <span className="kit-faint">{disabled ? "Enable the source before assigning agents." : "Connect a server to assign agents."}</span>}
    usage={<span className="kit-faint">Not in any workflow</span>}
  />;
}

export function McpSync({ projectId, actor, onSynced, onOpen, onInspect, onInventory, selected, query = "", servers = [], revision = 0 }: {
  projectId: string; actor: string; onSynced: () => void; onOpen: (id: string, row: McpInventoryEntry) => void;
  crew?: CrewMember[]; selected?: McpInventoryEntry | null; onInventory?: (items: McpInventoryEntry[]) => void; onInspect: (row: McpInventoryEntry) => void; query?: string; servers?: McpServer[]; revision?: number;
}) {
  const [refresh, setRefresh] = useState(0);
  const [items, setItems] = useState<McpInventoryEntry[]>([]);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const [view, setView] = useState<"All" | "Registered" | "Needs setup">("All");
  const [copyMessage, setCopyMessage] = useState("");
  const sequence = useRef(0);
  useEffect(() => {
    const id = ++sequence.current;
    void mcpApi.inventory(projectId).then(r => {
      if (id !== sequence.current) return;
      if (r.ok) { setItems(r.data.items); onInventory?.(r.data.items); } else setMessage(r.error);
    });
    return () => { sequence.current++; };
  }, [projectId, revision, refresh, onInventory]);
  async function sync() {
    const id = ++sequence.current;
    setBusy(true); setMessage("");
    try {
      const r = await mcpApi.syncWorkstation(projectId, actor, available);
      if (sequence.current !== id) return;
      if (r.ok) {
        setItems(r.data.items);
        onInventory?.(r.data.items);
        const outcomes = r.data.agent_access ?? [];
        const applied = outcomes.filter(item => !item.error).length;
        const issues = outcomes.filter(item => item.error).map(item => item.name + " — " + item.error);
        setMessage(["Inventory updated.", applied ? `Agent access applied to ${applied} connector(s).` : "", ...issues].filter(Boolean).join(" "));
        onSynced();
      }
      else setMessage(r.error);
    } finally { setBusy(false); }
  }
  const available = items.filter(hasPublishedReads);
  const matching = items.filter(i => [i.name, sourceName(i.source), servers.find(s => s.id === i.server_id)?.name].join(" ").toLowerCase().includes(query.toLowerCase()));
  const filtered = matching.filter(row => view === "All" || (view === "Registered" ? Boolean(row.server_id) : !row.server_id && row.state !== "disabled"));
  return <section className="mcp-import" aria-label="Workstation MCP inventory">
    <header><Desktop size={21} aria-hidden/><h3>Workstation connectors</h3><span className="mcp-import-count">{items.length}</span>
      <GatedButton permission="mcp_server:review" type="button" className="kit-btn" disabled={busy} onClick={() => void sync()}
        title="Import the linked workstation inventory; no enterprise tool is called">
        <ArrowsClockwise size={15} aria-hidden/> {busy ? "Syncing…" : "Sync MCP"}
      </GatedButton></header>
    <details className="mcp-inventory-setup"><summary><LinkSimple size={16} aria-hidden/> Pair a workstation</summary>
      <small>Run in your workstation terminal</small>
      <div className="mcp-pair-actions"><code>boss mcp pair --copy</code>
        <button type="button" className="kit-btn" title="Copy the pairing command" onClick={async () => {
          try { await navigator.clipboard.writeText("boss mcp pair --copy"); setCopyMessage("Command copied."); }
          catch { setCopyMessage("Select and copy the command."); }
        }}><Copy size={15} aria-hidden="true"/>Copy command</button>
        <a className="kit-btn" href="https://localhost:8796/" target="_blank" rel="noreferrer" title="Opens the workstation companion on this computer">
          <ArrowSquareOut size={15} aria-hidden="true"/>Open companion</a></div>
      <div role="status">{copyMessage || "Paste the code in the companion."}</div>
      <small>Direct HTTPS? Use Add MCP.</small>
    </details>
    {available.length > 0 && <details className="mcp-inventory-setup"><summary><ShieldCheck size={16} aria-hidden/> Agent access on sync</summary>
      <small>Sync enables these reads for project agents. Each person connects their account. Agents you disabled stay off.</small>
      <ul>{available.map(row => <li key={row.source + "/" + row.name}><strong>{row.name}</strong> · {row.properties?.runtime_tools?.join(", ")}</li>)}</ul>
    </details>}
    {message && <div role="status" className="mcp-import-message">{message}</div>}
    {items.length === 0 && <details className="mcp-import-message"><summary>Link a workstation</summary>
      {(["macOS", "Linux"] as const).map(os => <label key={os} className="kit-field"><span>{os}</span>
        <input readOnly value={`boss mcp sync codex --project ${projectId} ${os === "macOS" ? "--link" : "--watch"}`} />
      </label>)}
    </details>}
    {items.length > 0 && <div className="mcp-inventory-filter" role="group" aria-label="Filter workstation connectors">
      {(["All", "Registered", "Needs setup"] as const).map(label => <button type="button" key={label}
        aria-pressed={view === label} onClick={() => setView(label)}>{label}</button>)}
    </div>}
    {items.length > 0 && !filtered.length && <p className="mcp-import-message">No matching workstation connectors.</p>}
    <ul>{filtered.map(i => {
      const status = i.server_id ? "registered" : i.state === "disabled" ? "off" : "setup";
      const Badge = status === "registered" ? CheckCircle : status === "off" ? Power : SlidersHorizontal;
      const server = servers.find(s => s.id === i.server_id);
      return <McpConnectionRow key={i.source+"/"+i.name} name={i.name}
        selected={selected?.source === i.source && selected.name === i.name}
        onOpen={() => i.server_id ? onOpen(i.server_id, i) : onInspect(i)}
        metadata={<>{sourceName(i.source)} · {transport(i)}
          {server && ` · ${server.tools.length} discovered tool${server.tools.length === 1 ? "" : "s"} · ${server.references?.agents?.length ?? 0} assigned agents`}</>}
        status={<span className="mcp-import-badge" data-state={status}><Badge size={13} aria-hidden="true"/>
          {i.server_id ? "Registered" : stateInfo[i.state]?.[0] ?? "Sync required"}</span>}
      />;
    })}</ul>
  </section>;
}
