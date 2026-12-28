/**
 * JUST-IN-TIME CONSENT, as the API asks for it (IDENTITY.md §7.3 2; engine identity/consent.py).
 *
 * Starting work a person's standing grants do not cover answers `409` with this body, flat (the
 * API's install_consent_handler):
 *
 *   { error: "consent_required", scope?: "workflow_run" | "schedule", task, task_run_id,
 *     agents: [{id, name, role_key}], permissions, projects,
 *     github: {repo, repos, permissions: {contents, pull_requests, …}, summary} | null,
 *     durations: [{kind: "task"|"standing", label, days}], max_days }
 *
 * The console shows the consent sheet, creates the grant the person picks with
 * POST /v1/identity/me/delegations, and re-sends the ORIGINAL start request unchanged: a task
 * grant's `pending:` run id is claimed by the new run, a standing grant simply covers it.
 * A multi-repo app's first build adds `multirepo` (engine multirepo/grants.py consent_details):
 * the exact repositories and access for the run, the ones it cannot reach, and how the token
 * works. The sheet then asks "Which repositories may the agents touch?"; without it, it is as before.
 * Pure functions here; the sheet (components/identity/consent-sheet.tsx) is the UI.
 */
import { multirepoConsentFrom, type MultiRepoConsent } from "../multirepo";
export type ConsentDuration = { kind: "task" | "standing"; label: string; days: number | null };

export type ConsentGithub = {
  repo: string;
  repos: string[];
  /** GitHub App permission levels: {contents: "write", pull_requests: "write", …}. */
  permissions: Record<string, string>;
  summary: string;
};

/** Repositories BOSS keeps on this machine (local-first projects): named, never GitHub access. */
export type ConsentLocal = {
  repo: string;
  repos: string[];
  /** "on this machine" (engine identity/consent.py LOCAL_SUMMARY). */
  summary: string;
  /** What the sheet calls them: the app's name ("CSV quality desk"), never `local_<project>/…`. */
  names: string[];
};

export type ConsentRequest = {
  /** "workflow_run" | "schedule" for a workflow or a schedule; absent for a build. */
  scope: string | null;
  /** What the work is ("Interview Scorecard"). */
  task: string;
  /** The task grant's run id (`pending:…`), null for a schedule (standing grants only). */
  task_run_id: string | null;
  agents: { id: string; name: string; role_key: string | null }[];
  permissions: string[];
  projects: string[];
  github: ConsentGithub | null;
  /** The run's repositories on this machine (BOSSAPP-1163), sent back as `local`. */
  local: ConsentLocal | null;
  durations: ConsentDuration[];
  max_days: number | null;
  /** A multi-repo app's repositories for this run, when the API sent them. */
  multirepo?: MultiRepoConsent | null;
  /** One line on what this consent also covers (a new piece of work: its delivery workflow). */
  covers?: string | null;
  /** The request's own page (`/account/agents?consent=pcn_…`, G11): bound to the person asked,
   *  shown wherever a start is refused so the person can grant it later or from another device. */
  consent_url?: string | null;
  /** Called with the new grant id, or null when the person cancels. */
  onDecided?: (grantId: string | null) => void;
};

export type GrantCreateBody = {
  agents: string[];
  permissions: string[];
  projects: string[];
  kind: "task" | "standing";
  task_run_id?: string;
  days?: number;
  github?: Record<string, unknown>;
  /** `{repos}` on this machine (grants._validate_local). */
  local?: { repos: string[] };
  purpose: string;
};

const str = (v: unknown): string => (typeof v === "string" ? v : "");
const strs = (v: unknown): string[] => (Array.isArray(v) ? v.filter((x): x is string => typeof x === "string") : []);

/** The sheet's request from a 409 body, or null when the body is not a consent request. */
/** A local repository in words when the engine sent no name: `local_<project>/csv-quality-desk` → "Csv quality desk". */
export function localName(full: string): string {
  const words = (full.split("/").pop() || full).replace(/[-_]+/g, " ").trim();
  return words ? words[0].toUpperCase() + words.slice(1) : full;
}

