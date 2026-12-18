"use client";

/**
 * CONNECTIONS (MCP) FOR OPERATIONS (urgent, operator blocked on an Atlassian sign-in). Vigil's MCP
 * servers (Atlassian, Grafana) are registered in the org's internal Operations project, which no
 * picker lists. This entry point (Tasks › Signals › Metric sources, Getting started, and the
 * Library's Operations section) lists them with each one's sign-in state, starts "Use my own
 * account" for a per-person server you have not connected yet, and links into the Operations
 * project's own Skills & MCP library, where the full drawer lives. The sign-in opens the provider
 * in a new tab; when that tab hands focus back, the list (and the drawer) read again.
 *
 * Only a person who can read the Operations project gets anything back: the reads go through the
 * project's own permissions, and a refusal says so.
 */
import React, { useCallback, useEffect, useState } from "react";
import { ArrowSquareOut, Plugs, SignIn } from "@phosphor-icons/react";

import { Sheet } from "../infra/kit";
import { consoleHref } from "../console-href";
import { mcpApi, type McpCredentials, type McpServer } from "../../lib/kit-api";
import { useIdentity } from "../../components/identity/identity-provider";
import { Btn, Pill, useVigilRead } from "./kit";

// Read here, not imported from getting-started (which renders ConnectionsButton): no import cycle.
type OpsView = { project?: { exists?: boolean; project_id?: string } | null };
const GETTING_STARTED = "/v1/vigil/getting-started";
const opsOf = (g: OpsView | null | undefined) =>
  (g?.project && g.project.exists !== false && g.project.project_id) ? g.project.project_id : null;

/** The Operations project's MCP library in Skills & MCP (one server's drawer with `serverId`). */
export function opsMcpHref(projectId: string, serverId: string | null = null): string {
  return consoleHref({ area: "skills", project_id: projectId, section: "mcp", mcp: serverId ?? undefined,
                       tab: undefined, view: undefined, task: undefined, run: undefined, problem: undefined });
}

export type SignInState = { words: string; tone: "ok" | "warn" | "mut"; canSignIn: boolean };

/** One server's sign-in state for the viewer, in words, and whether "Sign in" is theirs to press. */
export function signInState(server: Pick<McpServer, "auth" | "credential_policy" | "auth_status">, c: McpCredentials | null): SignInState {
  const oauth = server.auth?.type === "oauth";
  const policy = c?.credential_policy ?? server.credential_policy ?? "shared";
  const perPerson = policy === "per_user" || policy === "per_user_fallback";
  if (!oauth) return { words: server.auth?.set ? "Key set" : server.auth?.type === "none" ? "No sign-in needed" : "Not set up", tone: server.auth?.set || server.auth?.type === "none" ? "ok" : "warn", canSignIn: false };
  if (perPerson) {
    const mine = (c?.credentials ?? []).find((x) => x.mine);
    if (mine?.status === "active") return { words: `You: connected${mine.connected_as ? ` as ${mine.connected_as}` : ""}`, tone: "ok", canSignIn: false };
    if (mine?.status === "needs_reauth") return { words: "You: needs reconnect", tone: "warn", canSignIn: true };
    return { words: policy === "per_user_fallback" ? "You: not signed in (the shared account is used)" : "You: not signed in", tone: "warn", canSignIn: true };
  }
  const shared = (c?.credentials ?? []).find((x) => x.subject_kind === "org");
  return shared?.status === "active" ? { words: `Shared: connected${shared.connected_as ? ` as ${shared.connected_as}` : ""}`, tone: "ok", canSignIn: false }
    : { words: "Shared: not signed in (an admin signs in from the drawer)", tone: "warn", canSignIn: false };
}

