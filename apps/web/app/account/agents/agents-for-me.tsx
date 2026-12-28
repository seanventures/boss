"use client";

/**
 * MY ACCOUNT › AGENTS ACTING FOR ME (IDENTITY.md §7.3, §9.6): the grants you gave, which agents,
 * which abilities, where, until when, last used, each revocable, with the cascade said first.
 * "Let an agent act for me" creates a standing grant: never more than you hold, never a
 * permission no agent may hold. Plus your connections (GitHub) the vault keeps for you.
 */
import React, { useEffect, useMemo, useState } from "react";
import { ArrowsClockwise, Clock, FolderSimple, GithubLogo, Laptop, MagnifyingGlass, Plus, Prohibit, Robot, ShieldCheck, Warning } from "@phosphor-icons/react";

import { AgentAvatar } from "../../agent-avatar";
import { IdentityError, errorSentence, idDelete, idGet, idPost, refusalSentence } from "../../../lib/identity/api";
import { mcpApi } from "../../../lib/kit-api";
import { EmptyState } from "../../../components/identity/states";
import { ListHeader } from "../../../components/identity/list-header";
import { plainText } from "../../../lib/identity/plain";
import { PERMISSION_META, type Permission } from "../../../lib/identity/permissions.gen";
import type { CascadePreview, Connection, Delegation } from "../../../lib/identity/types";
import { CanButton, useGuardedCall, useIdentity } from "../../../components/identity/identity-provider";
import { Ago, ErrorLine, Perm, Pill, Sheet, shortDate, useNow } from "../../../components/identity/kit";
import { showToast } from "../../client-forms";
import { fetchSignin } from "../../../lib/identity/github-signin";
import { ConsentSheet } from "../../../components/identity/consent-sheet";
import { allowLabel, type ConsentRequest } from "../../../lib/identity/consent";
import { groupAgents, type AgentChoice } from "../../../lib/identity/agent-groups";

/** ONE SURFACE PER JOB: with "Sign in with GitHub" offered (the published BOSS app), connecting
 *  or reconnecting your GitHub here goes to that one sign-in in Setup. */
export const SIGNIN_HREF = "/?area=setup&focus=github";

/** Plain-English abilities, each a set of delegable permissions (§7.3 "abilities"). */
export const ABILITIES: { id: string; label: string; tip: string; permissions: Permission[] }[] = [
  // Everything a build needs to run (engine identity/consent.py CODE_TASK_PERMISSIONS), so a grant
  // made here covers the build it was made for: the build's agents also read the repository and
  // push its branch.
  { id: "build", label: "Build and steer code", tip: "Start builds, steer and retry them", permissions: ["code_task:read", "code_task:create", "code_task:steer", "code_task:retry", "repository:read", "github:read", "github:sync"] },
  { id: "previews", label: "Run previews", tip: "Start and stop preview apps", permissions: ["preview:read", "preview:manage"] },
  { id: "github", label: "Sync with GitHub", tip: "Push branches and open pull requests", permissions: ["repository:read", "github:read", "github:sync"] },
  { id: "workflows", label: "Run workflows", tip: "Start workflow runs and read them", permissions: ["workflow:read", "workflow_run:read", "workflow_run:start"] },
  // HONEST ABOUT WHAT IT GRANTS (ent review #3): this is plain skill:invoke, so it lets the agent
  // invoke ANY skill for you — your selected connector accounts included — in any run that needs
  // skills, not only connected MCP actions. (A dedicated permission would need every agent
  // Passport's ceiling widened; until then the label says what it really does.)
  { id: "mcp", label: "Use my connections and run skills", tip: "Lets this agent invoke skills for you, in any of its runs — including your selected connector accounts (MCP), under their tool policies. Writes still wait for your approval.", permissions: ["skill:invoke"] },
  { id: "read", label: "Read the factory", tip: "See builds, artifacts and runs", permissions: ["code_task:read", "artifact:read", "workflow_run:read"] },
];

const FALLBACK_AGENTS: AgentChoice[] = [
  { id: "agt_atlas", name: "Atlas" }, { id: "agt_forge", name: "Forge" }, { id: "agt_vera", name: "Vera" },
  { id: "agt_juno", name: "Juno" }, { id: "agt_rook", name: "Rook" }, { id: "agt_harbor", name: "Harbor" },
].map((a) => ({ ...a, role_key: null, projects: [] }));

const roleKey = (id: string) => id.replace(/^agt_/, "");

function said(e: unknown): string {
  return refusalSentence(e);
}

function statusPill(d: Delegation, now: number) {
  if (d.status === "revoked") return <Pill tone="mute">revoked</Pill>;
  if (d.status === "expired" || (d.expires_at && Date.parse(d.expires_at) < now)) return <Pill tone="mute">expired</Pill>;
  if (d.status === "paused") return <Pill tone="warn">paused</Pill>;
  return <Pill tone="ok">active</Pill>;
}

