/**
 * THE REPO TAB'S STATE AND READS (BOSSAPP-1577, T14; wireframes W3a-W3d). Pure functions and the
 * T13 reads (/v1/projects/{id}/repo/*), so the views stay thin and every rule here is tested.
 *
 *   the link   every view is a shareable URL on the project page:
 *                ?project_id=…&area=project&tab=repo&rv=<view>&repo=&ref=&path=&base=&head=&sha=
 *              `rv` code (default) · blame · commits · branches · compare · pulls. `sha` alone on
 *              compare is ONE commit: base = its parent (G4: the old /projects/<id>/commits/<sha>
 *              page redirects here through repoCommitHref).
 *   provider   nothing here knows GitHub from a local repo or Bitbucket (G5): the API names the
 *              repository; the tab only ever says "the repository".
 *   switch     the API's BOSS_REPO_BROWSE_ENABLED (default on). Off, the routes answer
 *              `repo_browse_off` and the tab shows the old History list instead.
 */
import type {
  RepoBlameResponse, RepoCommit, RepoCommitsResponse, RepoCompareResponse, RepoFileResponse, RepoRef, RepoRefsResponse,
  RepoSearchResponse, RepoTreeResponse,
} from "@boss/api-client";

import { formatDate } from "../../../lib/datetime";
import { IdentityError, idGet, idPost } from "../../../lib/identity/api";
import { TABS } from "../../../lib/project-experience";
import { BOSS_BRANCH } from "../../../lib/new-work";
import { isLocalRepo } from "../../../lib/repo-links";
import { localName } from "../../../lib/identity/consent";

export type RepoView = "code" | "blame" | "commits" | "branches" | "compare" | "pulls" | "search";
export const REPO_VIEWS: RepoView[] = ["code", "blame", "commits", "branches", "compare", "pulls", "search"];

export type RepoState = {
  view: RepoView; repo: string | null; ref: string | null; path: string;
  base: string | null; head: string | null; sha: string | null;
  /** Search code: the text (a regex) to find at the ref. */
  q?: string | null;
  /** Commits: "repo" for the whole repository when the project is one app of several. */
  scope?: "repo" | null;
  /** Code: the line a search hit opened at (scrolled to and marked). */
  line?: number | null;
};

const PARAMS = { view: "rv", repo: "repo", ref: "ref", path: "path", base: "base", head: "head", sha: "sha", q: "q", scope: "rscope", line: "line" } as const;
export const REPO_PARAMS: string[] = Object.values(PARAMS);

const str = (v: string | null): string | null => (v && v.trim() ? v.trim() : null);

/** The tab that holds the Repo view: `repo` once the project page has one (T12), until then the
 *  Repo & knowledge tab it is mounted in. */
export function repoTabKey(): string {
  return (TABS as readonly string[]).includes("repo") ? "repo" : "knowledge";
}

export function readRepoState(search: string): RepoState {
  const p = new URLSearchParams(search);
  const raw = p.get(PARAMS.view) ?? "";
  const view = (REPO_VIEWS as string[]).includes(raw) ? raw as RepoView : "code";
  return {
    view, repo: str(p.get(PARAMS.repo)), ref: str(p.get(PARAMS.ref)), path: (p.get(PARAMS.path) ?? "").replace(/^\/+|\/+$/g, ""),
    base: str(p.get(PARAMS.base)), head: str(p.get(PARAMS.head)), sha: str(p.get(PARAMS.sha)), q: str(p.get(PARAMS.q)),
    scope: p.get(PARAMS.scope) === "repo" ? "repo" : null,
    line: /^[1-9]\d{0,6}$/.test(p.get(PARAMS.line) ?? "") ? Number(p.get(PARAMS.line)) : null,
  };
}

/** The URL patch for a state: everything the view does not use is dropped, so a link carries
 *  only what it shows (and Back steps through views, not through stale params). */