export function consentFromBody(raw: unknown): ConsentRequest | null {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const b = raw as Record<string, unknown>;
  // A body wrapped by a proxy ({detail: {...}} or {consent: {...}}) is unwrapped once — also
  // when the wrapper repeats `error: "consent_required"` itself (app/api/delivery-workflows does:
  // reading the wrapper's own empty fields asked for nothing and the grant was refused).
  for (const k of ["consent", "detail"]) {
    const inner = b[k];
    if (inner && typeof inner === "object" && !Array.isArray(inner)
        && (inner as Record<string, unknown>).error === "consent_required") return consentFromBody(inner);
  }
  if (b.error !== "consent_required") return null;
  // Each agent once (the API dedupes too: consent.agent_rows): a title never names one twice.
  const seenAgents = new Set<string>();
  const agents = (Array.isArray(b.agents) ? b.agents : []).flatMap((a) => {
    if (!a || typeof a !== "object") return [];
    const x = a as Record<string, unknown>;
    const id = str(x.id);
    if (!id || seenAgents.has(id)) return [];
    seenAgents.add(id);
    return [{ id, name: str(x.name) || id, role_key: str(x.role_key ?? x.roleKey) || null }];
  });
  const gh = b.github && typeof b.github === "object" ? b.github as Record<string, unknown> : null;
  const github: ConsentGithub | null = gh ? {
    repo: str(gh.repo),
    repos: strs(gh.repos).length ? strs(gh.repos) : (str(gh.repo) ? [str(gh.repo)] : []),
    permissions: Object.fromEntries(Object.entries(gh.permissions && typeof gh.permissions === "object" ? gh.permissions as Record<string, unknown> : {})
      .filter(([, v]) => typeof v === "string")) as Record<string, string>,
    summary: str(gh.summary),
  } : null;
  const lo = b.local && typeof b.local === "object" ? b.local as Record<string, unknown> : null;
  const localRepos = lo ? (strs(lo.repos).length ? strs(lo.repos) : (str(lo.repo) ? [str(lo.repo)] : [])) : [];
  const local: ConsentLocal | null = lo && localRepos.length
    ? { repo: str(lo.repo) || localRepos[0], repos: localRepos, summary: str(lo.summary) || "on this machine",
        names: strs(lo.names).length ? strs(lo.names) : localRepos.map(localName) }
    : null;
  const durations = (Array.isArray(b.durations) ? b.durations : []).flatMap((d): ConsentDuration[] => {
    if (!d || typeof d !== "object") return [];
    const x = d as Record<string, unknown>;
    if (x.kind !== "task" && x.kind !== "standing") return [];
    return [{ kind: x.kind, label: str(x.label) || (x.kind === "task" ? "For this run only" : "Standing"), days: typeof x.days === "number" ? x.days : null }];
  });
  const taskRunId = str(b.task_run_id) || null;
  const link = consentUrlOf(b);
  return {
    scope: str(b.scope) || null,
    covers: str(b.covers) || null,
    task: str(b.task) || "this work",
    task_run_id: taskRunId,
    agents,
    permissions: strs(b.permissions),
    projects: strs(b.projects),
    github,
    local,
    // A task grant needs a run id to be claimed by; without one, only the standing choice works.
    durations: durations.filter((d) => d.kind === "standing" || taskRunId),
    max_days: typeof b.max_days === "number" ? b.max_days : null,
    ...(b.multirepo ? { multirepo: multirepoConsentFrom(b.multirepo) } : {}),
    ...(link ? { consent_url: link } : {}),
  };
}

/** The one link a consent request carries (engine identity/consent.asked): `consent_url`, else
 *  the older `grant_url` / `grant_href`. Only a console path or an http(s) URL; anything else is
 *  dropped, so a body can never put a script URL behind "Grant access". */