/** What GitHub's redirect back said (`?connected=github` or `?connect_error=<code>`). */
export type ConnectOutcome = { connected: string | null; error: string | null };

const CONNECT_ERRORS: Record<string, string> = {
  state_invalid: "The approval expired. Connect again.",
  access_denied: "GitHub approval was cancelled.",
  people_only: "Only a person can connect GitHub.",
  not_configured: "GitHub isn't set up on this BOSS yet. Ask an Admin.",
  github_not_configured: "GitHub isn't set up on this BOSS yet. Ask an Admin.",
};

export function connectOutcomeLine(o: ConnectOutcome | undefined): { tone: "ok" | "bad"; text: string } | null {
  if (!o) return null;
  if (o.error) return { tone: "bad", text: CONNECT_ERRORS[o.error] ?? "GitHub did not connect. Try again." };
  if (o.connected) return { tone: "ok", text: o.connected.toLowerCase() === "github" ? "GitHub connected." : "Connected." };
  return null;
}

export function AgentsForMe({ delegations: initial, agents, connections, untilRevokedAllowed, openNew, connectOutcome, connectionsFailed = false,
  consentAsk = null, consentLink = "none", memberOf = null }: {
  delegations: Delegation[]; agents: AgentChoice[] | null; connections: Connection[]; untilRevokedAllowed: boolean; openNew: boolean;
  /** The projects you are a member of: the agent picker lists only theirs (null: unknown, all). */
  memberOf?: string[] | null;
  connectOutcome?: ConnectOutcome;
  /** Your connections could not be read: said, never shown as "not connected". */
  connectionsFailed?: boolean;
  /** Opened from a consent link (/account/agents?consent=<id>): the request an agent turn, Metatron
   *  or a key met, shown in the same consent sheet the console opens in place. */
  consentAsk?: ConsentRequest | null;
  /** "gone": the link's request expired or never existed; "someone_else": it was raised for
   *  another person, so nothing of it is shown and nothing is granted (G11). */
  consentLink?: "none" | "open" | "gone" | "someone_else";
}) {
  const now = useNow();
  const [delegations, setDelegations] = useState(initial);
  const [granting, setGranting] = useState(false);
  const [revoking, setRevoking] = useState<Delegation | null>(null);
  const [asking, setAsking] = useState<ConsentRequest | null>(consentAsk);
  const [consented, setConsented] = useState<"granted" | "declined" | null>(null);
  const { check } = useIdentity();

  useEffect(() => { if (openNew && check("delegation:grant").allowed) setGranting(true); }, [openNew, check]);
  const reload = async () => setDelegations((await idGet<{ delegations: Delegation[] }>("/v1/identity/me/delegations")).delegations);
  const live = delegations.filter((d) => d.status === "active" || d.status === "paused");
  const past = delegations.filter((d) => !(d.status === "active" || d.status === "paused"));
  const grant = (
    <CanButton permission="delegation:grant" className="idn-btn primary sm" onClick={() => setGranting(true)} tip="Choose agents, abilities and an expiry" data-testid="new-grant">
      <Plus size={14} weight="bold" aria-hidden /> Let an agent act for me
    </CanButton>
  );

  const linkLine = consented === "granted"
    ? "Consent given. Go back to where you asked and run it again: in Metatron, /pick the same choice."
    : consented === "declined" ? "Nothing was granted. The agents won't act for you on it."
      : consentLink === "someone_else" ? "This request is for someone else. Nothing was granted."
        : consentLink === "gone" ? "That consent link has expired. Ask again where you started it." : null;

  return (
    <div className="idn-cols">
      {linkLine ? (
        <div className={consented === "granted" ? "idn-ok idn-row idn-full" : "idn-dim idn-row idn-full"} role="status" data-testid="consent-link-outcome">{linkLine}</div>
      ) : null}
      {consentAsk && consented !== "granted" ? (
        <ConsentPreset request={consentAsk} onOpen={() => setAsking(consentAsk)} />
      ) : null}
      <section className="idn-card" aria-labelledby="afm-h">
        <ListHeader level={2} id="afm-h" title="Agents acting for me" sub={`${live.length} active`} empty={!delegations.length} create={grant} />
        {!delegations.length ? (
          <EmptyState icon={<Robot size={20} />} title="No agent acts for you yet" testId="grants-empty" action={grant}>
            Let agents build, preview or sync for you, with part of your access, until a date you choose.
          </EmptyState>
        ) : null}
        {[...live, ...past].map((d) => (
          <article key={d.id} className="idn-dg" data-status={d.status} data-testid={`grant-${d.id}`}>
            <div className="idn-top">
              <span className="idn-stack" aria-hidden>{d.agents.slice(0, 4).map((a) => <AgentAvatar key={a.id} agent={roleKey(a.id)} size={30} />)}</span>
              <span>
                <b data-copy="data">{d.agents.map((a) => a.name).join(", ")}, {d.label}</b>
                <small data-copy="data">
                  {d.kind === "task" ? "this build only" : d.expires_at ? `until ${shortDate(d.expires_at)}` : "until revoked"}
                  {d.projects.length ? `, ${d.projects.join(", ")}` : ""}, used <Ago iso={d.last_used_at} />
                </small>
              </span>
              <span className="idn-spacer" />
              {statusPill(d, now)}
              {d.status === "active" || d.status === "paused" ? (
                <button type="button" className="idn-btn sm danger" onClick={() => setRevoking(d)} aria-label={`Revoke ${d.label}`}>
                  <Prohibit size={14} aria-hidden /> Revoke
                </button>
              ) : null}
            </div>
            <div className="idn-perms">
              {d.permissions.slice(0, 6).map((p) => <Perm key={p} p={p} sm />)}
              {d.permissions.length > 6 ? <span className="idn-chip">+{d.permissions.length - 6}</span> : null}
              {d.github ? <span className="idn-chip"><GithubLogo size={12} aria-hidden /> {d.github.repos[0]}{d.github.repos.length > 1 ? ` +${d.github.repos.length - 1}` : ""}{d.github.ref_rule ? `, ${d.github.ref_rule}` : ""}</span> : null}
              {d.local?.repos.length ? <span className="idn-chip" data-testid="grant-local-chip"><Laptop size={12} aria-hidden /> <span data-copy="data">{d.local.repos[0]}{d.local.repos.length > 1 ? ` +${d.local.repos.length - 1}` : ""}</span>, {LOCAL_LABEL}</span> : null}
            </div>
          </article>
        ))}
      </section>

      <div className="idn-colr">
        <Connections connections={connections} outcome={connectOutcome} failed={connectionsFailed} />
        <section className="idn-card">
          <div className="idn-card-h"><h2>What agents never get</h2></div>
          <p className="idn-dim idn-prose" data-copy="prose">Approvals, identity, secrets, production deploys and gate waivers. Whatever you grant, they stay yours.</p>
        </section>
      </div>

      {granting ? (
        <GrantSheet agents={agents ?? FALLBACK_AGENTS} memberOf={memberOf} untilRevokedAllowed={untilRevokedAllowed}
          onClose={() => setGranting(false)} onDone={() => { setGranting(false); reload().catch(() => undefined); }} />
      ) : null}
      {asking ? (
        <ConsentSheet
          request={{ ...asking, onDecided: (id) => { setConsented(id ? "granted" : "declined"); if (id) reload().catch(() => undefined); } }}
          onClose={() => setAsking(null)} />
      ) : null}
      {revoking ? <RevokeSheet grant={revoking} onClose={() => setRevoking(null)} onDone={() => { setRevoking(null); reload().catch(() => undefined); }} /> : null}
    </div>
  );
}

