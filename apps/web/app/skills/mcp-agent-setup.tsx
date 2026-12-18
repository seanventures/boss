"use client";

import React, { useState } from "react";
import { ShieldCheck } from "@phosphor-icons/react";
import { GatedButton, useGate } from "../../components/gated";
import { mcpApi, type CrewMember, type McpInventoryEntry } from "../../lib/kit-api";

export function hasPublishedReads(row: McpInventoryEntry) {
  return Boolean((row.server_id || row.state === "available") && row.properties?.auth === "oauth"
    && row.properties?.url && row.properties.runtime_tools?.length);
}

export function McpAgentSetup({ row, projectId, actor, crew = [], onEnabled }: {
  row: McpInventoryEntry; projectId: string; actor: string; crew?: CrewMember[]; onEnabled: (id: string) => void;
}) {
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const [chosen, setTarget] = useState<string | null>(null);
  const reviewGate = useGate("mcp_server:review", projectId);
  if (!hasPublishedReads(row)) return null;
  const agents = crew.filter(m => m.role_key !== "human");
  const target = chosen ?? (row.properties?.runtime_writes?.length || !agents.length ? "" : agents.length === 1 ? agents[0].role_key : "*");
  async function enable() {
    if (!target) return;
    setBusy(true);
    setMessage("");
    try {
      const result = await mcpApi.enableImportedReads(projectId, actor, row, target === "*" ? { all_agents: true } : { role: target });
      if (result.ok) {
        setMessage(target === "*" ? `Granted to all ${agents.length} agents. Agents switched off stay off.` : "Granted.");
        onEnabled(result.data.server_id);
      } else setMessage(result.error);
    } finally { setBusy(false); }
  }
  return <fieldset className="mcp-agent-setup" disabled={busy}>
    <legend>Agent access</legend>
    <small>Grants the listed tools to the agent you choose. Writes require approval. Each person still uses their own account.</small>
    <code>{row.properties?.runtime_tools?.join(", ")}</code>
    {!!row.properties?.runtime_writes?.length && <p>Actions requiring approval · {row.properties.runtime_writes.join(", ")}</p>}
    <label className="kit-field"><span className="kit-field-label">Agent</span>
      <select value={target} onChange={e => setTarget(e.target.value)} aria-label="Agent to grant">
        <option value="">Choose an agent</option>
        {agents.map(m => <option key={m.role_key} value={m.role_key}>{m.display_name || m.role_key}</option>)}
        {agents.length > 1 && <option value="*">Every agent ({agents.length})</option>}
      </select></label>
    <GatedButton permission="agent_ability:assign" projectId={projectId} type="button" className="kit-btn kit-btn-primary"
      disabled={!target || !reviewGate.allowed} onClick={() => void enable()}
      title={reviewGate.allowed ? "Grant the listed tools to the chosen agent" : reviewGate.reason}>
      <ShieldCheck size={15} aria-hidden="true"/>{busy ? "Applying…" : (row.properties?.runtime_writes?.length ? "Grant tools" : "Grant reads")}</GatedButton>
    {message && <span role="status">{message}</span>}
  </fieldset>;
}