export function repoPatch(s: Partial<RepoState>): Record<string, string | null> {
  const v = s.view ?? "code";
  const keep = (k: keyof RepoState, used: boolean) => (used && s[k] ? String(s[k]) : null);
  const fileish = v === "code" || v === "blame" || v === "commits";
  const search = v === "search";
  return {
    [PARAMS.view]: v === "code" ? null : v,
    [PARAMS.repo]: keep("repo", true),
    // The ref rides through every view, Compare and Pull requests included, so Commits after a
    // compare is still on the branch the person picked (walk R-6).
    [PARAMS.ref]: keep("ref", true),
    // One commit's diff keeps the file it was opened from, so </> there browses THAT file at
    // the commit, never the README (walk R-6).
    [PARAMS.path]: keep("path", fileish || (v === "compare" && !!s.sha)),
    [PARAMS.base]: keep("base", v === "compare" && !s.sha),
    [PARAMS.head]: keep("head", v === "compare" && !s.sha),
    [PARAMS.sha]: keep("sha", v === "compare"),
    [PARAMS.q]: keep("q", search),
    [PARAMS.scope]: keep("scope", v === "commits"),
    [PARAMS.line]: keep("line", v === "code" && !!s.path),
  };
}

/** A shareable link to a Repo view of a project. */
export function repoHref(projectId: string, s: Partial<RepoState> = {}, tab = repoTabKey()): string {
  const q = new URLSearchParams({ project_id: projectId, area: "project", tab });
  for (const [k, v] of Object.entries(repoPatch(s))) if (v) q.set(k, v);
  return `/?${q.toString()}`;
}

/** ONE COMMIT (G4): Repo › Compare with base = its parent. The old commit page redirects here. */
export function repoCommitHref(projectId: string, sha: string, repo?: string | null): string {
  return repoHref(projectId, { view: "compare", sha, repo: repo ?? null });
}

// ── the reads ─────────────────────────────────────────────────────────────────────────────────

const base = (projectId: string) => `/v1/projects/${encodeURIComponent(projectId)}/repo`;
function qs(o: Record<string, string | number | boolean | null | undefined>): string {
  const q = new URLSearchParams();
  for (const [k, v] of Object.entries(o)) if (v !== null && v !== undefined && v !== "") q.set(k, String(v));
  const t = q.toString();
  return t ? `?${t}` : "";
}

/** THE LIVE CHECK IS BOUNDED (re-walk 2, M-10): each pull request's live view from its host gets
 *  this long; past it the row keeps its last known state and the list says "live check slow"
 *  quietly, never a spinner that runs on. */
export const LIVE_CHECK_MS = 6000;

/** `p`, or "slow" once `ms` passed first; "failed" when it rejected. Never rejects. */
export function withinDeadline<T>(p: Promise<T>, ms: number = LIVE_CHECK_MS): Promise<{ value: T } | "slow" | "failed"> {
  return new Promise((done) => {
    const t = setTimeout(() => done("slow"), ms);
    p.then((value) => { clearTimeout(t); done({ value }); }, () => { clearTimeout(t); done("failed"); });
  });
}

/** One pull request's live row from its host: the row view (one host read), never the change
 *  page's whole view (files, diff, commit stats, threads, reviews, checks: 7-16 s a row). */
export function livePrPath(projectId: string, owner: string, repo: string, n: number): string {
  return `/v1/projects/${encodeURIComponent(projectId)}/github-changes/${encodeURIComponent(owner)}/${encodeURIComponent(repo)}/${n}?view=row`;
}

/** The list's live-state cue: checking (a spinner, while any check runs), slow (quiet, once
 *  every check settled and some ran past the deadline), or nothing. */
export function liveCue(checking: number, slow: number): { kind: "checking" | "slow" | null; words: string; tip: string } {
  if (checking > 0) return { kind: "checking", words: "checking live state", tip: "Reading each pull request's live state from its host; rows update as they land" };
  if (slow > 0) {
    const secs = Math.round(LIVE_CHECK_MS / 1000);
    return { kind: "slow", words: "live check slow",
             tip: `The host took over ${secs} s for ${slow} pull request${slow === 1 ? "" : "s"}; showing the last known state` };
  }
  return { kind: null, words: "", tip: "" };
}