export function consentUrlOf(raw: unknown): string | null {
  if (!raw || typeof raw !== "object") return null;
  const b = raw as Record<string, unknown>;
  for (const k of ["consent_url", "grant_url", "grant_href"]) {
    const v = str(b[k]).trim();
    if (v && (/^\/(?!\/)/.test(v) || /^https?:\/\//i.test(v))) return v;
  }
  return null;
}

/** A duration choice as the sheet's button says it (G11): "Allow for this build", "Allow for 30
 *  days". The API's own label stays the tooltip. */
export function allowLabel(d: ConsentDuration, scope: string | null = null): string {
  if (d.kind === "task") return scope === "workflow_run" ? "Allow for this run" : "Allow for this build";
  if (typeof d.days === "number" && d.days > 0) return `Allow for ${d.days} ${d.days === 1 ? "day" : "days"}`;
  return `Allow · ${d.label}`;
}

/** From an IdentityError (lib/identity/api.ts keeps the refusal's body). */
export function consentFromError(e: unknown): ConsentRequest | null {
  if (!e || typeof e !== "object") return null;
  const x = e as { status?: unknown; code?: unknown; body?: unknown };
  // Read from the BODY, not only the code: a route that raises the consent request as FastAPI's
  // `detail` ({"detail": {"error": "consent_required", …}}) has no top-level code, and its 409
  // reached the person as a raw "consent_required" with no sheet (tester P0-4, template apply).
  if (x.status !== 409) return null;
  return consentFromBody(x.body);
}

/**
 * The grant the person picked, as POST /v1/identity/me/delegations takes it. Permissions are
 * sent as asked (the API already kept only delegable ones; dropping one would leave the grant
 * short and the retry would 409 again). The GitHub scope is `{repos, ...levels}` — never the
 * 409's own object, whose `repo`/`summary` keys the API refuses.
 */
export function grantBodyFor(request: ConsentRequest, duration: ConsentDuration): GrantCreateBody {
  const body: GrantCreateBody = {
    agents: request.agents.map((a) => a.id),
    permissions: [...request.permissions],
    projects: [...request.projects],
    kind: duration.kind,
    purpose: request.task,
  };
  if (duration.kind === "task" && request.task_run_id) body.task_run_id = request.task_run_id;
  if (duration.kind === "standing" && typeof duration.days === "number") body.days = duration.days;
  if (request.github && request.github.repos.length) body.github = { repos: [...request.github.repos], ...request.github.permissions };
  // A repository on this machine is granted as `local`: without it the grant covered nothing the
  // follow-up build named, and Request changes answered 409 for good (BOSSAPP-1163).
  if (request.local && request.local.repos.length) body.local = { repos: [...request.local.repos] };
  return body;
}

/** Browser only: open the sheet and resolve with the grant id, or null when cancelled. */
export function askConsent(request: ConsentRequest): Promise<string | null> {
  if (typeof window === "undefined") return Promise.resolve(null);
  return new Promise((resolve) => {
    window.dispatchEvent(new CustomEvent<ConsentRequest>(CONSENT_EVENT, { detail: { ...request, onDecided: resolve } }));
  });
}

export const CONSENT_EVENT = "boss:consent-required";

/**
 * Run a start; when the API answers 409 consent_required, ask the person and, once they grant,
 * re-send the same start unchanged — once. Cancelling rethrows the original refusal.
 */
export async function withConsent<T>(start: () => Promise<T>): Promise<T> {
  try {
    return await start();
  } catch (e) {
    const request = consentFromError(e);
    if (!request) throw e;
    const granted = await askConsent(request);
    if (!granted) throw e;
    return start();
  }
}

/**
 * The same, for a server action's result (actions.ts postJsonReturn answers a 409
 * consent_required as `{ok: false, data: {consent}}`): ask, and once granted call again — once.
 * Every press of an agent's offer goes through it (the dock, Ask BOSS on the Command Center), so
 * a "Give consent" offer (a call refused for want of consent in an agent turn) opens the sheet
 * and then runs the call it was made from.
 */
export async function withConsentResult<R extends { ok: boolean; data?: unknown }>(call: () => Promise<R>): Promise<R> {
  const r = await call();
  const data = r.data as Record<string, unknown> | undefined;
  // callAction already asked (data.consentAsked): never a second sheet.
  const asked = !r.ok && !data?.consentAsked ? consentFromBody(data?.consent) : null;
  if (asked && await askConsent(asked)) return call();
  return r;
}

/** Where a consent request can be given from a link: /account/agents?consent=<id>. */
export const CONSENT_LINK_PARAM = "consent";

/** An offer made from a call refused for want of consent (engine intent_router.consent_link). */
export type ConsentLink = { consent_id?: string; grant_href?: string; grant_url?: string; consent_url?: string };