export function OpsConnections({ projectId }: { projectId: string }) {
  const actor = useIdentity().me?.principal_id ?? "";
  const [servers, setServers] = useState<McpServer[] | null>(null);
  const [creds, setCreds] = useState<Record<string, McpCredentials | null>>({});
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [started, setStarted] = useState<Record<string, string>>({});
  const load = useCallback(async () => {
    const r = await mcpApi.list(projectId);
    if (!r.ok) { setError(r.status === 403 || r.status === 404 ? "You cannot read the Operations project, so its connections are not shown. Ask an owner for access." : String(r.error)); return; }
    setError(null);
    const items = r.data?.items ?? [];
    setServers(items);
    const got = await Promise.all(items.map(async (s) => {
      const c = await mcpApi.credentials(projectId, s.id);
      return [s.id, c.ok ? c.data : null] as const;
    }));
    setCreds(Object.fromEntries(got));
  }, [projectId]);
  useEffect(() => {
    void load();
    // Back from the provider's tab: the sign-in finished there, so read again.
    const onFocus = () => void load();
    window.addEventListener("focus", onFocus);
    return () => window.removeEventListener("focus", onFocus);
  }, [load]);
  const signIn = async (s: McpServer) => {
    setBusy(s.id);
    const consent = window.open("about:blank", "_blank");
    if (consent) consent.opener = null;
    const r = await mcpApi.signInMine(projectId, actor, s.id);
    setBusy(null);
    if (!r.ok) { consent?.close(); setStarted((x) => ({ ...x, [s.id]: `Sign-in could not start: ${r.error}` })); return; }
    setStarted((x) => ({ ...x, [s.id]: r.data.redirect }));
    if (consent && !consent.closed) consent.location.replace(r.data.redirect);
  };
  return (
    <div className="vg-col" style={{ gap: 8 }} data-testid="vg-ops-connections">
      <span className="vg-sub">The MCP servers in the Operations project, where Vigil's tasks read metrics and tickets. Sign in with your own account
        where a server is per person; the full settings are in Skills &amp; MCP.</span>
      {error ? <p className="vg-err" role="alert" data-testid="vg-ops-connections-refused">{error}</p> : null}
      {servers && !servers.length ? <p className="vg-note">No MCP server in the Operations project yet: add one in its Skills &amp; MCP library.</p> : null}
      {(servers ?? []).map((s) => {
        const st = signInState(s, creds[s.id] ?? null);
        const link = started[s.id];
        return (
          <div key={s.id} className="vg-head" style={{ gap: 8, flexWrap: "wrap" }} data-testid={`vg-ops-mcp-${s.id}`}>
            <b>{s.name}</b>
            <Pill tone={st.tone} testId={`vg-ops-mcp-state-${s.id}`}>{st.words}</Pill>
            <span className="vg-spacer" />
            {st.canSignIn ? (
              <Btn icon={SignIn} primary busy={busy === s.id} testId={`vg-ops-mcp-signin-${s.id}`} permission="connection:use_own"
                   title="Use my own account: the provider opens in a new tab; come back here when it says you are signed in"
                   onClick={() => void signIn(s)}>Sign in</Btn>
            ) : null}
            <a className="button secondary vg-sm" data-testid={`vg-ops-mcp-open-${s.id}`} href={opsMcpHref(projectId, s.id)}>
              <ArrowSquareOut size={14} aria-hidden />Open</a>
            {link ? (link.startsWith("http")
              ? <span className="vg-s" role="status">Finish in the new tab, or <a className="text-link" href={link} target="_blank" rel="noopener noreferrer">continue sign-in</a>.</span>
              : <span className="vg-err" role="alert">{link}</span>) : null}
          </div>
        );
      })}
    </div>
  );
}

/** "Connections (MCP)": a sheet with the Operations project's servers and their sign-in state. */
export function ConnectionsButton({ testId = "vg-connections", projectId = null }: { testId?: string; projectId?: string | null }) {
  const [open, setOpen] = useState(false);
  const gs = useVigilRead<OpsView>(projectId ? null : GETTING_STARTED, 300_000);
  const ops = projectId ?? opsOf(gs.data);
  if (!ops) return null;
  return (
    <>
      <Btn icon={Plugs} testId={testId} title="Sign in to the Operations project's MCP servers (Atlassian, Grafana, …)" onClick={() => setOpen(true)}>
        Connections (MCP)</Btn>
      {open ? (
        <Sheet title="Connections (MCP)" testId={`${testId}-sheet`} onClose={() => setOpen(false)} wide>
          <OpsConnections projectId={ops} />
          <div className="vg-acts" style={{ marginTop: 12 }}>
            <a className="button secondary vg-sm" data-testid={`${testId}-library`} href={opsMcpHref(ops)}>
              <ArrowSquareOut size={14} aria-hidden />Open the MCP library</a>
          </div>
        </Sheet>
      ) : null}
    </>
  );
}