const inFlight = new Map<string, Promise<unknown>>();
/** One request for the same read asked twice at once; forgotten once it settles. */
export function shared<T>(key: string, load: () => Promise<T>): Promise<T> {
  const had = inFlight.get(key) as Promise<T> | undefined;
  if (had) return had;
  const p = load();
  inFlight.set(key, p);
  const forget = () => { window.setTimeout(() => { if (inFlight.get(key) === p) inFlight.delete(key); }, 0); };
  p.then(forget, forget);
  return p;
}

export const repoApi = {
  refs: (p: string, repo: string | null) => idGet<RepoRefsResponse>(`${base(p)}/refs${qs({ repo })}`),
  tree: (p: string, repo: string | null, ref: string | null) =>
    idGet<RepoTreeResponse>(`${base(p)}/tree${qs({ repo, ref, recursive: true })}`),
  /** The file pane and About this file read the same file at once: one request. */
  file: (p: string, repo: string | null, ref: string | null, path: string) => shared(`${base(p)}/file${qs({ repo, ref, path })}`,
    () => idGet<RepoFileResponse>(`${base(p)}/file${qs({ repo, ref, path })}`)),
  commits: (p: string, repo: string | null, ref: string | null, path: string, skip = 0, limit = 30) =>
    idGet<RepoCommitsResponse>(`${base(p)}/commits${qs({ repo, ref, path, skip, limit })}`),
  blame: (p: string, repo: string | null, ref: string | null, path: string) =>
    idGet<RepoBlameResponse>(`${base(p)}/blame${qs({ repo, ref, path })}`),
  compare: (p: string, repo: string | null, b: string, h: string) =>
    idGet<RepoCompareResponse>(`${base(p)}/compare${qs({ repo, base: b, head: h })}`),
  search: (p: string, repo: string | null, ref: string | null, q: string) =>
    idGet<RepoSearchResponse>(`${base(p)}/search${qs({ repo, ref, q, limit: 100 })}`),
  /** Open a PR from `head` into `base` (W3d-1): a change set on a local repository. */
  openPull: (p: string, repo: string | null, b: string, h: string) =>
    idPost<OpenedPull>(`${base(p)}/pulls`, { ...(repo ? { repo } : {}), base: b, head: h }),
};

/** What POST …/repo/pulls answers: the PR (or change set) now open for that head. */
export type OpenedPull = { source: "local" | "github"; number: number; url: string; href: string; base: string; head: string;
  /** It was already open for this head and base: returned unchanged, never refreshed. */
  existing?: boolean };

/** Search hits grouped by file, in the order the API found them. */
export function byFile<T extends { file: string }>(hits: T[]): { file: string; items: T[] }[] {
  const out = new Map<string, T[]>();
  for (const h of hits) out.set(h.file, [...(out.get(h.file) ?? []), h]);
  return [...out.entries()].map(([file, items]) => ({ file, items }));
}

/** The API's refusal, in its own words, and its code (`repo_browse_off`, `no_repository`, …). */
export function repoRefusal(e: unknown): { code: string; sentence: string } {
  if (e instanceof IdentityError) {
    const b = e.body ?? {};
    const code = typeof b.error === "string" ? b.error : String(e.code);
    const sentence = typeof b.message === "string" && b.message ? b.message : e.message;
    return { code, sentence };
  }
  return { code: "unknown", sentence: e instanceof Error && e.message ? e.message : "BOSS did not answer." };
}

// ── pure rules ────────────────────────────────────────────────────────────────────────────────

/** Compare opens on something to compare: the default branch against the newest other branch
 *  (one click from the tab to a diff). Null when the repository has one branch. */
export function defaultCompare(refs: Pick<RepoRefsResponse, "branches" | "default_branch"> | null, picked: string | null = null,
                               prs: readonly RepoPr[] | null = null): { base: string; head: string } | null {
  if (!refs) return null;
  const main = refs.default_branch ?? refs.branches.find((b) => b.default)?.name ?? refs.branches[0]?.name ?? null;
  if (!main) return null;
  // THE BRANCH THE PERSON PICKED IS WHAT COMPARE SHOWS (walk R-6): main ← their branch.
  if (picked && picked !== main) return { base: main, head: picked };
  const others = refs.branches.filter((b) => b.name !== main);
  if (!others.length) return null;
  // WORK STILL OPEN, NOT WORK ALREADY MERGED (re-walk 5, R5-6): Compare opened on a merged PR's
  // branch and offered "Open a PR" — a duplicate for work that landed. A branch whose PRs all
  // merged or closed is passed over while another branch is still open; with none, the newest.
  const done = new Set((prs ?? []).filter((p) => p.state !== "open" && p.branch
    && !(prs ?? []).some((q) => q.state === "open" && q.branch === p.branch)).map((p) => p.branch as string));
  const live = others.filter((b) => !done.has(b.name));
  const pool = live.length ? live : others;
  const newest = [...pool].sort((x, y) => (y.date ?? "").localeCompare(x.date ?? ""))[0];
  return { base: main, head: newest.name };
}