function Connections({ connections: initial, outcome, failed = false }: { connections: Connection[]; outcome?: ConnectOutcome; failed?: boolean }) {
  const guarded = useGuardedCall();
  const [connections, setConnections] = useState(initial);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const outcomeLine = connectOutcomeLine(outcome);
  const github = connections.find((c) => c.provider.toLowerCase() === "github" && c.status !== "revoked");
  const [deviceFlow, setDeviceFlow] = useState(false);
  useEffect(() => {
    let live = true;
    fetchSignin().then((s) => { if (live) setDeviceFlow(Boolean(s?.configured)); }).catch(() => undefined);
    return () => { live = false; };
  }, []);
  const connect = () => deviceFlow ? Promise.resolve(window.location.assign(SIGNIN_HREF))
    : guarded("Connecting GitHub stores a token for you.", () => idPost<{ redirect: string }>("/v1/identity/me/connections", { provider: "github" }))
      .then((r) => window.location.assign(r.redirect)).catch((e) => setError(said(e)));
  const disconnect = async (c: Connection) => {
    setBusy(true); setError(null);
    try {
      await guarded("Disconnecting removes the GitHub token BOSS keeps for you.", () => idDelete(`/v1/identity/me/connections/${encodeURIComponent(c.id)}`));
      setConnections((xs) => xs.map((x) => (x.id === c.id ? { ...x, status: "revoked" as const } : x)));
      showToast("success", "GitHub disconnected");
    } catch (e) { setError(said(e)); }
    finally { setBusy(false); }
  };
  return (
    <section className="idn-card" aria-labelledby="conn-h">
      <div className="idn-card-h"><h2 id="conn-h">Connections</h2><span className="idn-sub">Kept in the vault</span></div>
      <div className="idn-fac">
        <span className="idn-d" data-kind="sso"><GithubLogo size={16} aria-hidden /></span>
        <span>
          <b>GitHub</b>
          <small data-copy="data">{github ? <>{github.account}, linked <Ago iso={github.linked_at} /></> : "For “as me on GitHub” grants"}</small>
        </span>
        {failed ? <Pill tone="warn" tip="Your connections could not be read">unknown</Pill>
          : github ? (
            <span className="idn-row idn-nowrap">
              {github.status === "needs_reauth" ? (
                <CanButton permission="connection:use_own" className="idn-btn sm primary" data-testid="reconnect-github" tip="GitHub asked to approve BOSS again" onClick={() => void connect()}>
                  Reconnect
                </CanButton>
              ) : <Pill tone="ok">connected</Pill>}
              <button type="button" className="idn-btn sm ghost" disabled={busy} data-testid="disconnect-github" title="Removes the token BOSS keeps for you" onClick={() => void disconnect(github)}>
                Disconnect
              </button>
            </span>
          ) : (
            <CanButton permission="connection:use_own" className="idn-btn sm" data-testid="connect-github" tip="Opens GitHub to approve" onClick={() => void connect()}>
              Connect GitHub
            </CanButton>
          )}
      </div>
      {github?.status === "needs_reauth" ? <p className="idn-warn idn-small" data-copy="prose">GitHub needs your approval again before agents can act as you there.</p> : null}
      {failed ? <p className="idn-dim idn-small" data-copy="prose">Your connections could not be read. Reload to try again.</p> : null}
      {outcomeLine ? <div className={outcomeLine.tone === "ok" ? "idn-ok idn-row" : "idn-bad idn-row"} role="status" data-testid="connect-outcome">{outcomeLine.text}</div> : null}
      <ErrorLine error={error} />
    </section>
  );
}

