/** The Repo tab's fixtures (BOSSAPP-1577): a two-repo project whose primary has three branches,
 *  a tag, four files, paged commits, a blame, a compare and one local change on the newest branch. */
import type { PxCtx } from "../../app/projects/project-page";
import type { Call } from "./multirepo-fixtures";

export const P = "p1";
export const SHA = (c: string) => c.repeat(40).slice(0, 40);
export const MAIN = { name: "main", sha: SHA("a"), date: "2026-12-01T10:00:00Z", message: "Reject a broken tenant config", default: true };
export const FEAT = { name: "feat/rate-limit-429", sha: SHA("f"), date: "2026-12-05T10:00:00Z", message: "Return 429", default: false };
export const OLD = { name: "fix/old", sha: SHA("e"), date: "2026-11-01T10:00:00Z", message: "old", default: false };
const repository = { id: "rb_1", full_name: "local_p1/gateway", host: "local", role: "primary", default_branch: "main" };
const second = { id: "rb_2", full_name: "acme/web", host: "github", role: "web", default_branch: "main" };

export function refs(multi = false) {
  return { repository, stale: false, default_branch: "main", branches: [MAIN, FEAT, OLD],
           tags: [{ name: "v0.3.0", sha: SHA("c"), date: "2026-11-12T10:00:00Z", message: "v0.3.0" }],
           repositories: multi ? [repository, second] : [repository] };
}
const blob = (path: string) => ({ name: path.split("/").pop(), path, type: "blob", size: 120, mode: "100644", oid: SHA("9") });
const tree = { repository, stale: false, ref: "main", sha: SHA("a"), path: "", truncated: false,
               items: ["README.md", "internal/ratelimit/bucket.go", "internal/ratelimit/bucket_test.go", "go.mod"].map(blob) };
const commit = (c: string, msg: string, date: string, parents = [SHA("0")]) =>
  ({ sha: SHA(c), short: c.repeat(7), parents, author: c === "b" ? "builder" : "Param G", date, message: msg });
const DIFF = [
  "diff --git a/internal/ratelimit/bucket.go b/internal/ratelimit/bucket.go",
  "--- a/internal/ratelimit/bucket.go", "+++ b/internal/ratelimit/bucket.go",
  "@@ -1,2 +1,3 @@", " package ratelimit", "-var burst = 5", "+var burst = 10", "+var limit = 10", "",
].join("\n");

