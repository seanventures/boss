"use client";

import React, {useState} from "react";
import {ShieldCheck} from "@phosphor-icons/react";
import {useGate} from "../../components/gated";
import {mcpApi, type BackgroundReads, type McpServer} from "../../lib/kit-api";
import {sourcesUrl, taskUrl, type VigilSource, type VigilTask} from "../../lib/vigil";
import {Btn, Card, ReadError, useHere, useVigilRead} from "./kit";
import {vgWrite} from "./write";
import {formatDate} from "../../lib/datetime";

const roles = ["vigil_validator", "vigil_root_cause"];
const names = ["Vigil Validator", "Vigil Root Cause"];

export function TaskConnectorAccess({task, actor, onChanged}: {task: VigilTask; actor: string; onChanged: () => void}) {
  const sourceId = task.definition?.source_id;
  const sources = useVigilRead<{sources: VigilSource[]}>(sourceId ? sourcesUrl() : null);
  const source = sources.data?.sources.find(s => s.id === sourceId);
  const id = source?.kind === "mcp" ? String(source.config.server_id ?? "") : "";
  const server = useVigilRead<{items: McpServer[]}>(id ? `/api/mcp?project_id=${encodeURIComponent(task.project_id)}&server_id=${encodeURIComponent(id)}&check=none` : null);
  const connector = server.data?.items.find(s => s.id === id);
  const personal = ["per_user", "per_user_fallback"].includes(connector?.credential_policy ?? "");
  const access = useVigilRead<BackgroundReads>(personal ? `/api/mcp?view=background_reads&project_id=${encodeURIComponent(task.project_id)}&server_id=${encodeURIComponent(id)}` : null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const here = useHere();
  const passport = useGate("agent_passport:manage");
  if (sources.error || server.error || access.error) {
    const failed = sources.error ? sources : server.error ? server : access;
    return <ReadError error={failed.error} what="Task connector access" onRetry={failed.refresh}/>;
  }
  if (!source || !connector || !personal || !access.data) return null;
  const scope = access.data;
  const tools = [...new Set([source.config.dashboard_tool, source.config.query_tool].filter((t): t is string => typeof t === "string" && !!t))];
  const eligible = roles.every(r => scope.default_roles.includes(r));
  const reviewed = tools.length > 0 && [source.config.dashboard_tool, source.config.query_tool].every(t => typeof t === "string" && scope.tools.includes(t));
  const missing = names.filter((_, i) => scope.needs_invocation.includes(roles[i]));
  const grant = scope.grants.find(g => roles.every(r => g.roles.includes(r)) && tools.every(t => g.tools.includes(t)));
  const assigned = roles.every(r => connector.references?.agents?.some(a => a.role_key === r && (!a.tools.length || tools.every(t => a.tools.includes(t)))));
  const standing = scope.vigil_delegation_state === "ok";
  const restricted = scope.vigil_delegation_state === "restricted";
  const ready = Boolean((grant || standing) && !missing.length && assigned && reviewed && scope.connected && eligible);
  const needsLink = Boolean(task.schedule && task.schedule.authority?.state !== "linked");
  const configure = async () => {
    setBusy(true); setError("");
    try {
      if (!ready) {
        const result = await mcpApi.authorizeReads(task.project_id, actor, id, roles, tools, missing.length > 0);
        if (!result.ok) { setError(result.error); return; }
      }
      if (needsLink) {
        const link = await vgWrite(`${taskUrl(task.id)}/schedule/authority`, {}, "Link schedule", "POST", {quiet: true, ownError: true});
        if (!link.ok) { setError(link.error || "Schedule access could not be linked."); return; }
      }
      onChanged();
    } finally { access.refresh(); server.refresh(); setBusy(false); }
  };
  if (restricted && !grant) return <Card title="Connector access" testId="vg-task-connector-access">
    <span>Your Vigil delegation is restricted. Review it in <a href="/account/agents">Agents for me</a>.</span>
  </Card>;
  return <Card title="Connector access" testId="vg-task-connector-access">
    <div className="vg-col">
      <strong>{connector.name} · {ready ? "Reads authorized" : "Setup required"}</strong>
      <span className="vg-s">Vigil Validator and Vigil Root Cause · {tools.join(", ")}</span>
      {ready ? <span className="vg-s">{standing ? "Covered by your Vigil delegation." : grant?.expires_at ? `Authorized through ${formatDate(grant.expires_at)}.` : "Authorized until revoked."}</span>
        : !scope.connected || !eligible || !reviewed ? <span>{!scope.connected ? "Connect your account" : !eligible ? "Enable the task agents" : "Review the metric tools"} in <a className="text-link" href={here({area:"skills",project_id:task.project_id,tab:"library",lib:"mcp",mcp:id,task:null})}>connector settings</a>.</span>
        : <span className="vg-s">Use your connected account {scope.default_days ? `for ${scope.default_days} days` : "until revoked"}. {missing.length > 0 && `This enables tool invocation on the organization Passports for ${missing.join(" and ")}.`}</span>}
      {scope.connected && eligible && reviewed && (!ready || needsLink) && <Btn icon={ShieldCheck} primary busy={busy} disabled={!actor || (missing.length > 0 && !passport.allowed)}
        permission={ready ? "vigil:manage" : "delegation:grant"} onClick={configure}>{ready ? "Link schedule" : "Authorize task reads"}</Btn>}
      {missing.length > 0 && !passport.allowed && <span className="vg-s">A Passport administrator can enable tool invocation for these agents.</span>}
      {error && <span className="vg-err" role="alert">{error}</span>}
    </div>
  </Card>;
}