/** A project the person may pick (GET /v1/projects). */
type ProjectChoice = { id: string; name: string };
/** The GitHub access a build or a sync needs on its repositories (engine identity/consent.py
 *  CONSENT_GITHUB_NEEDS): push to boss/* branches and open pull requests. */
export const GITHUB_NEEDS = { contents: "write", pull_requests: "write" } as const;
/** Abilities whose agents push to GitHub, so the grant names repositories. */
const GITHUB_ABILITIES = new Set(["build", "github"]);
/** A repository BOSS keeps on this machine (a local-first project), as the sheet says it. */
export const LOCAL_LABEL = "on this machine";

/** One repository a project is bound to: on GitHub, or kept by BOSS on this machine. */
export type RepoChoice = { full_name: string; local: boolean };

/**
 * The grant body the sheet sends: project IDS (picked by name), and for an ability that pushes,
 * the picked repositories with the access they need as `github` (grants._validate_github). The
 * Projects field was free text split on spaces, so "NorthPeak Bank" posted ["NorthPeak","Bank"]
 * and the API refused it; it never named a repository, so a build it covered could not push.
 * A project's repositories ON THIS MACHINE go as `local` (grants._validate_local, BOSSAPP-1163):
 * listed only GitHub, a local-first project's grant named no repository, and the first build
 * that asked for the local one was refused by it.
 */
export function grantBody(input: { agents: string[]; permissions: Permission[]; projects: string[]; repos: string[];
  mcpServers?: string[]; localRepos?: string[]; pushes: boolean; days: number | null; purpose: string }) {
  return {
    agents: input.agents, permissions: input.permissions, projects: input.projects, kind: "standing" as const,
    days: input.days, purpose: input.purpose,
    ...(input.mcpServers?.length ? { resources: { mcp: { as_user: true, servers: input.mcpServers } } } : {}),
    ...(input.pushes && input.repos.length ? { github: { repos: input.repos, ...GITHUB_NEEDS } } : {}),
    ...(input.pushes && input.localRepos?.length ? { local: { repos: input.localRepos } } : {}),
  };
}

