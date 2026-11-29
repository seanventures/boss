"use client";

import React, { useState } from "react";
import { ShieldCheck } from "@phosphor-icons/react";
import { GatedButton } from "../../components/gated";
import { mcpApi, type McpInventoryEntry } from "../../lib/kit-api";

export function hasPublishedReads(row: McpInventoryEntry) {
  return Boolean((row.server_id || row.state === "available") && row.properties?.auth === "oauth"
    && row.properties?.url && row.properties.runtime_tools?.length);
}

export function McpAgentSetup({ row, projectId, actor, onEnabled }: {
  row: McpInventoryEntry; projectId: string; actor: string; onEnabled: (id: string) => void;
}) {
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  if (!hasPublishedReads(row)) return null;
  async function enable() {
    setBusy(true);
    setMessage("");
    try {
      const result = await mcpApi.enableImportedReads(projectId, actor, row);
      if (result.ok) {
        setMessage("Project defaults applied. Individual opt-outs are preserved.");
        onEnabled(result.data.server_id);
      } else setMessage(result.error);
    } finally { setBusy(false); }
  }
  return <fieldset className="mcp-agent-setup" disabled={busy}>
    <legend>Project agent access</legend>
    <small>Every project agent can use these reads with the requesting person’s connected account. Agents switched off stay off.</small>
    <code>{row.properties?.runtime_tools?.join(", ")}</code>
    <GatedButton permission="mcp_server:review" type="button" className="kit-btn kit-btn-primary"
      onClick={() => void enable()} title="Mark these tools read-only and grant them to every project agent">
      <ShieldCheck size={15} aria-hidden="true"/>{busy ? "Applying…" : "Apply to project agents"}</GatedButton>
    {message && <span role="status">{message}</span>}
  </fieldset>;
}
