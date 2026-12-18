"use client";

/**
 * The MCP drawer (spec §5.5): the ability drawer's sections for one server, Connection (URL and
 * sign-in, Save & test), Tools (Allow, Ask, Off per tool, replacing the "tool = tier" box),
 * Agents, Used in, plus `More` (the data boundary), collapsed. A token is typed once and never
 * shown again; a URL change voids the review (the API does it, the drawer says it).
 */
import { GatedButton, useGate } from "../../components/gated";
import React, { useState } from "react";
import { useIdentityVersion } from "../../lib/use-agent-identities";
import { DotsThree, Star, SlidersHorizontal, ArrowsClockwise, ArrowCounterClockwise } from "@phosphor-icons/react";
import { hasPublishedReads, McpAgentSetup } from "./mcp-agent-setup";
import { McpConnectionView, sourceName } from "./mcp-connection-view";
import type { McpInventoryEntry } from "../../lib/kit-api";

import type { Ability, AbilityStatus, KitTool, ToolPolicy } from "../../lib/kit-types";
import { mcpApi, type CrewMember, type McpAuthInput, type McpServer } from "../../lib/kit-api";
import { AgentAvatar } from "../agent-avatar";
import { showToast } from "../client-forms";
import { StatusPill } from "./ability-card";
import { Section } from "./ability-drawer";
import { plural, POLICY_LABEL, PROVENANCE, shortError, TIP, agentName } from "./kit-copy";
import { serverProvenance } from "./library";
import { PolicySeg, ReviewRow, RiskDot } from "./tools-section";
import { TrySection } from "./try-section";
import { BackgroundReadsSetup } from "./mcp-background-reads";
import { AccessGrantsList, SignInSection } from "./mcp-signin";
import { HeadersSection } from "./mcp-headers";

/** Provenance only BOSS's own seed writes (engine mcp_auth.SEEDED_SOURCES). */
const SEEDED_SOURCES = new Set(["builtin", "builtin_edited"]);

/** The Kit abilities a server backs (Library docs for context7; Web research and Web search for
 *  web-intel). Their recommendations star the drawer's agents and their Try it runs here too. */
export function abilitiesOfServer(abilities: Ability[], name: string): Ability[] {
  return abilities.filter((a) => a.mcp.some((m) => m.name === name) || (a.mcp_names ?? []).includes(name)
    || a.tools.some((t) => t.ref.startsWith(`mcp:${name}.`)));
}

/** The server with one agent's grant added or taken, as the list will say once re-read. */
export function withAgent(server: McpServer, role: string, on: boolean, tools: string[] = []): McpServer {
  const refs = server.references ?? { custom_steps: [], skills: [], agents: [] };
  const agents = refs.agents.filter((a) => a.role_key !== role);
  return { ...server, references: { ...refs, agents: on ? [...agents, { role_key: role, tools }] : agents } };
}

export function serverStatus(s: McpServer, holders: number): AbilityStatus {
  if (s.credential_policy === "per_user" && /CredentialUnavailable|CredentialNeedsReauth/.test(s.last_error ?? "")) return "setup";
  // AN OAUTH SERVER WHOSE SHARED SIGN-IN IS MISSING OR EXPIRED (BOSSAPP-846) needs a person to
  // sign in before anything else about it matters (its probe answers 401 until then).
  if (s.auth?.type === "oauth" && s.auth_status !== "connected"
      && (s.credential_policy ?? "shared") !== "per_user" && s.credential_policy !== "per_agent") return "setup";
  if (s.reachable === false) return "failing";
  if (s.enabled && !s.trusted) return "review";
  if (!s.enabled) return "off";
  if (holders === 0) return "unheld";
  return "ready";
}

function toolTier(s: McpServer, name: string): number {
  const own = s.tool_risk_overrides?.[name];
  return typeof own === "number" ? own : s.risk_tier;
}

function effective(tier: number, chosen: string | undefined): ToolPolicy {
  const p = (chosen === "allow" || chosen === "ask" || chosen === "off") ? chosen : tier <= 1 ? "allow" : tier === 2 ? "ask" : "off";
  return p === "allow" && tier >= 2 ? "ask" : p;
}

