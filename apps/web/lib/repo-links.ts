/**
 * REPOSITORY AND PULL-REQUEST LINKS, for a project on GitHub or on THIS machine (BOSSAPP-915).
 *
 * A local project's repository is named `local_<project_id>/<name>` (GitHub owners cannot hold
 * "_"), has no web page anywhere but BOSS, and its "pull requests" are BOSS change sets whose URL
 * is `http://boss-local/local_<project_id>/<name>/pull/<n>` — a name, not a reachable address.
 * Every console link to a repository or a PR goes through here, so a local one opens BOSS's own
 * change-set view (/changes/<project_id>/<n>) and never a dead github.com or boss-local link.
 */

import { repoUrl } from "./github-urls";
import { parseCiHold, type CiHold } from "./ci-hold";
import { consentFromBody, type ConsentRequest } from "./identity/consent";
import { parseSummary, parseThreads, parseWhere, type CommentSummary, type Thread, type Where } from "./local-review-data";
import { githubChangePath, parseGithubPr } from "./change-review";

const LOCAL_OWNER_PREFIX = "local_";
const LOCAL_PR_HOST = "boss-local";

export type LocalChange = { projectId: string; repo: string; number: number };

/** `local_<project>/<name>` (or the bare owner): a repository BOSS keeps on this machine. */
export function isLocalRepo(fullName: string | null | undefined): boolean {
  return String(fullName ?? "").trim().startsWith(LOCAL_OWNER_PREFIX);
}

/** A local change set's URL (`http://boss-local/...`). */
export function isLocalChangeUrl(url: string | null | undefined): boolean {
  return String(url ?? "").includes(`://${LOCAL_PR_HOST}/`);
}

/** The project, repository and number a local change-set URL names; null for any other URL. */
export function parseLocalChange(url: string | null | undefined): LocalChange | null {
  if (!isLocalChangeUrl(url)) return null;
  const m = /:\/\/boss-local\/(local_([^/]+))\/([^/]+)\/pull\/(\d+)/.exec(String(url));
  if (!m) return null;
  return { projectId: m[2], repo: `${m[1]}/${m[3]}`, number: Number(m[4]) };
}

/** BOSS's change-set view of a local change set. */
export function changeViewPath(projectId: string, number: number | string): string {
  return `/changes/${encodeURIComponent(projectId)}/${encodeURIComponent(String(number))}`;
}

/** Where a PR link goes: BOSS's change page — for a local change set, and for a GitHub pull
 *  request too (BOSSAPP-954: /changes/github/<owner>/<repo>/<n> opens its project's page, or
 *  GitHub when the repository is in none of the person's projects). Any other URL is itself. */
export function changeHref(url: string): string;
export function changeHref(url: string | null | undefined): string | null;
export function changeHref(url: string | null | undefined): string | null {
  if (!url) return null;
  const local = parseLocalChange(url);
  if (local) return changeViewPath(local.projectId, local.number);
  const gh = parseGithubPr(url);
  return gh ? githubChangePath(gh, gh.rest) : url;
}

/** A link to one of the PR's sub-pages (`files`, `commits/<sha>`): the change page's tab. */
export function changeSubHref(url: string | null | undefined, suffix: string): string | null {
  if (!url) return null;
  if (isLocalChangeUrl(url)) return changeHref(url);
  const gh = parseGithubPr(url);
  if (gh) return githubChangePath(gh, suffix);
  return `${url.replace(/\/+$/, "")}/${suffix.replace(/^\/+/, "")}`;
}

/** THE ONE PR LINK a view draws from a recorded pull-request URL: where it goes (changeHref:
 *  BOSS's change page for a local change set or a GitHub PR in a project), whether it leaves
 *  the console, and how it is named ("change #27" / "pull request #27"). A raw
 *  `http://boss-local/...` URL is a name, never an href (video 2, 2026-12-01: the step's
 *  "pull request #27" opened http://boss-local/local_northgate-gateway/...). */
export function prLink(url: string, number?: number | string | null): { label: string; href: string; external: boolean } {
  const n = String(number ?? "").trim() || String(parseLocalChange(url)?.number ?? "")
    || (/\/pull\/(\d+)/.exec(url)?.[1] ?? "");
  const href = changeHref(url);
  return {
    label: isLocalChangeUrl(url) ? changeRef(url, n || null, true) : (n ? `pull request #${n}` : "the pull request"),
    href,
    external: Boolean(linkTarget(href).target),
  };
}