function GrantSheet({ agents, memberOf = null, untilRevokedAllowed, onClose, onDone }: {
  agents: AgentChoice[]; memberOf?: string[] | null; untilRevokedAllowed: boolean; onClose: () => void; onDone: () => void;
}) {
  const { org, projectId } = useIdentity();
  const guarded = useGuardedCall();
  const held = org?.permissions;
  const [picked, setPicked] = useState<string[]>([]);
  const [abilities, setAbilities] = useState<string[]>(["build"]);
  const [projects, setProjects] = useState<ProjectChoice[] | null>(null);
  const [projectsFailed, setProjectsFailed] = useState(false);
  const [chosen, setChosen] = useState<string[]>(projectId ? [projectId] : []);
  // Each picked project's registered repositories (GitHub and on this machine); a repo is
  // checked unless the person unticks it.
  const [repos, setRepos] = useState<Record<string, RepoChoice[] | "failed">>({});
  const [unticked, setUnticked] = useState<string[]>([]);
  const [days, setDays] = useState<number | null>(30);
  const [purpose, setPurpose] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let live = true;
    idGet<{ items: { id: string; name: string; archived_at?: string | null }[] }>("/v1/projects")
      .then((r) => {
        if (!live) return;
        const list = (r.items ?? []).filter((p) => !p.archived_at).map((p) => ({ id: p.id, name: p.name || p.id }));
        setProjects(list);
        // The current project by default; with only one project, that one.
        setChosen((c) => (c.length ? c.filter((id) => list.some((p) => p.id === id)) : list.length === 1 ? [list[0].id] : []));
      })
      .catch(() => { if (live) setProjectsFailed(true); });
    return () => { live = false; };
  }, []);

  const useMcp = abilities.includes("mcp");
  const [connectors, setConnectors] = useState<{id: string; name: string; project: string}[]>([]);
  const [connectorError, setConnectorError] = useState(false);
  const [pickedServers, setPickedServers] = useState<string[]>([]);
  useEffect(() => {
    let active = true;
    setConnectors([]);
    setConnectorError(false);
    if (useMcp) Promise.all(chosen.map(async project => {
      // THROUGH THE LIBRARY'S OWN READ (lib/kit-api mcpApi.list, the /api/mcp proxy): the one
      // home for MCP servers, which also reads the server list's writing GET through its POST
      // twin — a raw GET of /v1/mcp/servers here was refused 403 (writes_on_get) and broke the
      // console's writing-GET and one-home rules.
      const listed = await mcpApi.list(project, "none");
      if (!listed.ok) throw new Error(listed.error);
      const rows = { items: listed.data.items as { id: string; name: string; credential_policy?: string }[] };
      return rows.items.filter(s => ["per_user", "per_user_fallback"].includes(s.credential_policy ?? ""))
        .map(s => ({ id: s.id, name: s.name, project }));
    })).then(groups => { if (active) setConnectors(groups.flat()); })
      .catch(() => { if (active) setConnectorError(true); });
    return () => { active = false; };
  }, [useMcp, chosen]);
  const mcpServers = useMcp ? connectors.filter(s => chosen.includes(s.project) && pickedServers.includes(s.id)).map(s => s.id) : [];
  const pushes = abilities.some((a) => GITHUB_ABILITIES.has(a));
  useEffect(() => {
    if (!pushes) return;
    let live = true;
    for (const id of chosen.filter((p) => !(p in repos))) {
      idGet<{ repositories: { full_name?: string; archived?: boolean; host?: string | null }[] }>(`/v1/projects/${encodeURIComponent(id)}/repositories`)
        .then((r) => {
          if (!live) return;
          // `host: "local"` is a repository BOSS keeps on this machine (repo_registry.list_repositories).
          const list = (r.repositories ?? []).flatMap((x): RepoChoice[] =>
            (x.full_name && !x.archived ? [{ full_name: x.full_name, local: x.host === "local" }] : []));
          setRepos((m) => ({ ...m, [id]: list }));
        })
        .catch(() => { if (live) setRepos((m) => ({ ...m, [id]: "failed" })); });
    }
    return () => { live = false; };
  }, [pushes, chosen]); // eslint-disable-line react-hooks/exhaustive-deps

  const usable = (p: Permission) => PERMISSION_META[p].delegable && (!held || held.has(p));
  const permissions = useMemo(() => [...new Set(ABILITIES.filter((a) => abilities.includes(a.id)).flatMap((a) => a.permissions))].filter(usable),
    [abilities, held]); // eslint-disable-line react-hooks/exhaustive-deps
  const nameOf = (id: string) => projects?.find((p) => p.id === id)?.name ?? id;
  const offered = chosen.flatMap((id) => (Array.isArray(repos[id]) ? repos[id] as RepoChoice[] : []))
    .filter((r, i, all) => all.findIndex((x) => x.full_name === r.full_name) === i);
  const selected = offered.filter((r) => !unticked.includes(r.full_name));
  const selectedRepos = selected.filter((r) => !r.local).map((r) => r.full_name);
  const selectedLocal = selected.filter((r) => r.local).map((r) => r.full_name);
  const ready = picked.length > 0 && permissions.length > 0 && chosen.length > 0 &&
    (!useMcp || (mcpServers.length > 0 && permissions.includes("skill:invoke")));
  const first = ABILITIES.find((a) => abilities.includes(a.id));
  const placeholder = `${first ? first.label : "Act for me"}${chosen.length ? ` in ${nameOf(chosen[0])}` : ""}`;

  const submit = async () => {
    setBusy(true);
    setError(null);
    try {
      await guarded("Letting agents act for you.", () => idPost("/v1/identity/me/delegations", grantBody({
        agents: picked, permissions, projects: chosen, repos: selectedRepos, localRepos: selectedLocal, pushes, days,
        mcpServers, purpose: purpose.trim() || placeholder,
      })));
      showToast("success", "Grant created");
      onDone();
    } catch (e) {
      // The refusal names the project by id; the person picked it by name.
      setError(e instanceof IdentityError && typeof e.body.project === "string"
        ? errorSentence(e.status, e.code, e.permission, { ...e.body, project_name: nameOf(e.body.project) })
        : said(e));
      setBusy(false);
    }
  };

  return (
    <Sheet title="Let an agent act for me" icon={<Robot size={18} aria-hidden />} onClose={onClose} wide testId="grant-sheet">
      <p className="idn-lede2" data-copy="prose">They act with your access, never more, and every action says it was them, for you.</p>
      <AgentPicker agents={agents} memberOf={memberOf} picked={picked}
        onToggle={(id) => setPicked((xs) => (xs.includes(id) ? xs.filter((x) => x !== id) : [...xs, id]))} />
      <div className="idn-field">
        <span className="idn-label" id="grant-abilities">Abilities</span>
        <div className="idn-segs" role="group" aria-labelledby="grant-abilities">
          {ABILITIES.map((a) => {
            const ok = a.permissions.some(usable);
            return (
              <button key={a.id} type="button" aria-pressed={abilities.includes(a.id)} aria-disabled={!ok || undefined}
                title={ok ? a.tip : "You don't hold this"}
                onClick={() => { if (ok) setAbilities((xs) => (xs.includes(a.id) ? xs.filter((x) => x !== a.id) : [...xs, a.id])); }}>
                {a.label}
              </button>
            );
          })}
        </div>
        {useMcp && <fieldset className="idn-field">
          <legend className="idn-label">Personal MCP connections</legend>
          {connectors.map(s => <label key={s.id} className="idn-row"><input type="checkbox"
            checked={pickedServers.includes(s.id)} onChange={e => setPickedServers(xs =>
              e.target.checked ? [...xs, s.id] : xs.filter(id => id !== s.id))} />
            {s.name} · {nameOf(s.project)}</label>)}
          {!connectors.length && <span role="status">{connectorError ? "Could not load the project's connections." :
            "Choose a project with personal MCP connections."}</span>}
        </fieldset>}
        <div className="idn-need" aria-label="Permissions granted">{permissions.map((p) => <Perm key={p} p={p} sm />)}</div>
      </div>
      <div className="idn-field">
        <span className="idn-label" id="grant-projects">Projects</span>
        {projects ? (
          projects.length ? (
            <div className="idn-segs" role="group" aria-labelledby="grant-projects" data-testid="grant-projects">
              {projects.map((p) => (
                <button key={p.id} type="button" aria-pressed={chosen.includes(p.id)} data-project={p.id}
                  onClick={() => setChosen((xs) => (xs.includes(p.id) ? xs.filter((x) => x !== p.id) : [...xs, p.id]))}>
                  {p.name}
                </button>
              ))}
            </div>
          ) : <p className="idn-dim idn-small" data-copy="prose">No project yet. Create one first.</p>
        ) : projectsFailed ? (
          <p className="idn-bad idn-small" role="status" data-testid="grant-projects-failed">Your projects could not be read. Reload to try again.</p>
        ) : <div className="idn-row idn-dim" role="status"><span className="idn-blink" aria-hidden /> Loading projects…</div>}
      </div>
      {pushes && chosen.length ? (
        <div className="idn-field" data-testid="grant-repos">
          <span className="idn-label" id="grant-repos-h">Repositories</span>
          {chosen.map((id) => {
            const list = repos[id];
            if (list === undefined) return <div key={id} className="idn-row idn-dim" role="status"><span className="idn-blink" aria-hidden /> Reading {nameOf(id)}…</div>;
            if (list === "failed") return <p key={id} className="idn-bad idn-small" role="status">{nameOf(id)}: its repositories could not be read.</p>;
            if (!list.length) return <p key={id} className="idn-dim idn-small" data-copy="prose">{nameOf(id)} has no repository yet, so agents can&apos;t push there.</p>;
            return (
              <div key={id} className="idn-repos" role="group" aria-labelledby="grant-repos-h">
                {list.map((r) => (
                  <label key={r.full_name} className="idn-check" data-local={r.local || undefined}>
                    <input type="checkbox" checked={!unticked.includes(r.full_name)} data-repo={r.full_name}
                      onChange={(e) => setUnticked((xs) => (e.target.checked ? xs.filter((x) => x !== r.full_name) : [...xs, r.full_name]))} />
                    {r.local ? <Laptop size={14} aria-hidden /> : <GithubLogo size={14} aria-hidden />} <span data-user-text>{r.full_name}</span>
                    {r.local ? <span className="idn-dim idn-small"> {LOCAL_LABEL}</span> : null}
                  </label>
                ))}
              </div>
            );
          })}
          <div className="idn-need" aria-label="GitHub access granted">
            <span className="idn-chip" title="Push to boss/* branches only"><GithubLogo size={12} aria-hidden /> Code: write</span>
            <span className="idn-chip"><GithubLogo size={12} aria-hidden /> Pull requests: write</span>
          </div>
        </div>
      ) : null}
      <div className="idn-form">
        <div className="idn-field">
          <span className="idn-label" id="grant-expiry">Expires</span>
          <div className="idn-segs" role="radiogroup" aria-labelledby="grant-expiry">
            {[7, 30, 90].map((n) => (
              <button key={n} type="button" role="radio" aria-checked={days === n} aria-pressed={days === n} onClick={() => setDays(n)}>{n} days</button>
            ))}
            <button type="button" role="radio" aria-checked={days === null} aria-pressed={days === null} aria-disabled={!untilRevokedAllowed || undefined}
              title={untilRevokedAllowed ? "Until you revoke it" : "Policy needs an expiry"} onClick={() => { if (untilRevokedAllowed) setDays(null); }}>
              Until revoked
            </button>
          </div>
        </div>
        <div className="idn-field idn-full">
          <label htmlFor="grant-purpose">Purpose</label>
          <input id="grant-purpose" className="idn-input" placeholder={placeholder} value={purpose} maxLength={120} onChange={(e) => setPurpose(e.target.value)} />
        </div>
      </div>
      <ErrorLine error={error} />
      <div className="idn-mf">
        <span className="idn-dim"><Clock size={14} aria-hidden /> {days ? `Reminder ${days > 3 ? "3 days before" : "the day before"}` : "No expiry"}</span>
        <span className="idn-spacer" />
        <button type="button" className="idn-btn ghost" onClick={onClose}>Cancel</button>
        <button type="button" className="idn-btn primary" disabled={!ready || busy} onClick={submit} data-testid="grant-submit">{busy ? "Granting…" : "Grant"}</button>
      </div>
    </Sheet>
  );
}

