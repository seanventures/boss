"use client";

/**
 * IDENTITY › AGENTS (IDENTITY.md §9.6): one card per agent IDENTITY (BOSSAPP-1538) — a role's
 * per-project copies are one identity that "works in N projects" — with its sponsor, status,
 * active grants and last run; search, filters and paging read the API's page (never the whole
 * org); a role with several identities (a customised copy) folds into one group to expand. Every
 * delegation grant (person → agents) opens the lineage view.
 */
import React, { useEffect, useMemo, useRef, useState } from "react";
import { presetName } from "../../../lib/identity/words";
import { ArrowRight, CaretDown, CaretRight, FolderSimple, LinkSimple, LockSimple, MagnifyingGlass, Robot, Warning, X } from "@phosphor-icons/react";

import { AgentAvatar } from "../../agent-avatar";
import { Ago, Face, Perm, Pill, daysUntil, useNow } from "../../../components/identity/kit";
import { EmptyState, ErrorState, type ReadFailure } from "../../../components/identity/states";
import { idGet } from "../../../lib/identity/api";
import type { AgentMergePlan, AgentsPage, Delegation, Passport } from "../../../lib/identity/types";
import { MergePlan } from "./merge-plan";

type Filter = "all" | "active" | "suspended" | "revoked" | "never_used" | "unsponsored";
const FILTERS: { id: Filter; label: string; count: keyof AgentsPage["counts"] | null }[] = [
  { id: "all", label: "All", count: null }, { id: "active", label: "Active", count: null },
  { id: "suspended", label: "Suspended", count: "suspended" }, { id: "revoked", label: "Revoked", count: "revoked" },
  { id: "never_used", label: "Never used", count: "never_used" }, { id: "unsponsored", label: "No sponsor", count: "unsponsored" },
];

export function statusTone(s: Passport["status"]): "ok" | "warn" | "bad" {
  return s === "active" ? "ok" : s === "suspended" ? "warn" : "bad";
}

function expiry(d: Delegation, now: number) {
  if (d.status !== "active") return <Pill tone={d.status === "revoked" ? "bad" : "mute"}>{d.status}</Pill>;
  if (d.kind === "task") return <Pill tone="info">this build only</Pill>;
  if (!d.expires_at) return <Pill tone="warn" tip="No expiry: shows as risky in posture">until revoked</Pill>;
  const days = daysUntil(d.expires_at, now) ?? 0;
  return <Pill tone={days <= 3 ? "warn" : "ok"}>{days}d left</Pill>;
}

/** A grant's kind in words. */
export function kindWords(k: Delegation["kind"]): string {
  return k === "task" ? "One build" : k === "schedule" ? "Scheduled" : "Standing";
}

/** "Works in 29 projects", "Works in Billing", "No project". */
export function worksIn(a: Passport): string {
  const n = a.projects?.count ?? 0;
  if (!n) return "No project";
  if (n === 1) return `Works in ${a.project?.name ?? a.projects?.first[0]?.name ?? "1 project"}`;
  return `Works in ${n} projects`;
}

type Group = { role_key: string; name: string; total: number; agents: Passport[] };

/** A `group=role` page as groups: each role once, with how many identities it has. */
export function groupsOfRoles(roles: NonNullable<AgentsPage["roles"]>): Group[] {
  return roles.map((r) => ({ role_key: r.role_key, name: r.name, total: r.agents, agents: r.agent ? [r.agent] : [] }));
}

/** The page's agents in order, one entry per role: a role with several identities is one group. */
export function groupByRole(agents: Passport[], byRole: AgentsPage["by_role"]): Group[] {
  const totals = new Map(byRole.map((r) => [r.role_key, r]));
  const out = new Map<string, { role_key: string; name: string; total: number; agents: Passport[] }>();
  for (const a of agents) {
    const g = out.get(a.role_key) ?? { role_key: a.role_key, name: totals.get(a.role_key)?.name ?? a.name, total: totals.get(a.role_key)?.agents ?? 0, agents: [] };
    g.agents.push(a);
    g.total = Math.max(g.total, g.agents.length);
    out.set(a.role_key, g);
  }
  return [...out.values()];
}