/** A link inside BOSS (a change page, a local repository) opens in this tab; the rest in a new one. */
export function linkTarget(url: string | null | undefined): { target?: string; rel?: string } {
  return isLocalChangeUrl(url) || isLocalRepo(url ?? "") || String(url ?? "").startsWith("/") || parseGithubPr(url)
    ? {}
    : { target: "_blank", rel: "noreferrer" };
}

/** Where a repository link goes: its page on GitHub, or the project's Repo & knowledge tab for a
 *  local one (never github.com). Null when there is nothing to open. */
export function repoHref(fullName: string | null | undefined, externalUrl?: string | null,
                         projectId?: string | null): string | null {
  if (isLocalRepo(fullName)) {
    const owner = String(fullName).split("/", 1)[0];
    const pid = projectId || owner.slice(LOCAL_OWNER_PREFIX.length);
    return pid ? `/?project_id=${encodeURIComponent(pid)}&area=project&tab=knowledge` : null;
  }
  if (externalUrl) return externalUrl;
  return fullName ? repoUrl(fullName) : null;
}

/** A file in a repository at a ref: GitHub's blob view, or null for a local repository. */
export function blobHref(fullName: string | null | undefined, path: string, ref = "HEAD"): string | null {
  if (!fullName || isLocalRepo(fullName)) return null;
  return `${repoUrl(fullName)}/blob/${ref}/${path}`;
}

/** "Local repo" or "GitHub", from a repository name or a binding's host. */
export function repoHostLabel(nameOrHost: string | null | undefined): "Local repo" | "GitHub" {
  const v = String(nameOrHost ?? "").trim();
  return v === "local" || isLocalRepo(v) ? "Local repo" : "GitHub";
}

/** "Review change #3 ›" — the words on every link to a LOCAL change set (the build page, Work,
 *  Needs you); null for a GitHub pull request, whose surfaces keep their own words. */
export function reviewChangeWords(url: string | null | undefined): string | null {
  const local = parseLocalChange(url);
  return local ? `Review change #${local.number} ›` : null;
}

/** HOW A CHANGE IS NAMED (BOSSAPP-946): "PR #3" on GitHub, "Change #3" for a local change set
 *  (`lower`: "change #3" mid-sentence, "Merge change #3"). The local-first HelpDesk's page said
 *  "PR #1", "Merge PR #1" and "Pull request" for a project with no GitHub anywhere. */
export function changeRef(url: string | null | undefined, n: number | string | null | undefined, lower = false): string {
  if (isLocalChangeUrl(url)) return n ? `${lower ? "change" : "Change"} #${n}` : (lower ? "the change" : "The change");
  return n ? `PR #${n}` : (lower ? "the pull request" : "The pull request");
}

/** A project whose code is on this machine (its repositories are local ones). */
export function projectIsLocal(repos: ReadonlyArray<{ full_name?: string | null }> | null | undefined): boolean {
  const list = (repos ?? []).filter((r) => r && r.full_name);
  return list.length > 0 && list.every((r) => isLocalRepo(r.full_name));
}

/** A project's change words: GitHub's, or a local project's (no GitHub word anywhere). */
export function changeWords(local: boolean): { short: string; set: string; station: string; ideaTo: string; merge: string } {
  return local
    ? { short: "Change", set: "Change set", station: "Change set", ideaTo: "Idea to change set", merge: "Merge change" }
    : { short: "PR", set: "Pull request", station: "PR", ideaTo: "Idea to PR", merge: "Merge PR" };
}

/** The words on a PR link. */
export function prLinkLabel(url: string | null | undefined): string {
  return isLocalChangeUrl(url) ? "Open change set" : parseGithubPr(url) ? "Review PR" : "Open PR on GitHub";
}

// ── the change-set view's data (GET /v1/projects/{project_id}/local-changes/{number}) ──────────

export type ChangeSetFile = { path: string; status: string; additions: number; deletions: number };
export type ChangeSetNote = { id: string | number; kind: string; event: string; body: string; author: string;
                              comments: { path?: string; line?: number; body: string }[] };
