"use client";

/**
 * SIGN IN AND WHOSE ACCOUNT (BOSSAPP-846, 847) and TOOLS GRANTED ON REQUEST (BOSSAPP-848), for the
 * MCP drawer.
 *
 *   Whose account   [Shared] [Each person] [Person, else shared] [Each agent]
 *   Shared          Connected as alice@acme.com            [Reconnect]
 *   You             Not signed in                          [Use my own account]
 *   Agents          pm  ✓ Connected                        [Sign in as pm]
 *
 * Sign in opens the provider in a new tab (BOSS's callback closes the loop there); the drawer
 * re-reads when the tab gives focus back. Saved tokens are never returned to the browser;
 * personal bearer credentials can be entered once and are cleared after submission.
 */
import { GatedButton } from "../../components/gated";
import React, { useRef, useCallback, useEffect, useState } from "react";
import { UserCircle, ArrowSquareOut, ArrowsClockwise, LinkBreak, CheckCircle, FloppyDisk } from "@phosphor-icons/react";

import {
  mcpApi, type AccessGrant, type CredentialPolicy, type CrewMember, type McpCredential, type McpCredentials,
  type McpServer,
} from "../../lib/kit-api";
import { useIdentityVersion } from "../../lib/use-agent-identities";
import { showToast } from "../client-forms";
import { accountSignInError, agentName, plural, shortError } from "./kit-copy";

export const POLICY_LABELS: Record<CredentialPolicy, { label: string; tip: string }> = {
  shared: { label: "Shared", tip: "Calls use one shared account" },
  per_user: { label: "Each person", tip: "A call uses the account of the person it is for; agents only with that person's grant" },
  per_user_fallback: { label: "Person, else shared", tip: "The person's own account when they have one, otherwise the shared sign-in" },
  per_agent: { label: "Each agent", tip: "Every agent signs in with its own account" },
};

const STATUS_WORDS: Record<string, string> = {
  connected: "Connected", active: "Connected", needs_reauth: "Needs reconnect", not_connected: "Not signed in",
};

function who(c: McpCredential): string {
  if (c.subject_kind === "org") return "Shared";
  if (c.subject_kind === "agent") return agentName(c.subject_id);
  return c.mine ? "You" : (c.connected_as ?? "A person");
}

export function useCredentials(projectId: string, serverId: string) {
  const [data, setData] = useState<McpCredentials | null>(null);
  const reload = useCallback(async () => {
    const r = await mcpApi.credentials(projectId, serverId);
    if (r.ok && Array.isArray(r.data?.credentials)) setData(r.data);
  }, [projectId, serverId]);
  useEffect(() => {
    void reload();
    // Back from the provider's tab: the sign-in finished there, so read again.
    const onFocus = () => void reload();
    window.addEventListener("focus", onFocus);
    return () => window.removeEventListener("focus", onFocus);
  }, [reload]);
  return { data, reload };
}