/**
 * THE AGENTS TO GRANT TO, GROUPED (G11): by project, then role, with a search over name, role and
 * project. Agents of archived projects and of projects quiet for 30 days wait behind "Show older".
 */
export function AgentPicker({ agents, memberOf = null, picked, onToggle, now: nowAt }: {
  agents: AgentChoice[]; memberOf?: string[] | null; picked: string[]; onToggle: (id: string) => void; now?: number;
}) {
  const [query, setQuery] = useState("");
  const [showOlder, setShowOlder] = useState(false);
  const [clock] = useState(() => nowAt ?? Date.now());
  const member = useMemo(() => (memberOf ? new Set(memberOf) : null), [memberOf]);
  const { groups, hidden } = useMemo(
    () => groupAgents(agents, { query, showOlder, now: clock, memberOf: member }), [agents, query, showOlder, clock, member]);
  return (
    <div className="idn-field" data-testid="agent-picker">
      <span className="idn-label" id="grant-agents">Agents</span>
      <div className="idn-row">
        <label className="idn-search" title="Search by agent, role or project">
          <MagnifyingGlass size={14} aria-hidden />
          <input type="search" placeholder="Search agents" aria-label="Search agents"
            value={query} onChange={(e) => setQuery(e.target.value)} data-testid="agent-search" />
        </label>
        <span className="idn-spacer" />
        {hidden || showOlder ? (
          <button type="button" className="idn-btn sm ghost" aria-pressed={showOlder} data-testid="agent-show-older"
            title="Agents of archived projects and of projects with no activity in 30 days"
            onClick={() => setShowOlder((v) => !v)}>
            <Clock size={14} aria-hidden /> {showOlder ? "Hide older" : `Show older (${hidden})`}
          </button>
        ) : null}
      </div>
      {!groups.length ? (
        <p className="idn-dim idn-small" role="status" data-testid="agent-picker-empty">
          {query ? "No agent matches." : "No agent in your active projects."}
        </p>
      ) : <div className="idn-agent-picker-list">{groups.map((g) => (
        <section key={g.project.id || "none"} className="idn-agent-group" aria-label={g.project.name} data-testid={`agent-group-${g.project.id || "none"}`}>
          <div className="idn-small idn-dim idn-row"><FolderSimple size={13} aria-hidden /> <b data-user-text>{g.project.name}</b></div>
          {g.roles.map((r) => (
            <div key={r.role} className="idn-row" role="group" aria-label={`${g.project.name}: ${r.role}`}>
              <span className="idn-small idn-dim" data-testid="agent-role">{r.role}</span>
              <span className="idn-segs">
                {r.agents.map((a) => (
                  <button key={a.id} type="button" aria-pressed={picked.includes(a.id)} className="idn-agent-pick" data-agent={a.id}
                    onClick={() => onToggle(a.id)}>
                    <AgentAvatar agent={a.role_key ?? roleKey(a.id)} size={22} /> {a.name}
                  </button>
                ))}
              </span>
            </div>
          ))}
        </section>
      ))}</div>}
    </div>
  );
}