/** A whole list as one page (a caller that already holds every agent, e.g. a fixture). */
export function pageOf(agents: Passport[]): AgentsPage {
  const roles = new Map<string, AgentsPage["by_role"][number]>();
  for (const a of agents) {
    const r = roles.get(a.role_key) ?? { role_key: a.role_key, name: a.name, agents: 0, projects: 0, active: 0 };
    r.agents += 1; r.projects += a.projects?.count ?? 0; r.active += a.status === "active" ? 1 : 0;
    roles.set(a.role_key, r);
  }
  const live = agents.filter((a) => a.status !== "revoked");
  return {
    agents, total: agents.length, limit: Math.max(agents.length, 1), next_cursor: null,
    counts: { all: live.length, active: agents.filter((a) => a.status === "active").length,
      suspended: agents.filter((a) => a.status === "suspended").length, revoked: agents.length - live.length,
      never_used: live.filter((a) => !a.last_run_at).length, unsponsored: agents.filter((a) => !a.sponsor).length },
    by_role: [...roles.values()], projects: [],
  };
}

/** The query string for a page of the list. */
export function agentsQuery(f: { q: string; filter: Filter; project: string; role?: string; cursor?: string | null; limit?: number; group?: "role" }): string {
  const p = new URLSearchParams();
  if (f.group) p.set("group", f.group);
  if (f.q.trim()) p.set("q", f.q.trim());
  if (f.filter !== "all") p.set("status", f.filter);
  if (f.project) p.set("project", f.project);
  if (f.role) p.set("role", f.role);
  if (f.cursor) p.set("cursor", f.cursor);
  if (f.limit) p.set("limit", String(f.limit));
  const s = p.toString();
  return `/v1/identity/agents${s ? `?${s}` : ""}`;
}

function AgentCard({ a }: { a: Passport }) {
  const projects = a.projects?.first.map((p) => p.name).join(", ");
  return (
    <a className="idn-agent-card" href={`/identity/agents/${a.id}`} data-status={a.status} data-testid={`passport-${a.role_key}`}>
      <AgentAvatar agent={a.role_key} size={44} state={a.status === "active" ? "idle" : a.status === "suspended" ? "paused" : "retired"} tip={a.name} />
      <span className="idn-agent-main">
        <b>{a.name}</b>
        <small>{a.title}</small>
        <span className="idn-agent-meta">
          {a.sponsor
            ? <span className="idn-row" title={a.sponsor.owner ? "An Owner: the default sponsor when the Passport was made. Open to change." : "Sponsor: the person accountable for this agent"}>
                <Face name={a.sponsor.name} tone={a.sponsor.hue} size={22} /> {a.sponsor.name}{a.sponsor.owner ? <span className="idn-chip">Owner</span> : null}
              </span>
            : <span className="idn-warn idn-row"><Warning size={13} aria-hidden /> No sponsor</span>}
          {/* The limit's preset, unless the title already says it ("Builder" over "builder"). */}
          {a.ceiling_preset && presetName(a.ceiling_preset).toLowerCase() !== a.title.toLowerCase()
            ? <span className="idn-chip" title="Access limit: the most anyone may delegate to it">{presetName(a.ceiling_preset)} limit</span> : null}
        </span>
        {a.projects ? <small className="idn-row" data-copy="data" title={projects ? `${projects}${(a.projects.count ?? 0) > 3 ? ", …" : ""}` : undefined} data-testid="works-in"><FolderSimple size={13} aria-hidden /> {worksIn(a)}</small> : null}
        <small>{a.active_grants} {a.active_grants === 1 ? "grant" : "grants"}, last run <Ago iso={a.last_run_at} /></small>
      </span>
      <Pill tone={statusTone(a.status)}>{a.status}</Pill>
    </a>
  );
}

/** Several identities of one role (a customised copy kept its own): folded, opened on demand. */
function RoleGroup({ g, query }: { g: Group; query: (role: string) => string }) {
  const [open, setOpen] = useState(false);
  const [all, setAll] = useState<Passport[] | null>(null);
  const [failed, setFailed] = useState(false);
  const shown = all ?? g.agents;
  const toggle = async () => {
    const next = !open;
    setOpen(next);
    if (next && !all && g.total > g.agents.length) {
      try { setAll((await idGet<AgentsPage>(query(g.role_key))).agents); setFailed(false); } catch { setFailed(true); }
    }
  };
  return (
    <div className="idn-agent-card idn-role-group" data-testid={`role-group-${g.role_key}`} data-open={open || undefined}>
      <AgentAvatar agent={g.role_key} size={44} state="idle" tip={g.name} />
      <span className="idn-agent-main">
        <b>{g.name}</b>
        <small title="One per project until an Owner merges them; a customised copy keeps its own">{g.total} agents of this role</small>
        {open ? (
          <div className="idn-agent-grid" data-testid={`role-group-${g.role_key}-agents`}>
            {shown.map((a) => <AgentCard key={a.id} a={a} />)}
            {failed ? <span className="idn-warn">Could not load this role</span> : null}
          </div>
        ) : null}
      </span>
      <button type="button" className="idn-btn sm ghost" aria-expanded={open} onClick={toggle} data-testid={`role-group-${g.role_key}-toggle`}>
        {open ? <CaretDown size={14} aria-hidden /> : <CaretRight size={14} aria-hidden />} {open ? "Fold" : `Show ${g.total}`}
      </button>
    </div>
  );
}