export function SignInSection({ projectId, actor, server, crew, onChanged }: {
  projectId: string; actor: string; server: McpServer; crew: CrewMember[]; onChanged: () => void;
}) {
  useIdentityVersion();
  const { data, reload } = useCredentials(projectId, server.id);
  const [busy, setBusy] = useState(false);
  const [personalToken, setPersonalToken] = useState("");
  const [connectionResult, setConnectionResult] = useState<string | null>(null);
  const [signInUrl, setSignInUrl] = useState<string | null>(null);
  const [signInError, setSignInError] = useState<string | null>(null);
  useEffect(() => setPersonalToken(""), [projectId, server.id]);
  const oauth = server.auth?.type === "oauth";
  const policy: CredentialPolicy = data?.credential_policy ?? server.credential_policy ?? "shared";
  const creds = data?.credentials ?? [];
  const shared = creds.find((c) => c.subject_kind === "org");
  const mine = creds.find((c) => c.subject_kind === "user" && c.mine);
  const status = data?.auth_status ?? server.auth_status ?? null;

  const attemptedDiscovery = useRef<string | null>(null);
  const notifyChanged = useRef(onChanged);
  notifyChanged.current = onChanged;
  const [discoveryTry, setDiscoveryTry] = useState(0);
  useEffect(() => {
    if (!oauth || policy !== "per_user" || mine?.status !== "active" || server.tools.length) return;
    const attempt = [projectId, server.id, mine.id, discoveryTry].join("/");
    if (attemptedDiscovery.current === attempt) return;
    attemptedDiscovery.current = attempt;
    let live = true;
    setConnectionResult("Discovering tools. Complete any upstream sign-in on your workstation.");
    void mcpApi.list(projectId, "now", server.id).then(result => {
      if (!live) return;
      const checked = result.ok ? result.data.items.find(item => item.id === server.id) : null;
      if (checked?.reachable) {
        setConnectionResult(`Discovered ${plural(checked.tools.length, "tool")}.`);
        notifyChanged.current();
      } else {
        setConnectionResult(result.ok ? checked?.last_error || "Tool discovery did not complete." : result.error);
      }
    }).catch(() => { if (live) setConnectionResult("Could not reach BOSS to discover tools."); });
    return () => { live = false; attemptedDiscovery.current = null; };
  }, [projectId, server.id, server.tools.length, oauth, policy, mine?.id, mine?.status, discoveryTry]);

  const signIn = async (subject: "org" | "agent" | "me", role?: string) => {
    if (busy) return;
    setBusy(true);
    setSignInUrl(null); setSignInError(null);
    const consent = window.open("about:blank", "_blank");
    if (consent) consent.opener = null;
    try {
      const r = subject === "me" ? await mcpApi.signInMine(projectId, actor, server.id)
        : await mcpApi.signIn(projectId, actor, server.id, subject, role);
      if (!r.ok) { consent?.close(); setSignInError(accountSignInError(r)); return; }
      setSignInUrl(r.data.redirect);
      if (consent && !consent.closed) consent.location.replace(r.data.redirect);
    } catch {
      consent?.close();
      setSignInError("Could not start sign-in. Check the connection service, then try again.");
    } finally { setBusy(false); }
  };

  const setPolicy = async (next: CredentialPolicy) => {
    const r = await mcpApi.credentialPolicy(projectId, actor, server.id, next);
    if (!r.ok) { showToast("error", shortError(r.error)); return; }
    showToast("success", `Uses: ${POLICY_LABELS[next].label}`);
    await reload();
    onChanged();
  };

  const disconnect = async (c: McpCredential) => {
    const r = await mcpApi.removeCredential(projectId, actor, server.id, c.id, Boolean(c.mine));
    if (!r.ok) { showToast("error", shortError(r.error)); return; }
    showToast("success", `Disconnected ${who(c)}`);
    await reload();
    onChanged();
  };

  const personal = policy === "per_user" || policy === "per_user_fallback";
  const savePersonalToken = async () => {
    if (!personalToken.trim() || busy) return;
    const token = personalToken.trim();
    setPersonalToken("");
    setConnectionResult(null);
    setBusy(true);
    try {
      const result = await mcpApi.tokenMine(projectId, actor, server.id, token);
      if (!result.ok) {
        setConnectionResult("Could not save your credential. Complete any requested BOSS verification, then try again.");
        return;
      }
      const probe = await mcpApi.list(projectId, "now", server.id);
      const checked = probe.ok ? probe.data.items.find((item) => item.id === server.id) : null;
      setConnectionResult(checked?.reachable === true
        ? `Connection verified: ${checked.tools.length} tools discovered. Upstream sign-in may still be required when using a tool.`
        : "Your credential was saved, but the connection could not be verified. Check that the bridge is running and its key has not expired. Upstream sign-in is not yet confirmed.");
      await reload();
      onChanged();
    } catch {
      setConnectionResult("The request did not complete. Check your connection before trying again.");
    } finally { setBusy(false); }
  };
  return (
    <div className="kit-signin" data-testid="kit-mcp-signin">
      {signInError ? <p role="alert">Sign-in could not start: {signInError}</p> : null}
      {signInUrl ? <div role="status">
        <p>Finish signing in in the new tab. If no tab opened, use this link.</p>
        <a href={signInUrl} target="_blank" rel="noopener noreferrer">Continue sign-in</a>
      </div> : null}
      {oauth && policy !== "per_user" && policy !== "per_agent" ? (
        <div className="kit-field" data-testid="kit-mcp-shared-signin">
          <span className="kit-field-label">Shared</span>
          <span className="kit-chip" data-status={status ?? "not_connected"} data-testid="kit-mcp-auth-status">
            {STATUS_WORDS[status ?? "not_connected"]}
          </span>
          {shared?.connected_as ? <span className="kit-faint" data-user-text>as {shared.connected_as}</span> : null}
          <span className="kit-spacer" />
          <GatedButton permission="mcp_server:review" type="button" className="kit-btn kit-btn-sm kit-btn-primary" disabled={busy}
                       data-testid="kit-mcp-signin-shared" onClick={() => void signIn("org")}>
            {status === "connected" ? "Reconnect" : status === "needs_reauth" ? "Reconnect" : "Sign in"}
          </GatedButton>
        </div>
      ) : null}
      {personal ? (
        <div className="kit-field mcp-personal-card" data-testid="kit-mcp-my-signin">
          <div className="mcp-account-heading"><UserCircle size={22} aria-hidden="true" /><span className="kit-field-label">Your account</span>
          <span className="kit-chip" data-status={mine?.status ?? "not_connected"}>
            {mine?.status === "active" ? <CheckCircle size={14} aria-hidden="true" /> : null}
            {STATUS_WORDS[mine?.status ?? "not_connected"]}
          </span>
          </div>
          {mine?.connected_as ? <span className="kit-faint mcp-account-subject" data-user-text>{mine.connected_as}</span> : null}
          {oauth && mine?.status === "active" && mine.renewable !== undefined ? (
            <span className="kit-faint">{mine.renewable ? "Supports automatic renewal" : "Sign in again when this connection expires"}</span>
          ) : null}
          <div className="mcp-account-actions">
          {oauth ? (
            <GatedButton permission="connection:use_own" type="button" className="kit-btn kit-btn-sm" disabled={busy}
                         data-testid="kit-mcp-signin-mine" onClick={() => void signIn("me")}>
              <ArrowSquareOut size={16} aria-hidden="true" />{mine ? "Reconnect" : "Use my own account"}
            </GatedButton>
          ) : null}
          {mine ? (
            <GatedButton permission="connection:use_own" type="button" className="kit-btn kit-btn-sm" onClick={() => void disconnect(mine)}>
              <LinkBreak size={16} aria-hidden="true" />Disconnect
            </GatedButton>
          ) : null}
          </div>
          {oauth && connectionResult && <div role="status">{connectionResult}</div>}
          {oauth && mine?.status === "active" && !server.tools.length && connectionResult &&
            !connectionResult.startsWith("Discovering tools") &&
            <button type="button" className="kit-btn" onClick={() => setDiscoveryTry(n => n + 1)} title="Ask the server for its tools again"><ArrowsClockwise size={15} aria-hidden="true" />Retry discovery</button>}
          <span className="kit-faint">Tool calls use the permissions granted by your provider.</span>
        </div>
      ) : null}
      <details className="mcp-account-policy"><summary>Whose account · {POLICY_LABELS[policy].label}</summary><div className="kit-field">
        <span className="kit-seg kit-seg-sm" role="radiogroup" aria-label="Whose account">
          {(Object.keys(POLICY_LABELS) as CredentialPolicy[]).map((p) => (
            <GatedButton key={p} permission="mcp_server:review" type="button" role="radio" aria-checked={policy === p}
                         data-tip={POLICY_LABELS[p].tip} data-testid={`kit-mcp-policy-${p}`}
                         onClick={() => void setPolicy(p)}>{POLICY_LABELS[p].label}</GatedButton>
          ))}
        </span>
        <span className="kit-faint">{POLICY_LABELS[policy].tip}</span>
      </div></details>
      {data?.you && !data.you.ok ? (
        <div className="kit-faint" role="note" data-testid="kit-mcp-you-uses" data-tip={data.you.reason}>
          {data.you.needs_reauth ? "Your calls need a reconnect" : "Your calls have no account yet"}
        </div>
      ) : null}
      {personal && (server.auth?.type === "bearer" || server.auth?.type === "header") ? (
        <div className="kit-field" data-testid="kit-mcp-personal-token-form">
          <label className="kit-field-label" htmlFor={`personal-token-${server.id}`}>Your connection token</label>
          <input id={`personal-token-${server.id}`} type="password" autoComplete="off" spellCheck={false}
                 className="kit-input" value={personalToken} disabled={busy}
                 data-testid="kit-mcp-personal-token"
                 onChange={(event) => setPersonalToken(event.target.value)} />
          <GatedButton permission="connection:use_own" type="button" className="kit-btn kit-btn-primary"
                       disabled={busy || !personalToken.trim()} data-testid="kit-mcp-save-personal-token"
                       onClick={() => void savePersonalToken()}><FloppyDisk size={15} aria-hidden="true" />{busy ? "Saving and testing…" : "Save & test my connection"}</GatedButton>
          {connectionResult ? <div role="status" data-testid="kit-mcp-personal-result">{connectionResult}</div> : null}
          <span className="kit-faint">Saved only for your signed-in BOSS account, not shared. For a host bridge,
            use its connection key, not your SSO password or browser cookies.</span>
        </div>
      ) : null}
      {policy === "per_agent" && oauth ? (
        <ul className="kit-agent-grid" data-testid="kit-mcp-agent-signins">
          {crew.map((m) => {
            const c = creds.find((x) => x.subject_kind === "agent" && x.subject_id === m.role_key);
            return (
              <li key={m.role_key} className="kit-agent">
                <span className="kit-agent-name" data-tip={m.display_name ?? m.role_key}>{agentName(m.role_key)}</span>
                <span className="kit-chip" data-status={c?.status ?? "not_connected"}>{STATUS_WORDS[c?.status ?? "not_connected"]}</span>
                <GatedButton permission="mcp_server:review" type="button" className="kit-link" disabled={busy}
                             data-testid={`kit-mcp-signin-agent-${m.role_key}`}
                             onClick={() => void signIn("agent", m.role_key)}>{c ? "Reconnect" : "Sign in"}</GatedButton>
              </li>
            );
          })}
        </ul>
      ) : null}
      {creds.filter((c) => c.subject_kind !== "org" && !c.mine).length ? (
        <details className="kit-more" data-testid="kit-mcp-credentials">
          <summary>Signed in ({creds.length})</summary>
          <ul className="kit-used">
            {creds.map((c) => (
              <li key={c.id}>
                <span data-user-text>{who(c)}</span>
                {c.connected_as && c.subject_kind !== "user" ? <span className="kit-faint" data-user-text> · {c.connected_as}</span> : null}
                <span className="kit-chip" data-status={c.status}>{STATUS_WORDS[c.status]}</span>
                <GatedButton permission="mcp_server:review" type="button" className="kit-link"
                             onClick={() => void disconnect(c)}>Disconnect</GatedButton>
              </li>
            ))}
          </ul>
        </details>
      ) : null}
    </div>
  );
}