/**
 * "AGENTS THIS BUILD NEEDS" (G11): opened from a consent link, the page leads with that one
 * request: only its agents, its project and repositories, and the choices it offers. Nothing else
 * on the page is pre-selected.
 */
function ConsentPreset({ request, onOpen }: { request: ConsentRequest; onOpen: () => void }) {
  const repos = [...(request.github?.repos ?? []), ...(request.local?.names ?? [])];
  const first = request.durations[0];
  return (
    <section className="idn-card idn-full" aria-labelledby="preset-h" data-testid="consent-preset">
      <div className="idn-card-h"><h2 id="preset-h"><ShieldCheck size={16} aria-hidden /> Agents this build needs</h2>
        <span className="idn-sub" data-copy="data">{request.task}</span></div>
      <div className="idn-perms">
        {request.agents.map((a) => (
          <span key={a.id} className="idn-chip" data-testid="preset-agent"><AgentAvatar agent={a.role_key ?? a.name} size={18} /> {a.name}</span>
        ))}
        {repos.map((r) => <span key={r} className="idn-chip" data-testid="preset-repo"><GithubLogo size={12} aria-hidden /> <span data-user-text>{r}</span></span>)}
      </div>
      <div className="idn-mf">
        <span className="idn-dim idn-small" data-copy="prose">Only these agents, only for this work. Revoke any time below.</span>
        <span className="idn-spacer" />
        <button type="button" className="idn-btn primary" onClick={onOpen} data-testid="preset-open" title="Review the agents, repositories and scopes, then allow">
          <ShieldCheck size={14} aria-hidden /> {first ? allowLabel(first, request.scope) : "Review"}
        </button>
      </div>
    </section>
  );
}