export function AgentsScreen({ page: initial, delegations, delegationsFailure = null, mergePlan = null }: {
  page: AgentsPage; delegations: Delegation[] | null; delegationsFailure?: ReadFailure | null;
  /** The merge an Owner may confirm (GET /v1/identity/agent-merge); none when unreadable. */
  mergePlan?: AgentMergePlan | null;
}) {
  const [filter, setFilter] = useState<Filter>("all");
  const [q, setQ] = useState("");
  const [project, setProject] = useState("");
  const [page, setPage] = useState<AgentsPage>(initial);
  const [extra, setExtra] = useState<Passport[]>([]);
  const [extraRoles, setExtraRoles] = useState<NonNullable<AgentsPage["roles"]>>([]);
  const grouped = Boolean(initial.roles);
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState(false);
  const now = useNow();
  // The query the server already answered: a filter or search that comes back to it reads nothing
  // (and React's development double-run of effects never fetches the first page twice).
  const answered = useRef(agentsQuery({ q: "", filter: "all", project: "", group: initial.roles ? "role" : undefined }));

  // A filter or search reads the API's page again (debounced), never the whole org.
  useEffect(() => {
    const query = agentsQuery({ q, filter, project, group: grouped ? "role" : undefined });
    if (query === answered.current) return;
    const ctl = new AbortController();
    const t = setTimeout(async () => {
      setBusy(true);
      try {
        setPage(await idGet<AgentsPage>(query, { signal: ctl.signal }));
        answered.current = query;
        setExtra([]); setExtraRoles([]); setFailed(false);
      } catch (e) { if (!ctl.signal.aborted) setFailed(true); } finally { if (!ctl.signal.aborted) setBusy(false); }
    }, 250);
    return () => { clearTimeout(t); ctl.abort(); };
  }, [q, filter, project, grouped]);

  const more = async () => {
    if (!page.next_cursor) return;
    setBusy(true);
    try {
      const next = await idGet<AgentsPage>(agentsQuery({ q, filter, project, cursor: page.next_cursor, group: grouped ? "role" : undefined }));
      if (grouped) setExtraRoles((x) => [...x, ...(next.roles ?? [])]);
      else setExtra((x) => [...x, ...next.agents]);
      setPage((p) => ({ ...p, next_cursor: next.next_cursor }));
      setFailed(false);
    } catch { setFailed(true); } finally { setBusy(false); }
  };

  const agents = useMemo(() => [...page.agents, ...extra], [page.agents, extra]);
  const groups = useMemo(() => (page.roles ? groupsOfRoles([...page.roles, ...extraRoles]) : groupByRole(agents, page.by_role)),
    [page.roles, extraRoles, agents, page.by_role]);
  const shownCount = page.roles ? (page.roles.length + extraRoles.length) : agents.length;
  const totalCount = page.roles ? (page.roles_total ?? page.roles.length) : page.total;
  const { counts } = page;
  const roleQuery = (role: string) => agentsQuery({ q, filter, project, role, limit: 200 });
  const filtered = Boolean(q.trim() || project || filter !== "all");

  return (
    <>
      <div className="idn-sec-h">
        <h1 className="idn-h1">Agents</h1>
        <span className="idn-sub" title="Each agent carries a Passport: what it may be given, and who sponsors it">
          {counts.all} agents, {counts.suspended} suspended{counts.never_used ? `, ${counts.never_used} never used` : ""}
        </span>
        <span className="idn-spacer" />
        <div className="idn-segs" role="group" aria-label="Show">
          {FILTERS.filter((f) => f.id !== "unsponsored" || counts.unsponsored).map((f) => (
            <button key={f.id} type="button" aria-pressed={filter === f.id} onClick={() => setFilter(f.id)} data-testid={`filter-${f.id}`}>
              {f.label}{f.count && counts[f.count] ? `, ${counts[f.count]}` : ""}
            </button>
          ))}
        </div>
      </div>
      <div className="idn-fb" role="search">
        <label className="idn-q">
          <MagnifyingGlass size={15} aria-hidden />
          <span className="idn-sr">Search agents</span>
          <input type="text" inputMode="search" placeholder="Search name or role" value={q} onChange={(e) => setQ(e.target.value)} data-testid="agents-search" />
          {q ? <button type="button" onClick={() => setQ("")} aria-label="Clear search" title="Clear search"><X size={13} aria-hidden /></button> : null}
        </label>
        {page.projects.length ? (
          <label className="idn-fsel idn-agents-project">
            <span className="idn-sr">Project</span>
            <select className="idn-fchip" value={project} onChange={(e) => setProject(e.target.value)} aria-label="Project" aria-pressed={project ? "true" : undefined} data-testid="agents-project">
              <option value="">Project: all</option>
              {page.projects.map((p) => <option key={p.id} value={p.id}>{p.name}</option>)}
            </select>
          </label>
        ) : null}
        <span className="idn-dim idn-small" aria-live="polite" data-testid="agents-total">{busy ? "Loading…" : page.roles
          ? `${page.total} ${page.total === 1 ? "agent" : "agents"} in ${totalCount} ${totalCount === 1 ? "role" : "roles"}`
          : `${page.total} ${page.total === 1 ? "agent" : "agents"}${filtered ? " match" : ""}`}</span>
      </div>
      {mergePlan ? <MergePlan plan={mergePlan} /> : null}
      {counts.unsponsored ? (
        <div className="idn-note" role="status" data-copy="prose">
          <Warning size={15} aria-hidden /> {counts.unsponsored} {counts.unsponsored === 1 ? "agent has" : "agents have"} no sponsor. Open one to assign an accountable person.
        </div>
      ) : null}
      {failed ? <div className="idn-warn idn-row" role="alert"><Warning size={14} aria-hidden /> Could not load agents. Try again.</div> : null}
      <div className="idn-agent-grid" data-testid="passports" aria-busy={busy || undefined}>
        {groups.map((g) => (g.total > 1 || !g.agents[0] ? <RoleGroup key={g.role_key} g={g} query={roleQuery} /> : <AgentCard key={g.agents[0].id} a={g.agents[0]} />))}
        {!groups.length ? (counts.all || counts.revoked
          ? <span className="idn-dim">None match this filter</span>
          : <EmptyState icon={<Robot size={20} />} title="No agents yet" testId="agents-empty">Each agent gets a Passport when it is created in Agent Studio.</EmptyState>) : null}
      </div>
      {page.next_cursor ? (
        <div className="idn-row">
          <button type="button" className="idn-btn sm" onClick={more} disabled={busy} data-testid="agents-more">
            <CaretDown size={14} aria-hidden /> Show more ({totalCount - shownCount} left)
          </button>
        </div>
      ) : null}

      <section className="idn-card" id="delegations" aria-labelledby="idn-dlg-h">
        <div className="idn-card-h">
          <h2 id="idn-dlg-h">Delegations</h2>
          {delegations ? <span className="idn-sub">{delegations.filter((d) => d.status === "active").length} active</span> : null}
        </div>
        {delegations && !delegations.length ? (
          <EmptyState compact icon={<LinkSimple size={16} />} title="No agent acts for anyone yet" testId="delegations-empty"
            action={<a className="idn-btn sm" href="/account/agents?new=1">Let an agent act for me</a>}>
            A person grants agents part of their access, for a while.
          </EmptyState>
        ) : delegations ? (
          <div className="idn-scroll">
            <table className="idn-t" data-testid="delegations">
              <thead><tr><th>Person → agents</th><th>Grant</th><th>Kind</th><th>Expires</th><th>Last used</th><th><span className="idn-sr">Open</span></th></tr></thead>
              <tbody>
                {delegations.map((d) => (
                  <tr key={d.id} data-href={`/identity/agents/delegations/${d.id}`} onClick={() => window.location.assign(`/identity/agents/delegations/${d.id}`)}>
                    <td>
                      <span className="idn-row idn-nowrap">
                        <Face name={d.user.name} tone={d.user.hue} size={26} />
                        <ArrowRight size={12} className="idn-dim" aria-hidden />
                        <span className="idn-stack">{d.agents.map((g) => <AgentAvatar key={g.id} agent={g.id.replace(/^agt_/, "")} size={24} tip={g.name} />)}</span>
                      </span>
                    </td>
                    <td><a href={`/identity/agents/delegations/${d.id}`} title={`Grant ${d.id}`}><b>{d.label}</b><small className="idn-block idn-dim">{d.user.name}</small></a></td>
                    <td><span className="idn-chip">{kindWords(d.kind)}</span></td>
                    <td>{expiry(d, now)}</td>
                    <td className="idn-dim"><Ago iso={d.last_used_at} /></td>
                    <td><ArrowRight size={14} className="idn-dim" aria-hidden /></td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : delegationsFailure ? <ErrorState compact what="delegations" failure={delegationsFailure} />
          : <div className="idn-row idn-dim" data-testid="locked-delegations"><LockSimple size={14} aria-hidden /> Needs <Perm p="delegation:read_all" sm /></div>}
      </section>
    </>
  );
}
