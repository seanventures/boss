"use client";

import React, { useEffect, useState } from "react";
import { GatedButton, useGate } from "../../components/gated";
import { formatDate } from "../../lib/datetime";
import { mcpApi, type BackgroundReads, type CrewMember, type McpServer } from "../../lib/kit-api";
import { useIdentityVersion } from "../../lib/use-agent-identities";
import "./mcp-background-reads.css";
import { agentName } from "./kit-copy";

export function BackgroundReadsSetup({ projectId, server, actor, crew, onChanged }: {
  projectId: string; server: McpServer; actor: string; crew: CrewMember[]; onChanged: () => void;
}) {
  useIdentityVersion(); // agent names repaint when identities load
  const [access, setAccess] = useState<BackgroundReads | null>(null);
  const [open, setOpen] = useState(false);
  const [selection, setRoles] = useState<string[] | null>(null);
  const roles = selection ?? (access?.default_roles ?? []).filter(role =>
    !access?.grants.length || access.grants.some(grant => grant.roles.includes(role)));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [version, reload] = useState(0);
  useEffect(() => {
    if (!open) return;
    let live = true;
    setAccess(null); setError("");
    mcpApi.backgroundReads(projectId, server.id).then(r => {
      if (!live) return;
      if (r.ok) setAccess(r.data); else setError(r.error);
    });
    return () => { live = false; };
  }, [open, projectId, server, version]);
  useEffect(() => setRoles(null), [projectId, server.id]);
  const needsInvocation = roles.filter(role => access?.needs_invocation.includes(role));
  const passportGate = useGate("agent_passport:manage");
  const authorize = async () => {
    if (!access || !roles.length || busy) return;
    setBusy(true); setError("");
    try {
      const r = await mcpApi.authorizeReads(projectId, actor, server.id, roles, access.tools, needsInvocation.length > 0);
      if (r.ok) { setRoles(null); reload(v => v + 1); onChanged(); }
      else setError(r.error);
    } finally { setBusy(false); }
  };
  return <details className="mcp-background-reads" open={open} onToggle={e => setOpen(e.currentTarget.open)}>
    <summary>Authorize background reads</summary>
    {error && <p role="alert">{error} <button type="button" className="kit-link" onClick={() => reload(v => v + 1)}>Refresh</button></p>}
    {!access && !error && open && <p role="status">Checking access…</p>}
    {access && <>
      {access.grants.map(g => <p key={g.id}>{g.roles.map(agentName).join(", ")} · {g.tools.join(", ")} · {g.expires_at ? "Expires " + formatDate(g.expires_at) : "Until revoked"}</p>)}
      {!access.connected ? <p>Connect your account above to enable background reads.</p> : !access.tools.length ?
        <p>Review this connector and allow its read tools first.</p> : <>
          <p>Selected agents can use your account for these reads {access.default_days ? `for ${access.default_days} days` : "until revoked"}. Manage access in My account › Agents for me.</p>
          <p><code>{access.tools.join(", ")}</code></p>
          <fieldset disabled={busy}><legend>Project agents</legend>
            {crew.filter(m => m.role_key !== "human").map(m => <label key={m.role_key} className="kit-chip">
              <input type="checkbox" checked={roles.includes(m.role_key)} onChange={e => setRoles(e.target.checked
                ? [...roles, m.role_key] : roles.filter(r => r !== m.role_key))}/>{m.display_name || agentName(m.role_key)}</label>)}
          </fieldset>
          {needsInvocation.length > 0 && <div className="mcp-passport-note">
            <p>{needsInvocation.length <= 2 ? `Enables tool invocation on the organization Passports for ${needsInvocation.map(agentName).join(" and ")}.`
              : `Enables tool invocation on ${needsInvocation.length} organization Passports.`} Other connections require their own access.</p>
            {needsInvocation.length > 2 && <details><summary>View affected agents</summary><p>{needsInvocation.map(agentName).join(", ")}</p></details>}
            {!passportGate.allowed && <p>A Passport administrator must enable this permission.</p>}
          </div>}
          <GatedButton permission="delegation:grant" type="button" className="kit-btn kit-btn-primary"
            disabled={!roles.length || busy || (needsInvocation.length > 0 && !passportGate.allowed)} onClick={() => void authorize()}>{busy ? "Authorizing…" : "Authorize selected agents"}</GatedButton>
        </>}
    </>}
  </details>;
}