/** Filter branches or tags as the person types (find-as-you-type, like GitHub's picker). */
/** The repositories a project reads, one per name (two bindings of one repository are one choice). */
/** A REPOSITORY IN WORDS (re-walk 2, M-13): the picker shows a name a person reads — a local
 *  repository's name and "on this machine", a GitHub one's name and owner — never the raw slug
 *  ("local_helpdesk-laptop/helpdesk-laptop · primary"); the full slug stays in the tooltip. */
export function repoWords(fullName: string, role?: string | null): { name: string; where: string; tip: string } {
  const full = String(fullName || "");
  const local = isLocalRepo(full);
  const [owner, ...rest] = full.split("/");
  const name = local ? localName(full) : (rest.join("/") || full);
  const where = local ? "on this machine" : rest.length ? owner : "";
  return { name, where, tip: `${full}${role ? ` · ${role}` : ""}` };
}

export function distinctRepos<T extends { full_name: string }>(repos: T[]): T[] {
  const seen = new Set<string>();
  return repos.filter((r) => (seen.has(r.full_name.toLowerCase()) ? false : (seen.add(r.full_name.toLowerCase()), true)));
}

/** A search hit's text in parts, the matches marked (case as the search ran: a regex, else literal). */
export function markHits(text: string, q: string): { t: string; hit: boolean }[] {
  if (!q) return [{ t: text, hit: false }];
  let rx: RegExp;
  try { rx = new RegExp(q, "g"); } catch { rx = new RegExp(q.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"), "g"); }
  const out: { t: string; hit: boolean }[] = [];
  let at = 0;
  for (const m of text.matchAll(rx)) {
    if (!m[0]) break;
    if (m.index! > at) out.push({ t: text.slice(at, m.index), hit: false });
    out.push({ t: m[0], hit: true });
    at = m.index! + m[0].length;
  }
  if (at < text.length) out.push({ t: text.slice(at), hit: false });
  return out.length ? out : [{ t: text, hit: false }];
}

/** Commits whose message holds the words (find-as-you-type over what is loaded). */
export function filterMessages<T extends { message: string }>(items: T[], q: string): T[] {
  const t = q.trim().toLowerCase();
  return t ? items.filter((c) => c.message.toLowerCase().includes(t)) : items;
}

export function filterRefs(refs: RepoRef[], q: string): RepoRef[] {
  const t = q.trim().toLowerCase();
  return t ? refs.filter((r) => r.name.toLowerCase().includes(t)) : refs;
}

/** The file a folder opens on: its README, as GitHub and Bitbucket do. */
export function readmeOf(paths: string[], folder: string): string | null {
  const prefix = folder ? `${folder}/` : "";
  const here = paths.filter((p) => p.startsWith(prefix) && !p.slice(prefix.length).includes("/"));
  return here.find((p) => /^readme(\.(md|markdown|txt|rst))?$/i.test(p.slice(prefix.length))) ?? null;
}

/** Commits grouped by their day ("Commits on Dec 6, 2026"), newest first, by the UTC day (one
 *  text on the server and in the browser). */
export function byDay<T extends { date: string | null }>(items: T[]): { day: string; items: T[] }[] {
  const out: { day: string; items: T[] }[] = [];
  for (const c of items) {
    const day = formatDate(c.date, "Undated");
    const last = out[out.length - 1];
    if (last && last.day === day) last.items.push(c); else out.push({ day, items: [c] });
  }
  return out;
}

/** "2h", "3d", "5w", "4mo", "2y": a commit's age, short, for blame and lists. `now` is the
 *  browser's clock after mount (0 before it: no age yet, so the server's text matches). */
export function ageWords(iso: string | null | undefined, now: number): string {
  const t = iso ? Date.parse(iso) : NaN;
  if (Number.isNaN(t) || !now) return "";
  const s = Math.max(0, (now - t) / 1000);
  if (s < 3600) return `${Math.max(1, Math.round(s / 60))}m`;
  if (s < 86400) return `${Math.round(s / 3600)}h`;
  if (s < 86400 * 14) return `${Math.round(s / 86400)}d`;
  if (s < 86400 * 60) return `${Math.round(s / 86400 / 7)}w`;
  if (s < 86400 * 365) return `${Math.round(s / 86400 / 30)}mo`;
  return `${Math.round(s / 86400 / 365)}y`;
}

/** Blame's age edge: 0 (newest commit in the file) … 4 (oldest), so the left edge shades from
 *  the accent to grey (W3b). Relative to the file's own commits, so an old repo still shows
 *  which lines moved last. */
export function ageBucket(date: string | null | undefined, dates: (string | null | undefined)[]): number {
  const ts = dates.map((d) => (d ? Date.parse(d) : NaN)).filter((n) => !Number.isNaN(n));
  const t = date ? Date.parse(date) : NaN;
  if (!ts.length || Number.isNaN(t)) return 4;
  const lo = Math.min(...ts); const hi = Math.max(...ts);
  if (hi === lo) return 0;
  return Math.min(4, Math.max(0, Math.round(((hi - t) / (hi - lo)) * 4)));
}

export function initials(name: string): string {
  const parts = name.trim().split(/[\s._-]+/).filter(Boolean);
  if (!parts.length) return "?";
  return (parts.length === 1 ? parts[0].slice(0, 1) : parts[0][0] + parts[parts.length - 1][0]).toUpperCase();
}

export function sizeWords(bytes: number | null | undefined): string {
  if (bytes == null) return "";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}

// ── pull requests and local changes, provider-neutral ────────────────────────────────────────

export type RepoPr = {
  number: number; title: string; state: "open" | "merged" | "closed" | string; href: string;
  branch: string | null; base_branch: string | null; head_sha: string | null;
  source?: "local" | "github"; created_at?: string | null;
  /** The repository it is in (a local change set's row says it; /repo/pulls rows are this one's). */
  repository?: string | null;
  /** The build that made it, when BOSS knows (/repo/pulls). */
  run_id?: string | null;
};

/** A local change set row (/v1/projects/{p}/local-changes) or a GitHub PR's change page view.
 *  `source`: which list its facts are keyed in (/repo/pulls: `changes` or `prs`). */
export function prFromRow(raw: unknown, href: string, source: "local" | "github" = "local"): RepoPr | null {
  const r = (raw && typeof raw === "object" ? raw : {}) as Record<string, unknown>;
  const n = Number(r.number);
  if (!Number.isFinite(n) || n <= 0) return null;
  const s = (v: unknown) => (typeof v === "string" && v ? v : null);
  return { number: n, title: s(r.title) ?? `#${n}`, state: s(r.state) ?? "open", href,
           branch: s(r.branch), base_branch: s(r.base_branch), head_sha: s(r.head_sha), source,
           created_at: s(r.created_at), repository: s(r.repository), run_id: s(r.run_id) };
}

/** ONE LIST, MANY SOURCES (walk N-1): the rows /repo/pulls answered, then whatever a slower read
 *  adds (the local change sets' own list, a PR's live view from its host), merged by where the
 *  row opens. A later read refreshes a row's words and state but never blanks what was known;
 *  newest number first. */
export function mergePrs(...lists: (RepoPr | null)[][]): RepoPr[] {
  const by = new Map<string, RepoPr>();
  for (const list of lists) {
    for (const p of list) {
      if (!p) continue;
      const key = p.href.toLowerCase();
      const was = by.get(key);
      if (!was) { by.set(key, p); continue; }
      const keep = <K extends keyof RepoPr>(k: K): RepoPr[K] => (p[k] ?? was[k]) as RepoPr[K];
      by.set(key, { ...was, ...p, href: was.href, title: p.title && p.title !== `#${p.number}` ? p.title : was.title,
                       branch: keep("branch"), base_branch: keep("base_branch"), head_sha: keep("head_sha"),
                       created_at: keep("created_at") ?? null, run_id: keep("run_id") ?? null, repository: keep("repository") ?? null,
                       source: was.source ?? p.source });
    }
  }
  return [...by.values()].sort((x, y) => y.number - x.number);
}

/** A branch's name as a row says it (walk N-10/P-9). A BOSS build branch (`boss/code/crun_…`) is a
 *  machine name: the row says its build's title when known, else "BOSS build branch", and the
 *  exact branch lives in the tooltip. Any other branch is its own name. THE ONE RULE for every
 *  Repo-tab row that prints a branch (lib/new-work.ts ontoWords is the composer's). */
export function branchWords(name: string | null | undefined, build?: string | null): { words: string; tip: string; machine: boolean } {
  const n = String(name ?? "");
  if (!BOSS_BRANCH.test(n)) return { words: n, tip: n, machine: false };
  const t = String(build ?? "").trim();
  return { words: t ? `Build: ${t.length > 48 ? `${t.slice(0, 47)}…` : t}` : "BOSS build branch", tip: `BOSS build branch ${n}`, machine: true };
}

// ── the Pull requests list's facts (GET /repo/pulls; walk R-14, W3d ②) ───────────────────────

export type PullChecks = { state: "running" | "passing" | "failing" | "none"; words: string };
export type PullAgent = { name: string; role_key: string; avatar?: unknown };
export type PullFacts = { created_at: string | null; checks: PullChecks; agents: PullAgent[]; run: RepoBuild | null };
export type RepoPulls = { repository: string; items: RepoPr[]; changes: Record<string, PullFacts>; prs: Record<string, PullFacts> };

const CHECK_STATES = ["running", "passing", "failing", "none"] as const;
function parseFacts(v: unknown): PullFacts {
  const x = (v && typeof v === "object" ? v : {}) as Record<string, unknown>;
  const c = (x.checks && typeof x.checks === "object" ? x.checks : {}) as Record<string, unknown>;
  const st = (CHECK_STATES as readonly string[]).includes(String(c.state)) ? c.state as PullChecks["state"] : "none";
  const run = x.run && typeof x.run === "object" ? x.run as RepoBuild : null;
  return {
    created_at: typeof x.created_at === "string" ? x.created_at : null,
    checks: { state: st, words: typeof c.words === "string" && c.words ? c.words : "No checks recorded" },
    agents: (Array.isArray(x.agents) ? x.agents : []).filter((a): a is Record<string, unknown> => !!a && typeof a === "object")
      .map((a) => ({ name: String(a.name ?? a.role_key ?? "Agent"), role_key: String(a.role_key ?? ""), avatar: a.avatar })),
    run: run && run.id ? run : null,
  };
}
export function parsePulls(v: unknown): RepoPulls {
  const x = (v && typeof v === "object" ? v : {}) as Record<string, unknown>;
  const map = (m: unknown) => Object.fromEntries(Object.entries(m && typeof m === "object" ? m as Record<string, unknown> : {}).map(([k, f]) => [k, parseFacts(f)]));
  const repository = typeof x.repository === "string" ? x.repository : "";
  const items = (Array.isArray(x.items) ? x.items : []).map((r) => {
    const o = (r && typeof r === "object" ? r : {}) as Record<string, unknown>;
    const href = typeof o.href === "string" && o.href.startsWith("/") ? o.href : null;
    return href ? prFromRow({ repository, ...o }, href, o.source === "github" ? "github" : "local") : null;
  }).filter((p): p is RepoPr => !!p);
  return { repository, items, changes: map(x.changes), prs: map(x.prs) };
}
/** A PR's facts: a local change by its number, a GitHub PR by its PR number. */
export function factsFor(p: RepoPr, pulls: RepoPulls | null): PullFacts | null {
  if (!pulls) return null;
  return (p.source === "github" ? pulls.prs : pulls.changes)[String(p.number)] ?? null;
}
export const pullsApi = {
  /** The list's rows and their facts, one read (the Pull requests view, Compare and About this
   *  file ask at once: one request). */
  facts: (p: string, repo: string | null) => shared(`${base(p)}/pulls${qs({ repo })}`,
    () => idGet<unknown>(`${base(p)}/pulls${qs({ repo })}`).then(parsePulls)),
};

/** A commit with its size (GET /repo/commits: git's shortstat; for a file's history, that file's part). */
export type SizedCommit = RepoCommit & { additions?: number; deletions?: number; files?: number };

/** A commit's size, as the Commits list says it ("+31 −4 · 3 files"); empty when unknown. */
export function commitSize(c: { additions?: number; deletions?: number; files?: number }): string {
  if (c.additions == null && c.deletions == null) return "";
  const files = c.files ? ` · ${c.files} file${c.files === 1 ? "" : "s"}` : "";
  return `+${c.additions ?? 0} −${c.deletions ?? 0}${files}`;
}

/** A diff side by side only where it reads (walk R-5): a narrow screen (768 px and under) is
 *  always unified; the person's Split stays their choice everywhere wider. */
export const NARROW_DIFF = "(max-width: 768px)";
export function shownLayout(picked: "unified" | "split", narrow: boolean): "unified" | "split" {
  return narrow ? "unified" : picked;
}

/** The open PR that covers this compare: same head branch (or head sha) and the same base. */
export function prForCompare(prs: RepoPr[], b: string, h: string, headSha?: string | null): RepoPr | null {
  return prs.find((p) => p.state === "open" && (p.branch === h || (!!headSha && p.head_sha === headSha))
                         && (!p.base_branch || p.base_branch === b)) ?? null;
}

/** The MERGED PR that carried this compare's head into its base (R5-6): "Merged in PR #n", never
 *  "Open a PR" for work that already landed. */
export function mergedPrFor(prs: RepoPr[], b: string, h: string, headSha?: string | null): RepoPr | null {
  return prs.find((p) => p.state === "merged" && (p.branch === h || (!!headSha && p.head_sha === headSha))
                         && (!p.base_branch || p.base_branch === b)) ?? null;
}

export function prCounts(prs: RepoPr[]): { open: number; merged: number; closed: number } {
  return {
    open: prs.filter((p) => p.state === "open").length,
    merged: prs.filter((p) => p.state === "merged").length,
    closed: prs.filter((p) => p.state !== "open" && p.state !== "merged").length,
  };
}

/** Git's empty tree: the base a repository's first commit is compared with (the API knows it). */
export const EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904";

/** One commit as a compare: base = its first parent (a root commit has none). */
export async function parentOf(projectId: string, repo: string | null, sha: string): Promise<string | null> {
  const h = await repoApi.commits(projectId, repo, sha, "", 0, 1);
  return h.items[0]?.parents?.[0] ?? null;
}

// ── provenance, clone and scope (GET /repo/links, /repo/about) ────────────────────────────────

export type RepoChange = { source: string; number: number; state: string; title: string; href: string; pr_url: string | null };
export type RepoBuild = { id: string; title: string; status: string; href: string };
export type RepoLink = { change: RepoChange | null; run: RepoBuild | null };
export type RepoLinks = { repository: string; commits: Record<string, RepoLink>; branches: Record<string, RepoLink> };
export type RepoAbout = {
  repository: string;
  clone: { url: string; web_url: string | null; branch: string | null; command: string };
  scope: { scoped: boolean; roots: string[]; label: string | null };
};

export const provenanceApi = {
  links: (p: string, repo: string | null, shas: string[], branches: string[]) => {
    const q = new URLSearchParams();
    if (repo) q.set("repo", repo);
    shas.slice(0, 100).forEach((s) => q.append("sha", s));
    branches.slice(0, 100).forEach((b) => q.append("branch", b));
    return idGet<RepoLinks>(`${base(p)}/links?${q.toString()}`);
  },
  about: (p: string, repo: string | null) => idGet<RepoAbout>(`${base(p)}/about${qs({ repo })}`),
};

const MERGED_PR = /Merge pull request #(\d+)|^[^\n]*\(#(\d+)\)\s*(?:\n|$)/;

/** A GitHub merge commit names its PR in its message: "Merge pull request #12 from …", or a
 *  squash merge's subject "Route new tickets to a queue (#12)". */
export function prFromMessage(projectId: string, repository: string, message: string): RepoChange | null {
  const m = MERGED_PR.exec(message);
  if (!m) return null;
  const n = Number(m[1] ?? m[2]);
  return { source: "github", number: n, state: "merged", title: "", pr_url: null,
           href: `/changes/${encodeURIComponent(projectId)}/${n}?repo=${encodeURIComponent(repository)}` };
}

/** Its words: "PR #12" when it is (or was published as) a pull request, else "Change #12". */
export function changeLabel(c: RepoChange): string {
  return c.source === "github" || c.pr_url ? `PR #${c.source === "github" ? c.number : (c.pr_url?.match(/\/pull\/(\d+)/)?.[1] ?? c.number)}` : `Change #${c.number}`;
}

/** The files that test this one, by the usual names: x_test.go, x.test.ts, test_x.py, XTest.java … */
export function relatedTests(paths: string[], path: string): string[] {
  const name = path.split("/").pop() ?? path;
  const dot = name.lastIndexOf(".");
  const stem = dot > 0 ? name.slice(0, dot) : name;
  if (/(^test_|_test$|\.test$|\.spec$|Test$|Tests$)/.test(stem)) return [];
  const want = new Set([`${stem}_test`, `${stem}.test`, `${stem}.spec`, `test_${stem}`, `${stem}Test`, `${stem}Tests`].map((s) => s.toLowerCase()));
  const ext = dot > 0 ? name.slice(dot) : "";
  return paths.filter((p) => {
    if (p === path) return false;
    const n = p.split("/").pop() ?? p;
    const d = n.lastIndexOf(".");
    // In the same language: a test of a .tsx is a .tsx (Cart.test.tsx, never test_cart.py).
    return (d > 0 ? n.slice(d) : "") === ext && want.has((d > 0 ? n.slice(0, d) : n).toLowerCase());
  }).slice(0, 5);
}

/** What the file says about itself: its leading comment or docstring, a few lines, plain. */
export function headerComment(text: string | null | undefined): string | null {
  if (!text) return null;
  const lines = text.replace(/\r/g, "").split("\n");
  let i = 0;
  while (i < lines.length && (/^\s*$/.test(lines[i]) || /^#!/.test(lines[i]) || /^\s*(package|"use (client|strict)"|'use strict')/.test(lines[i]))) i++;
  const out: string[] = [];
  const first = lines[i] ?? "";
  if (/^\s*("""|''')/.test(first)) {
    const q = first.trim().slice(0, 3);
    const rest = first.trim().slice(3);
    if (rest.includes(q)) return rest.slice(0, rest.indexOf(q)).trim() || null;
    if (rest) out.push(rest);
    for (i++; i < lines.length && !lines[i].includes(q); i++) out.push(lines[i].trim());
    if (i < lines.length) out.push(lines[i].slice(0, lines[i].indexOf(q)).trim());
  } else if (/^\s*\/\*/.test(first)) {
    for (; i < lines.length; i++) {
      out.push(lines[i].replace(/\*+\/\s*$/, "").replace(/^\s*\/\*+/, "").replace(/^\s*\*\s?/, "").trim());
      if (lines[i].includes("*/")) break;
    }
  } else {
    for (; i < lines.length && /^\s*(\/\/|#|--)/.test(lines[i]); i++) out.push(lines[i].replace(/^\s*(\/\/+|#+|--)\s?/, "").trim());
    if (!out.length && /^#\s/.test(first)) return null;
  }
  const words = out.filter(Boolean).join(" ").replace(/\s+/g, " ").trim();
  if (!words) return null;
  return words.length > 280 ? `${words.slice(0, 277)}…` : words;
}

/** Commits read from several folders (an app with several roots), newest first, once each. */
export function mergeCommits<T extends { sha: string; date: string | null }>(lists: T[][]): T[] {
  const seen = new Set<string>();
  return lists.flat().filter((c) => (seen.has(c.sha) ? false : (seen.add(c.sha), true)))
    .sort((a, b) => (b.date ?? "").localeCompare(a.date ?? ""));
}