/** The tools agents hold on THIS server because a person approved their Grant card. */
export function AccessGrantsList({ projectId, actor, serverId, onChanged }: {
  projectId: string; actor: string; serverId: string; onChanged: () => void;
}) {
  useIdentityVersion();
  const [grants, setGrants] = useState<AccessGrant[]>([]);
  const reload = useCallback(async () => {
    const r = await mcpApi.accessGrants(projectId, serverId);
    setGrants(r.ok && Array.isArray(r.data?.grants) ? r.data.grants : []);
  }, [projectId, serverId]);
  useEffect(() => { void reload(); }, [reload]);
  if (grants.length === 0) return null;
  const revoke = async (g: AccessGrant) => {
    const r = await mcpApi.revokeGrant(projectId, actor, g.id);
    if (!r.ok) { showToast("error", shortError(r.error)); return; }
    showToast("success", `Took ${g.tool} from ${agentName(g.role_key)}`);
    await reload();
    onChanged();
  };
  return (
    <div className="kit-granted" data-testid="kit-mcp-access-grants">
      <span className="kit-field-label" data-tip="Tools an agent asked for and a person approved, pinned to the definition they saw">
        Granted on request
      </span>
      <ul className="kit-used">
        {grants.map((g) => (
          <li key={g.id} data-testid={`kit-mcp-grant-${g.role_key}-${g.tool}`}>
            <span>{agentName(g.role_key)}</span>
            <span className="kit-faint"> · {g.tool}</span>
            <span className="kit-chip" data-tip={g.reason ?? undefined}>{g.policy === "allow" ? "Allow" : "Ask"}</span>
            <GatedButton permission="agent_ability:assign" type="button" className="kit-link"
                         onClick={() => void revoke(g)}>Revoke</GatedButton>
          </li>
        ))}
      </ul>
    </div>
  );
}