export type ChangeSetTestEvidence = {
  artifact_id: string;
  title: string;
  download_url: string;
  status: string;
  summary: string;
  suites: { command: string; ok: boolean | null; exit_code?: number | null }[];
  counts: {
    suites_run?: number; suites_passed?: number; suites_failed?: number;
    cases_passed?: number; cases_failed?: number; cases_skipped?: number; cases_total?: number;
  };
  environment: Record<string, string>;
  not_run: string[];
  head_sha: string | null;
  check_run_url: string | null;
  host_kind: "local" | "github";
};
export type ChangeSet = {
  number: number; title: string; state: string; repository: string; branch: string; base_branch: string;
  url: string; body: string; github_pr_url: string | null; merged_by: string | null; merged_sha: string | null;
  files: ChangeSetFile[]; diff: string; diff_error: string | null;
  commits: { sha: string; message: string; author?: string; date?: string | null; fixes?: number[] }[];
  review: ChangeSetNote[];
  checks: { where: string; run_status: string | null; tests_passed: string | null; gates?: unknown;
            /** THE one test outcome (engine test_evidence.tests_state; lib/tests-verdict.ts). */
            tests_state?: string | null; tests_why?: string | null;
            /** A failed suite's cause in a few words (engine test_evidence.caused_short). */
            tests_short?: string | null;
            items?: { name: string; status: string | null; conclusion: string | null; app: string | null }[] } | null;
  /** BOSSAPP-1011: structured test evidence + downloadable full per-case results (+ GitHub check run). */
  test_evidence: ChangeSetTestEvidence | null;
  merge: { how: string; decision_id: string; held?: CiHold | null } | null;
  /** The review decision whose approval merges it (pending while it is open). */
  decision: { id: string; status: string; question: string } | null;
  draft: boolean; labels: string[]; pending_push: boolean; run_id: string | null; head_sha: string | null;
  /** The WORKFLOW run that made the change (engine finalize_ctx.workflow_run_id): `run_id` may be a
   *  build (crun_…), and asking /v1/workflow-runs/ for a build answered 404 (validation-review §5.5). */
  workflow_run_id: string | null;
  created_at: string | null; updated_at: string | null; merged_at: string | null;
  /** BOSSAPP-948: where the code lives, and the line-comment threads (lib/local-review.ts). */
  where: Where | null; comments: Thread[]; comment_summary: CommentSummary;
  /** BOSSAPP-954: which source answered (a local change set, or a GitHub PR), its clone line,
   *  and — for GitHub — whether this is the last copy because GitHub did not answer. */
  source: "local" | "github"; base_sha: string | null; author: string | null;
  clone: { url: string; branch: string | null; web_url: string; fetch: string } | null;
  stale: boolean; fetched_at: string | null; queued: number;
  /** A pushed review that could not start (BOSSAPP-1012): the consent sheet's request. */
  review_consent: ConsentRequest | null;
};

export function changeSetPath(projectId: string, number: number | string): string {
  return `/v1/projects/${encodeURIComponent(projectId)}/local-changes/${encodeURIComponent(String(number))}`;
}

const str = (v: unknown, d = ""): string => (typeof v === "string" ? v : typeof v === "number" ? String(v) : d);
const num = (v: unknown): number => (typeof v === "number" && Number.isFinite(v) ? v : Number(v) || 0);
const arr = (v: unknown): Record<string, unknown>[] =>
  Array.isArray(v) ? v.filter((x): x is Record<string, unknown> => !!x && typeof x === "object") : [];