function RevokeSheet({ grant, onClose, onDone }: { grant: Delegation; onClose: () => void; onDone: () => void }) {
  const guarded = useGuardedCall();
  const [preview, setPreview] = useState<CascadePreview | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    idPost<CascadePreview>(`/v1/identity/me/delegations/${encodeURIComponent(grant.id)}/revoke`, { dry_run: true })
      .then(setPreview).catch((e) => setError(said(e)));
  }, [grant.id]);
  const halts = preview?.halts ?? 0;
  return (
    <Sheet title="Revoke this grant?" icon={<Warning size={18} className="idn-bad" aria-hidden />} onClose={onClose} testId="revoke-sheet">
      <p className="idn-lede2" data-copy="prose">Their authority leaves every agent in the chain within 5 seconds. Work stops where it is; you can grant again to resume.</p>
      {preview ? (
        <ul className="idn-plain" aria-label="What revoking does" data-testid="cascade">
          {preview.items.map((i, n) => (
            <li key={`${i.kind}-${n}`} className="idn-cx">
              <span className="idn-i" aria-hidden>{i.kind === "runs" ? <Prohibit size={14} /> : <ArrowsClockwise size={14} />}</span>
              <span><span>{i.label}</span><small data-copy="data" title={i.detail}>{plainText(i.detail)}</small></span>
              <span className="idn-n">{i.count}</span>
            </li>
          ))}
        </ul>
      ) : !error ? <div className="idn-row idn-dim" role="status"><span className="idn-blink" aria-hidden /> Working out what stops…</div> : null}
      <ErrorLine error={error} />
      <div className="idn-mf">
        <span className="idn-spacer" />
        <button type="button" className="idn-btn ghost" onClick={onClose}>Cancel</button>
        <button type="button" className="idn-btn danger solid" disabled={!preview || busy} data-testid="revoke-confirm"
          onClick={async () => {
            setBusy(true);
            try {
              await guarded("Revoking a grant halts its agents.", () => idPost(`/v1/identity/me/delegations/${encodeURIComponent(grant.id)}/revoke`, {}));
              showToast("success", "Grant revoked");
              onDone();
            } catch (e) { setError(said(e)); setBusy(false); }
          }}>
          <Prohibit size={14} aria-hidden /> {halts ? `Revoke and halt ${halts} ${halts === 1 ? "run" : "runs"}` : "Revoke"}
        </button>
      </div>
    </Sheet>
  );
}