export function McpDrawer({ projectId, actor, server, crew, abilities = [], onClose, onChanged, onRemoved, imported }: {
  projectId: string; actor: string; server: McpServer; crew: CrewMember[]; abilities?: Ability[];
  imported?: McpInventoryEntry;
  onClose: () => void;
  /** `next`: the server as this change left it, shown at once while the list is re-read. */
  onChanged: (next?: McpServer) => void;
  onRemoved: () => void;
}) {
  useIdentityVersion(); // names repaint when identities load
  const [url, setUrl] = useState(server.url);
  const [authType, setAuthType] = useState<McpAuthInput["type"]>((server.auth?.type as McpAuthInput["type"]) ?? "none");
  const [header, setHeader] = useState(server.auth?.header_name ?? "");
  const [secret, setSecret] = useState("");
  const [replacing, setReplacing] = useState(false);
  const [error, setError] = useState<{ field: string | null; message: string } | null>(null);
  const [busy, setBusy] = useState(false);
  const [menu, setMenu] = useState(false);
  const [confirm, setConfirm] = useState(false);
  const personalOnly = server.credential_policy === "per_user";
  const holders = (server.references?.agents ?? []).map((a) => a.role_key);
  const status = serverStatus(server, holders.length);
  const prov = PROVENANCE[serverProvenance(server)];
  const backs = abilitiesOfServer(abilities, server.name);
  const recommended = new Set(backs.flatMap((a) => a.recommended));
  const tries = backs.filter((a) => a.try);
  const ordered = [...crew].sort((a, b) =>
    Number(recommended.has(b.role_key)) - Number(recommended.has(a.role_key))
    || agentName(a.role_key).localeCompare(agentName(b.role_key)));

  // v1.5.3: in Operations, BOSS reviews the reads a server's own annotations declare (vigil/read_review.py).
  const autoReview = (server.provenance?.auto_review ?? null) as { server?: boolean; tools?: Record<string, string> } | null;
  const autoTools: Record<string, string> = autoReview?.tools ?? {};
  const autoReviewed = Object.values(autoTools).includes("read") && !(autoReview as { reverted_by?: string } | null)?.reverted_by;
  const tools: KitTool[] = server.tools.map((t) => {
    const tier = Math.max(toolTier(server, t.name), ["catalog", "write"].includes(t["x-boss-access"] ?? "") ? 2 : 0) as 0 | 1 | 2 | 3;
    return { ref: `mcp:${server.name}.${t.name}`, label: t.name, tier,
             policy: t["x-boss-access"] === "catalog" ? "off" : effective(tier, server.tool_policy?.[t.name]), floor: tier >= 2 ? "ask" : null, kind: "mcp" };
  });

  const saveTest = async () => {
    setBusy(true); setError(null);
    if (authType === "oauth") {
      // OAUTH (BOSSAPP-846): nothing to test until someone signs in; save, then Sign in below.
      const r = await mcpApi.update(projectId, actor, server.id, { url, auth: { type: "oauth" } });
      setBusy(false);
      if (!r.ok) { setError({ field: r.field ?? null, message: r.error }); showToast("error", shortError(r.error)); return; }
      showToast("success", "Saved, sign in below");
      onChanged();
      return;
    }
    const auth: McpAuthInput = { type: authType, ...(authType === "header" ? { header_name: header } : {}),
                                 ...(secret ? { secret } : {}) };
    if (secret || url !== server.url || authType === "none") {
      // TEST WHAT WAS TYPED FIRST. With no new token typed, the stored one is used by the API
      // only after save, so a URL-only change is tested by saving and probing.
      // A SERVER BOSS SHIPPED, AT ITS OWN ADDRESS, is checked through its saved row after the save
      // (the probe below): a typed test of mcp-tools is refused, and only the row carries BOSS's
      // sign-in there (R5-2). Any other server, or a new address, is tested as typed first.
      const seededHere = SEEDED_SOURCES.has(String(server.provenance?.source ?? "")) && url === server.url;
      if ((secret || authType === "none") && !seededHere) {
        const t = await mcpApi.test(projectId, actor, url, auth);
        if (!t.ok || !t.data.ok) {
          setBusy(false);
          const message = t.ok ? String(t.data.error ?? "Can't reach server") : t.error;
          setError({ field: secret ? "secret" : "url", message });
          showToast("error", `Test failed, ${shortError(message)}`);
          return;
        }
      }
    }
    // An unchanged URL is not sent: an edit of the sign-in alone never reads as a re-point (the
    // API's internal-host check applies only to a URL that changes).
    const r = await mcpApi.update(projectId, actor, server.id, { ...(url !== server.url ? { url } : {}), auth });
    if (!r.ok) { setBusy(false); setError({ field: r.field ?? null, message: r.error }); showToast("error", shortError(r.error)); return; }
    const probe = await mcpApi.list(projectId, "now");
    setBusy(false);
    const fresh = probe.ok ? probe.data.items.find((x) => x.id === server.id) : null;
    if (!fresh || fresh.reachable !== true) {
      setError({ field: "url", message: fresh?.last_error ?? "Connection could not be verified" });
      showToast("error", "Connection could not be verified");
    } else {
      showToast("success", `Connected, ${plural(fresh?.tools.length ?? server.tools.length, "tool")}`);
    }
    setSecret(""); setReplacing(false);
    onChanged();
  };

  const pick = async (tool: KitTool, policy: ToolPolicy) => {
    const r = await mcpApi.policy(projectId, actor, server.id, tool.label, policy);
    if (!r.ok) { showToast("error", shortError(r.error)); return; }
    showToast("success", `${tool.label}, ${POLICY_LABEL[policy]}`);
    onChanged();
  };

  const toggleAgent = async (role: string) => {
    const on = holders.includes(role);
    const reads = imported && hasPublishedReads(imported) ? [...(imported.properties?.runtime_tools ?? []), ...(imported.properties?.runtime_writes ?? [])] : undefined;
    const r = on ? await mcpApi.revoke(projectId, actor, server.id, role)
      : reads?.length ? await mcpApi.roleTools(projectId, actor, server.id, role, reads)
      : await mcpApi.grant(projectId, actor, server.id, role);
    if (!r.ok) { showToast("error", shortError(r.error)); return; }
    showToast("success", on ? `Took ${server.name} from ${agentName(role)}` : `Gave ${server.name} to ${agentName(role)}`);
    // SHOWN NOW (K12): the row and this drawer say who holds it the moment the grant lands,
    // then the list is re-read.
    onChanged(withAgent(server, role, !on, reads));
  };

  const toggleOn = async () => {
    setMenu(false);
    const r = await mcpApi.update(projectId, actor, server.id, { enabled: !server.enabled });
    if (!r.ok) { showToast("error", shortError(r.error)); return; }
    showToast("success", server.enabled ? `${server.name} off` : `${server.name} on`);
    onChanged();
  };

  // A SERVER THE SSRF GUARD REFUSED FOR ITS PRIVATE ADDRESS (audit C-03) — one that was off at
  // upgrade time, say — is allowed here by a person, recorded in the audit log.
  const refusedAsPrivate = !server.private_destination
    && /loopback, private or link-local address/.test(server.last_error ?? "");
  const allowPrivate = async () => {
    setMenu(false);
    const r = await mcpApi.update(projectId, actor, server.id, { allow_private_address: true });
    if (!r.ok) { showToast("error", shortError(r.error)); return; }
    showToast("success", `Allowed ${server.name}'s private address`);
    onChanged();
  };

  const remove = async () => {
    setConfirm(false);
    const r = await mcpApi.remove(projectId, actor, server.id, holders.length > 0);
    if (!r.ok) { showToast("error", shortError(r.error)); return; }
    showToast("success", `Removed ${server.name}`);
    onRemoved();
  };

  const boundaryGate = useGate("mcp_server:review");
  const boundary = async (value: string) => {
    const r = await mcpApi.update(projectId, actor, server.id, { data_boundary: value });
    if (!r.ok) { showToast("error", shortError(r.error)); return; }
    showToast("success", "Saved");
    onChanged();
  };

  return (
    <McpConnectionView name={imported?.name ?? server.name} description={server.description ?? server.url}
      registrationName={server.name} imported={imported} onClose={onClose}
      status={<StatusPill status={status} tip={server.last_error ?? (status === "review" ? TIP.review : undefined)}/>}
      origin={<span className="kit-chip" data-tip={prov.tip}>{imported ? sourceName(imported.source) : prov.label}</span>}
      actions={
        <span className="kit-confirm-wrap">
          <button type="button" className="kit-icon-btn" aria-label="More" onClick={() => setMenu((m) => !m)}><DotsThree size={18} /></button>
          {menu ? (
            <span className="kit-pop kit-menu" role="menu">
              <GatedButton permission="mcp_server:review" type="button" role="menuitem" onClick={() => void toggleOn()}>{server.enabled ? "Turn off" : "Turn on"}</GatedButton>
              {refusedAsPrivate ? (
                <GatedButton permission="mcp_server:review" type="button" role="menuitem" data-testid="kit-mcp-allow-private"
                             data-tip="This server is on a loopback or private network address. Allowing it is recorded in the audit log."
                             onClick={() => void allowPrivate()}>Allow this private address</GatedButton>
              ) : null}
              <GatedButton permission="mcp_server:review" type="button" role="menuitem" data-testid="kit-mcp-remove" onClick={() => { setMenu(false); setConfirm(true); }}>Remove</GatedButton>
            </span>
          ) : null}
          {confirm ? (
            <span className="kit-pop" role="dialog" aria-label="Confirm remove" data-testid="kit-mcp-remove-confirm">
              <strong>Remove {server.name}?</strong>
              {holders.length ? <span>Agents lose {server.name}</span> : null}
              <span className="kit-pop-actions">
                <GatedButton permission="mcp_server:review" type="button" className="kit-btn kit-btn-danger kit-btn-sm" data-testid="kit-mcp-remove-yes" onClick={() => void remove()}>Remove</GatedButton>
                <button type="button" className="kit-btn kit-btn-sm" onClick={() => setConfirm(false)}>Cancel</button>
              </span>
            </span>
          ) : null}
        </span>
      }
      account={<>
          <SignInSection projectId={projectId} actor={actor} server={server} crew={crew} onChanged={() => { setError(null); onChanged(); }} />
          {(personalOnly || server.credential_policy === "per_user_fallback") && <BackgroundReadsSetup key={projectId + server.id} projectId={projectId} server={server} actor={actor} crew={crew} onChanged={onChanged} />}
      </>}
      settings={<>
          <label className="kit-field">
            <span className="kit-field-label">Server URL</span>
            <input type="text" value={url} spellCheck={false} data-testid="kit-mcp-url" onChange={(e) => setUrl(e.target.value)} />
            {error?.field === "url" ? <span className="kit-field-err" role="alert" data-tip={error.message}>{shortError(error.message)}</span> : null}
          </label>
          <div className="kit-field">
            <span className="kit-field-label">Authentication method</span>
            <span className="kit-seg kit-seg-sm" role="radiogroup" aria-label="Auth">
              {(["none", "bearer", "header", "oauth"] as const).map((t) => (
                <button key={t} type="button" role="radio" aria-checked={authType === t} data-testid={`kit-mcp-auth-${t}`}
                        data-tip={t === "oauth" ? "Sign in with the provider's account (OAuth); tokens stay in BOSS's vault" : undefined}
                        onClick={() => setAuthType(t)}>{t === "none" ? "None" : t === "bearer" ? "Bearer token" : t === "header" ? "Header" : "OAuth"}</button>
              ))}
            </span>
          </div>
          {authType === "header" ? (
            <label className="kit-field">
              <span className="kit-field-label">Header</span>
              <input type="text" value={header} spellCheck={false} placeholder="X-API-Key" onChange={(e) => setHeader(e.target.value)} />
            </label>
          ) : null}
          {!personalOnly && authType !== "none" && authType !== "oauth" ? (
            server.auth?.set && !replacing ? (
              <div className="kit-field" data-testid="kit-mcp-secret-set">
                <span className="kit-field-label">Token</span>
                <span className="kit-secret-set">Set</span>
                <button type="button" className="kit-link" onClick={() => setReplacing(true)}>Replace</button>
              </div>
            ) : (
              <label className="kit-field">
                <span className="kit-field-label">Token</span>
                <input type="password" value={secret} autoComplete="new-password" data-testid="kit-mcp-secret"
                       onChange={(e) => setSecret(e.target.value)} />
                {error?.field === "secret" ? <span className="kit-field-err" role="alert" data-tip={error.message}>{shortError(error.message)}</span> : null}
              </label>
            )
          ) : null}
          {error && error.field !== "url" && error.field !== "secret" ? <div className="kit-err" role="alert" data-tip={error.message}>{shortError(error.message)}</div> : null}
          <div className="kit-actions mcp-server-actions">
            <GatedButton permission="mcp_server:review" type="button" className="kit-btn kit-btn-primary" disabled={busy || !url.trim()} data-testid="kit-mcp-save"
                    onClick={() => void saveTest()}><ArrowsClockwise size={16} aria-hidden="true" />{busy ? "Testing…" : personalOnly ? "Save & test server settings" : authType === "oauth" ? "Save" : "Save & test"}</GatedButton>
          </div>
          <details className="mcp-advanced">
            <summary><SlidersHorizontal size={18} aria-hidden="true" />Advanced headers</summary>
            <HeadersSection projectId={projectId} actor={actor} serverId={server.id} />
          </details>
      </>}
      tools={<>
          {!server.trusted && server.enabled ? (
            <ReviewRow server={{ server_id: server.id, name: server.name, url: server.url }} projectId={projectId} actor={actor}
                       tools={tools} onReviewed={() => onChanged()} />
          ) : null}
          {autoReviewed ? (
            <div className="kit-actions" data-testid="kit-mcp-auto-reviewed">
              <span className="kit-faint"
                    data-tip="When this server was added, BOSS reviewed the tools its own annotations mark read-only, and nothing flags as a write, as reads (tier 0, Allow). Every other tool waits for approval. Turn any tool Off or to Ask here; a sync never changes it back.">
                Reads auto-reviewed from server annotations
              </span>
              <GatedButton permission="mcp_server:review" type="button" className="kit-btn" disabled={busy}
                data-testid="kit-mcp-auto-review-undo"
                title="Take back every read BOSS reviewed here, and its review of the server. Your own tool choices stay."
                onClick={async () => {
                  setBusy(true);
                  try {
                    const result = await mcpApi.revertAutoReview(projectId, actor, server.id);
                    if (!result.ok) { setError({ field: null, message: result.error }); return; }
                    onChanged();
                  } finally { setBusy(false); }
                }}><ArrowCounterClockwise size={16} aria-hidden="true" />Undo auto-review</GatedButton>
            </div>
          ) : null}
          {tools.length === 0 ? <div className="kit-faint">No tools yet</div> : null}
          {tools.map((t) => (
            <div key={t.ref} className="kit-tool" data-testid={`kit-tool-${t.ref}`}>
              <span className="kit-tool-label" data-tip={server.tools.find((x) => x.name === t.label)?.description || t.label}>{t.label}</span>
              <RiskDot tier={t.tier} />
              {autoTools[t.label] === "read" ? <small data-testid={`kit-tool-auto-${t.ref}`} data-tip="Auto-reviewed from server annotations">auto</small> : null}
              {server.tools.find(x => x.name === t.label)?.["x-boss-access"] === "catalog"
                ? <small>Available in provider · needs workstation grant</small>
                : <PolicySeg tool={t} permission="mcp_server:review" onPick={(p) => void pick(t, p)} />}
              {t.tier !== 0 && !["catalog", "write"].includes(server.tools.find(x => x.name === t.label)?.["x-boss-access"] ?? "") ? <GatedButton permission="mcp_server:review" type="button" className="kit-btn"
                disabled={busy || !server.trusted} title="Only after verifying this tool cannot modify upstream data. This does not change its Allow/Ask/Off policy."
                onClick={async () => {
                  if (!window.confirm(`Have you verified that ${t.label} only reads data? This marks it tier 0 for connected-read chat. Do not approve write tools.`)) return;
                  setBusy(true);
                  try {
                    const result = await mcpApi.update(projectId, actor, server.id, {
                      tool_risk_overrides: { ...server.tool_risk_overrides, [t.label]: 0 },
                    });
                    if (!result.ok) { setError({ field: null, message: result.error }); return; }
                    onChanged();
                  } finally { setBusy(false); }
                }}>Review as read-only</GatedButton> : null}
            </div>
          ))}
      </>}
      agents={<>
          {imported && hasPublishedReads(imported) && <details className="mcp-advanced"><summary>Project access defaults</summary>
            <McpAgentSetup row={imported} projectId={projectId} actor={actor} crew={crew} onEnabled={() => onChanged()}/>
          </details>}
          {tools.some(t => t.tier === 0 && t.policy === "allow") && server.enabled && server.trusted &&
            <GatedButton permission="agent_ability:assign" projectId={projectId} className="kit-btn" type="button" disabled={busy}
              onClick={async () => {
                setBusy(true);
                try {
                  const r = await mcpApi.applyProjectReadDefaults(projectId, actor, server.id);
                  if (!r.ok) { showToast("error", shortError(r.error)); return; }
                  showToast("success", r.data.added ? `Granted reviewed reads to ${r.data.added} more project agents` : "Project agents are up to date");
                  onChanged();
                } finally { setBusy(false); }
              }}>Apply reviewed reads to all project agents</GatedButton>}
          <AccessGrantsList projectId={projectId} actor={actor} serverId={server.id} onChanged={() => onChanged()} />
          {/* SAID BEFORE IT IS GRANTED (ent review should-fix 5): switching an agent on here also
              grants the reviewed write actions, so they are listed, as mcp-agent-setup lists them. */}
          {imported && hasPublishedReads(imported) && !!imported.properties?.runtime_writes?.length && (
            <p className="kit-faint" data-testid="kit-mcp-agent-writes">
              Switching an agent on also grants actions requiring approval · {imported.properties.runtime_writes.join(", ")}
            </p>
          )}
          <ul className="kit-agent-grid">
            {ordered.map((c) => {
              const on = holders.includes(c.role_key);
              return (
                <li key={c.role_key} className="kit-agent" data-on={on} data-testid={`kit-mcp-agent-${c.role_key}`}>
                  <AgentAvatar agent={c.role_key} size={24} aiBadge={false} />
                  <span className="kit-agent-name" data-tip={c.display_name ?? c.role_key}>{agentName(c.role_key)}</span>
                  {recommended.has(c.role_key) ? (
                    <span className="kit-star" data-tip={`In ${c.display_name ?? agentName(c.role_key)}'s default loadout`}
                          data-testid={`kit-mcp-agent-rec-${c.role_key}`}>
                      <Star size={12} weight="fill" aria-label="Recommended" />
                    </span>
                  ) : null}
                  <GatedButton permission="agent_ability:assign" type="button" role="switch" aria-checked={on} className="kit-switch"
                          aria-label={`${agentName(c.role_key)} holds ${server.name}`}
                          data-testid={`kit-mcp-agent-toggle-${c.role_key}`} onClick={() => void toggleAgent(c.role_key)} />
                </li>
              );
            })}
          </ul>
      </>}
      usage={<>
          {(server.references?.custom_steps.length ?? 0) + (server.references?.skills.length ?? 0) === 0
            ? <div className="kit-faint">Not in any workflow</div>
            : (
              <ul className="kit-used">
                {server.references?.custom_steps.map((s) => <li key={s.step_key} data-user-text>{s.label || s.step_key}</li>)}
                {server.references?.skills.map((s) => <li key={s.skill_key} data-user-text>{s.label || s.skill_key}</li>)}
              </ul>
            )}
      </>}>
        {tries.map((a) => (
          <Section key={a.key} id={`try-${a.key}`} label={tries.length > 1 ? `Try it, ${a.label}` : "Try it"} tip={TIP.tryIt}>
            <TrySection ability={a} projectId={projectId} actor={actor} />
          </Section>
        ))}
        <details className="kit-more">
          <summary>More</summary>
          <label className="kit-field">
            <span className="kit-field-label" data-tip={TIP.dataBoundary}>Data boundary</span>
            <select {...boundaryGate.props} disabled={!boundaryGate.allowed} value={server.data_boundary} onChange={(e) => void boundary(e.target.value)}>
              {["public", "internal", "confidential", "restricted", "local-only"].map((b) => <option key={b} value={b}>{b}</option>)}
            </select>
          </label>
        </details>
    </McpConnectionView>
  );
}