/** The API's answer, made safe to render (missing fields become empty). */
export function parseChangeSet(raw: unknown): ChangeSet {
  const r = (raw && typeof raw === "object" ? raw : {}) as Record<string, unknown>;
  const checks = r.checks && typeof r.checks === "object" ? r.checks as Record<string, unknown> : null;
  const te = r.test_evidence && typeof r.test_evidence === "object" ? r.test_evidence as Record<string, unknown> : null;
  const merge = r.merge && typeof r.merge === "object" ? r.merge as Record<string, unknown> : null;
  const decision = r.decision && typeof r.decision === "object" ? r.decision as Record<string, unknown> : null;
  const parseTestEvidence = (rawTe: Record<string, unknown> | null): ChangeSetTestEvidence | null => {
    if (!rawTe || !str(rawTe.artifact_id)) return null;
    const rawCounts = rawTe.counts && typeof rawTe.counts === "object" ? rawTe.counts as Record<string, unknown> : {};
    const rawEnv = rawTe.environment && typeof rawTe.environment === "object" ? rawTe.environment as Record<string, unknown> : {};
    const env: Record<string, string> = {};
    for (const [k, v] of Object.entries(rawEnv)) {
      if (v != null && str(v)) env[k] = str(v);
    }
    const hostKind: "local" | "github" = rawTe.host_kind === "github" ? "github" : "local";
    return {
      artifact_id: str(rawTe.artifact_id),
      title: str(rawTe.title, "Test evidence"),
      download_url: str(rawTe.download_url, `/v1/artifacts/${encodeURIComponent(str(rawTe.artifact_id))}/download`),
      status: str(rawTe.status, "unknown"),
      summary: str(rawTe.summary),
      suites: arr(rawTe.suites).map((s) => ({
        command: str(s.command),
        ok: typeof s.ok === "boolean" ? s.ok : null,
        ...(typeof s.exit_code === "number" ? { exit_code: s.exit_code } : {}),
      })),
      counts: {
        suites_run: num(rawCounts.suites_run),
        suites_passed: num(rawCounts.suites_passed),
        suites_failed: num(rawCounts.suites_failed),
        cases_passed: num(rawCounts.cases_passed),
        cases_failed: num(rawCounts.cases_failed),
        cases_skipped: num(rawCounts.cases_skipped),
        cases_total: num(rawCounts.cases_total),
      },
      environment: env,
      not_run: Array.isArray(rawTe.not_run) ? rawTe.not_run.map((x) => str(x)).filter(Boolean) : [],
      head_sha: str(rawTe.head_sha) || null,
      check_run_url: hostKind === "github" ? (str(rawTe.check_run_url) || null) : null,
      host_kind: hostKind,
    };
  };
  return {
    number: num(r.number), title: str(r.title), state: str(r.state, "open"), repository: str(r.repository),
    branch: str(r.branch), base_branch: str(r.base_branch, "main"), url: str(r.url), body: str(r.body),
    github_pr_url: str(r.github_pr_url) || null, merged_by: str(r.merged_by) || null, merged_sha: str(r.merged_sha) || null,
    files: arr(r.files).map((f) => ({ path: str(f.path ?? f.filename), status: str(f.status, "modified"),
                                       additions: num(f.additions), deletions: num(f.deletions) })),
    diff: str(r.diff), diff_error: str(r.diff_error) || null,
    commits: arr(r.commits).map((c) => ({ sha: str(c.sha), message: str(c.message), author: str(c.author),
                                          date: str(c.date) || null, fixes: Array.isArray(c.fixes) ? c.fixes.map(num) : [] })),
    review: arr(r.review).map((n) => ({
      id: str(n.id), kind: str(n.kind), event: str(n.event), body: str(n.body), author: str(n.author),
      comments: arr(n.comments).map((c) => ({ path: str(c.path) || undefined, line: c.line == null ? undefined : num(c.line), body: str(c.body) })),
    })),
    checks: checks ? { where: str(checks.where, "BOSS's sandbox"), run_status: str(checks.run_status) || null,
                       tests_passed: checks.tests_passed == null ? null : str(checks.tests_passed),
                       tests_state: str(checks.tests_state) || null,
                       tests_why: str(checks.tests_why ?? checks.tests_note) || null,
                       tests_short: str(checks.tests_short) || null,
                       ...(checks.gates !== undefined ? { gates: checks.gates } : {}),
                       ...(Array.isArray(checks.items) ? { items: arr(checks.items).map((i) => ({ name: str(i.name),
                         status: str(i.status) || null, conclusion: str(i.conclusion) || null, app: str(i.app) || null })) } : {}) } : null,
    test_evidence: parseTestEvidence(te),
    merge: merge && str(merge.decision_id) ? { how: str(merge.how), decision_id: str(merge.decision_id), held: parseCiHold(merge.held) } : null,
    decision: decision && str(decision.id) ? { id: str(decision.id), status: str(decision.status, "pending"), question: str(decision.question) } : null,
    draft: r.draft === true, labels: Array.isArray(r.labels) ? r.labels.map((l) => str(l)).filter(Boolean) : [],
    pending_push: r.pending_push === true, run_id: str(r.run_id) || null, head_sha: str(r.head_sha) || null,
    workflow_run_id: [str(r.workflow_run_id), str(r.run_id)].find((id) => id.startsWith("wfr_")) || null,
    created_at: str(r.created_at) || null, updated_at: str(r.updated_at) || null, merged_at: str(r.merged_at) || null,
    where: parseWhere(r.where), comments: parseThreads(r.comments), comment_summary: parseSummary(r.comment_summary),
    source: r.source === "github" ? "github" : "local", base_sha: str(r.base_sha) || null, author: str(r.author) || null,
    clone: r.clone && typeof r.clone === "object" ? (() => { const c = r.clone as Record<string, unknown>;
      return { url: str(c.url), branch: str(c.branch) || null, web_url: str(c.web_url), fetch: str(c.fetch) }; })() : null,
    stale: r.stale === true, fetched_at: str(r.fetched_at) || null, queued: num(r.queued),
    review_consent: consentFromBody(r.review_consent),
  };
}

/** "on GitHub" / "in BOSS" — for sentences like "review it on GitHub". */
export function prWhere(url: string | null | undefined): string {
  return isLocalChangeUrl(url) ? "in BOSS" : "on GitHub";
}