export function answer(c: Call, opts: { off?: boolean; prOpen?: boolean; scoped?: boolean } = {}) {
  const q = new URLSearchParams(c.search);
  const base = `/v1/projects/${P}/repo`;
  if (opts.off && c.path.startsWith(base)) return { status: 404, body: { error: "repo_browse_off", message: "Repository browsing is turned off on this install." } };
  if (c.path === `${base}/refs`) return { body: refs(true) };
  if (c.path === `${base}/tree`) return { body: { ...tree, ref: q.get("ref") ?? "main" } };
  if (c.path === `${base}/file`) return { body: { repository, stale: false, ref: q.get("ref") ?? "main", sha: SHA("a"), path: q.get("path"), mode: "100644",
                                                  blob_sha: SHA("9"), language: q.get("path")!.endsWith(".go") ? "go" : "markdown", size: 1900, binary: false,
                                                  too_large: false, lines: 2,
                                                  text: q.get("path")!.endsWith("bucket.go") ? "// Token bucket per tenant and route.\n// The 11th request gets 429.\npackage ratelimit\n" : "line one\nline two\n" } };
  if (c.path === `${base}/commits`) {
    const skip = Number(q.get("skip") ?? 0);
    if (q.get("limit") === "1") return { body: { repository, stale: false, ref: q.get("ref") ?? "main", sha: SHA("a"), path: q.get("path") ?? "",
                                                 items: [commit("b", "Return 429 on the 11th request", "2026-12-06T08:00:00Z", [SHA("5")])], skip: 0, has_more: true, next_skip: 1 } };
    return { body: { repository, stale: false, ref: "main", sha: SHA("a"), path: q.get("path") ?? "", skip,
                     items: skip ? [commit("e", "Initial gateway", "2026-11-13T10:00:00Z")]
                       : q.get("path") === "cmd" ? [commit("c", "Merge pull request #12 from acme/cli", "2026-12-01T08:00:00Z")]
                       : [commit("b", "Return 429 on the 11th request", "2026-12-06T08:00:00Z"), commit("d", "Token bucket per tenant", "2026-11-14T10:00:00Z")],
                     has_more: !skip, next_skip: skip ? null : 30 } };
  }
  if (c.path === `${base}/blame`) {
    return { body: { repository, stale: false, ref: "main", sha: SHA("a"), path: q.get("path"), language: "go",
                     lines: [{ line: 1, sha: SHA("b"), orig_line: 1, author: "builder", date: "2026-12-06T08:00:00Z", content: "package ratelimit" },
                             { line: 2, sha: SHA("b"), orig_line: 2, author: "builder", date: "2026-12-06T08:00:00Z", content: "var burst = 10" },
                             { line: 3, sha: SHA("d"), orig_line: 3, author: "Param G", date: "2026-11-14T10:00:00Z", content: "func Allow() bool" }],
                     commits: { [SHA("b")]: { author: "builder", date: "2026-12-06T08:00:00Z", message: "Return 429", boundary: false },
                                [SHA("d")]: { author: "Param G", date: "2026-11-14T10:00:00Z", message: "Token bucket", boundary: false } },
                     ranges: [{ sha: SHA("b"), start: 1, end: 2 }, { sha: SHA("d"), start: 3, end: 3 }] } };
  }
  if (c.path === `${base}/compare`) {
    return { body: { repository, stale: false, base: q.get("base"), head: q.get("head"), base_sha: SHA("a"), head_sha: SHA("f"), merge_base: SHA("a"),
                     ahead: 3, behind: 0, commits: [commit("b", "Return 429 on the 11th request", "2026-12-06T08:00:00Z")], commits_truncated: false,
                     files: [{ path: "internal/ratelimit/bucket.go", status: "modified", previous_path: null, binary: false, additions: 2, deletions: 1 }],
                     files_truncated: false, diff: DIFF, diff_truncated: false } };
  }
  if (c.path === `${base}/about`) {
    return { body: { repository: repository.full_name,
                     clone: { url: "http://console.test/git/p1.git", web_url: null, branch: "main", command: "git clone http://console.test/git/p1.git --branch main" },
                     scope: opts.scoped ? { scoped: true, roots: ["internal", "cmd"], label: "internal/, cmd/" } : { scoped: false, roots: [], label: null } } };
  }
  if (c.path === `${base}/links`) {
    const shas = q.getAll("sha");
    const branches = q.getAll("branch");
    const change = { source: "local", number: 3, state: "open", title: "Rate limit per route", href: `/changes/${P}/3`, pr_url: null };
    const run = { id: "crun_7a1e", title: "Rate limit per route", status: "running", href: `/?project_id=${P}&area=project&drawer=build:crun_7a1e` };
    return { body: { repository: repository.full_name,
                     commits: Object.fromEntries(shas.filter((s) => s === SHA("b")).map((s) => [s, { change, run }])),
                     branches: Object.fromEntries(branches.filter((b) => b === FEAT.name).map((b) => [b, { change, run }])) } };
  }
  if (c.path === `${base}/search`) {
    return { body: { repository, stale: false, ref: q.get("ref") ?? "main", sha: SHA("a"), path: "", truncated: false, stopped: null,
                     matches: [{ file: "internal/ratelimit/bucket.go", line: 2, text: "var burst = 10" },
                               { file: "internal/ratelimit/bucket.go", line: 9, text: "burst--" },
                               { file: "README.md", line: 4, text: "burst of 10" }] } };
  }
  if (c.path === `/v1/projects/${P}/local-changes`) {
    return { body: { items: [{ number: 3, title: "Rate limit per route", state: opts.prOpen === false ? "merged" : "open", branch: FEAT.name,
                               base_branch: "main", head_sha: SHA("f") }] } };
  }
  return undefined;
}

export function ctx(): PxCtx {
  return { projectId: P, actor: "me", orgId: null, overview: { project: { repos: [] } } as unknown as PxCtx["overview"], demo: false,
           work: { items: [] }, workState: "ready", refreshWork: () => undefined, onboarding: null, tab: () => undefined,
           open: () => undefined, ask: () => undefined, newWork: () => undefined };
}

