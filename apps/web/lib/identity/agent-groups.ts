/**
 * THE AGENTS PAGE, GROUPED (G11). The operator, 2026-12-23: `/account/agents` "is unusable": one
 * flat list of every agent of every project, archived and old test projects included.
 *
 * Pure: agents grouped by project, then role; a search over name, role and project; agents of
 * archived projects and of projects with no activity in STALE_DAYS hidden until "Show older"; and
 * only the projects the person is a member of (an agent of a project they are not in is not
 * theirs to grant to).
 */

export const STALE_DAYS = 30;

export type ProjectFacts = { id: string; name: string; archived?: boolean; last_activity_at?: string | null };

export type AgentChoice = {
  id: string;
  name: string;
  role_key?: string | null;
  /** Every project it works in (GET /v1/identity/agents `project_list`); none: org-wide. */
  projects?: ProjectFacts[];
};

/** The group of agents that work in no project. */
export const NO_PROJECT: ProjectFacts = { id: "", name: "Not in a project" };

export type RoleGroup = { role: string; agents: AgentChoice[] };
export type ProjectGroup = { project: ProjectFacts; roles: RoleGroup[] };
export type Grouped = { groups: ProjectGroup[]; hidden: number; shown: number };

/** Archived, or nothing has happened in it for STALE_DAYS (no build, workflow run or meeting). */
export function isOlder(p: ProjectFacts, now: number): boolean {
  if (p.archived) return true;
  if (!p.last_activity_at) return false;
  const at = Date.parse(p.last_activity_at);
  return Number.isFinite(at) && now - at > STALE_DAYS * 86_400_000;
}

export function roleWords(role: string | null | undefined): string {
  const r = (role || "").replace(/[_-]+/g, " ").trim();
  return r ? r[0].toUpperCase() + r.slice(1) : "Other";
}

/** `{id, name, role_key, project_list}` rows from the API, as choices. */
export function choicesFrom(rows: readonly Record<string, unknown>[]): AgentChoice[] {
  return rows.flatMap((r) => {
    const id = typeof r.id === "string" ? r.id : "";
    if (!id) return [];
    const list = Array.isArray(r.project_list) ? r.project_list : [];
    const projects = list.flatMap((p): ProjectFacts[] => {
      if (!p || typeof p !== "object") return [];
      const x = p as Record<string, unknown>;
      if (typeof x.id !== "string") return [];
      return [{ id: x.id, name: typeof x.name === "string" && x.name ? x.name : x.id, archived: x.archived === true,
                last_activity_at: typeof x.last_activity_at === "string" ? x.last_activity_at : null }];
    });
    return [{ id, name: typeof r.name === "string" && r.name ? r.name : id,
              role_key: typeof r.role_key === "string" ? r.role_key : null, projects }];
  });
}

export function groupAgents(agents: readonly AgentChoice[], opts: {
  query?: string; showOlder?: boolean; now: number; memberOf?: ReadonlySet<string> | null;
}): Grouped {
  const q = (opts.query || "").trim().toLowerCase();
  const byProject = new Map<string, { project: ProjectFacts; roles: Map<string, AgentChoice[]> }>();
  const hiddenIds = new Set<string>();
  const shownIds = new Set<string>();
  for (const a of agents) {
    // An agent in no project (an org-wide identity) is listed under NO_PROJECT, never dropped.
    for (const p of a.projects?.length ? a.projects : [NO_PROJECT]) {
      const unscoped = p === NO_PROJECT;
      if (!unscoped && opts.memberOf && !opts.memberOf.has(p.id)) continue;
      if (!unscoped && !opts.showOlder && isOlder(p, opts.now)) { hiddenIds.add(a.id); continue; }
      const role = roleWords(a.role_key);
      if (q && ![a.name, role, a.role_key ?? "", p.name].some((s) => s.toLowerCase().includes(q))) continue;
      const g = byProject.get(p.id) ?? { project: p, roles: new Map<string, AgentChoice[]>() };
      const list = g.roles.get(role) ?? [];
      if (!list.some((x) => x.id === a.id)) list.push(a);
      g.roles.set(role, list);
      byProject.set(p.id, g);
      shownIds.add(a.id);
    }
  }
  const groups = [...byProject.values()]
    .sort((x, y) => (x.project === NO_PROJECT ? 1 : 0) - (y.project === NO_PROJECT ? 1 : 0)
      || x.project.name.localeCompare(y.project.name))
    .map((g) => ({
      project: g.project,
      roles: [...g.roles.entries()].sort(([x], [y]) => x.localeCompare(y))
        .map(([role, list]) => ({ role, agents: [...list].sort((x, y) => x.name.localeCompare(y.name)) })),
    }));
  // Hidden: agents ONLY in older projects (one also shown elsewhere is not hidden).
  const hidden = [...hiddenIds].filter((id) => !shownIds.has(id)).length;
  return { groups, hidden, shown: shownIds.size };
}
