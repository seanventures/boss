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
  RepoBlameResponse, RepoCommitsResponse, RepoCompareResponse, RepoFileResponse, RepoRef, RepoRefsResponse,
  RepoSearchResponse, RepoTreeResponse,
} from "@boss/api-client";

import { IdentityError, idGet } from "../../../lib/identity/api";
import { TABS } from "../../../lib/project-experience";

export type RepoView = "code" | "blame" | "commits" | "branches" | "compare" | "pulls" | "search";
export const REPO_VIEWS: RepoView[] = ["code", "blame", "commits", "branches", "compare", "pulls", "search"];

export type RepoState = {
  view: RepoView; repo: string | null; ref: string | null; path: string;
  base: string | null; head: string | null; sha: string | null;
  /** Search code: the text (a regex) to find at the ref. */
  q?: string | null;
};

const PARAMS = { view: "rv", repo: "repo", ref: "ref", path: "path", base: "base", head: "head", sha: "sha", q: "q" } as const;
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
    [PARAMS.ref]: keep("ref", fileish || search || v === "branches"),
    [PARAMS.path]: keep("path", fileish),
    [PARAMS.base]: keep("base", v === "compare" && !s.sha),
    [PARAMS.head]: keep("head", v === "compare" && !s.sha),
    [PARAMS.sha]: keep("sha", v === "compare"),
    [PARAMS.q]: keep("q", search),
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

export const repoApi = {
  refs: (p: string, repo: string | null) => idGet<RepoRefsResponse>(`${base(p)}/refs${qs({ repo })}`),
  tree: (p: string, repo: string | null, ref: string | null) =>
    idGet<RepoTreeResponse>(`${base(p)}/tree${qs({ repo, ref, recursive: true })}`),
  file: (p: string, repo: string | null, ref: string | null, path: string) =>
    idGet<RepoFileResponse>(`${base(p)}/file${qs({ repo, ref, path })}`),
  commits: (p: string, repo: string | null, ref: string | null, path: string, skip = 0, limit = 30) =>
    idGet<RepoCommitsResponse>(`${base(p)}/commits${qs({ repo, ref, path, skip, limit })}`),
  blame: (p: string, repo: string | null, ref: string | null, path: string) =>
    idGet<RepoBlameResponse>(`${base(p)}/blame${qs({ repo, ref, path })}`),
  compare: (p: string, repo: string | null, b: string, h: string) =>
    idGet<RepoCompareResponse>(`${base(p)}/compare${qs({ repo, base: b, head: h })}`),
  search: (p: string, repo: string | null, ref: string | null, q: string) =>
    idGet<RepoSearchResponse>(`${base(p)}/search${qs({ repo, ref, q, limit: 100 })}`),
};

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
export function defaultCompare(refs: Pick<RepoRefsResponse, "branches" | "default_branch"> | null): { base: string; head: string } | null {
  if (!refs) return null;
  const main = refs.default_branch ?? refs.branches.find((b) => b.default)?.name ?? refs.branches[0]?.name ?? null;
  if (!main) return null;
  const others = refs.branches.filter((b) => b.name !== main);
  if (!others.length) return null;
  const newest = [...others].sort((x, y) => (y.date ?? "").localeCompare(x.date ?? ""))[0];
  return { base: main, head: newest.name };
}

/** Filter branches or tags as the person types (find-as-you-type, like GitHub's picker). */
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

/** Commits grouped by their day ("Commits on Dec 6, 2026"), newest first, in local time. */
export function byDay<T extends { date: string | null }>(items: T[]): { day: string; items: T[] }[] {
  const out: { day: string; items: T[] }[] = [];
  for (const c of items) {
    const d = c.date ? new Date(c.date) : null;
    const day = d && !Number.isNaN(d.getTime())
      ? d.toLocaleDateString("en-US", { month: "short", day: "numeric", year: "numeric" }) : "Undated";
    const last = out[out.length - 1];
    if (last && last.day === day) last.items.push(c); else out.push({ day, items: [c] });
  }
  return out;
}

/** "2h", "3d", "5w", "4mo", "2y": a commit's age, short, for blame and lists. */
export function ageWords(iso: string | null | undefined, now = Date.now()): string {
  const t = iso ? Date.parse(iso) : NaN;
  if (Number.isNaN(t)) return "";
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
};

/** A local change set row (/v1/projects/{p}/local-changes) or a GitHub PR's change page view. */
export function prFromRow(raw: unknown, href: string): RepoPr | null {
  const r = (raw && typeof raw === "object" ? raw : {}) as Record<string, unknown>;
  const n = Number(r.number);
  if (!Number.isFinite(n) || n <= 0) return null;
  const s = (v: unknown) => (typeof v === "string" && v ? v : null);
  return { number: n, title: s(r.title) ?? `#${n}`, state: s(r.state) ?? "open", href,
           branch: s(r.branch), base_branch: s(r.base_branch), head_sha: s(r.head_sha) };
}

/** The open PR that covers this compare: same head branch (or head sha) and the same base. */
export function prForCompare(prs: RepoPr[], b: string, h: string, headSha?: string | null): RepoPr | null {
  return prs.find((p) => p.state === "open" && (p.branch === h || (!!headSha && p.head_sha === headSha))
                         && (!p.base_branch || p.base_branch === b)) ?? null;
}

export function prCounts(prs: RepoPr[]): { open: number; merged: number; closed: number } {
  return {
    open: prs.filter((p) => p.state === "open").length,
    merged: prs.filter((p) => p.state === "merged").length,
    closed: prs.filter((p) => p.state !== "open" && p.state !== "merged").length,
  };
}

/** One commit as a compare: base = its first parent (a root commit has none). */
export async function parentOf(projectId: string, repo: string | null, sha: string): Promise<string | null> {
  const h = await repoApi.commits(projectId, repo, sha, "", 0, 1);
  return h.items[0]?.parents?.[0] ?? null;
}
