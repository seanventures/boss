"use client";

/**
 * THE REPO TAB (BOSSAPP-1575 shell, placeholder until T14 lands the repo browser here).
 *
 * T12 owns the project page and draws this tab; T14 owns this file and replaces it with Code,
 * Commits, Branches, Compare and Pull requests. Until then it keeps what "Repo & knowledge"
 * showed of the repository, so nothing is lost when that tab became Knowledge only:
 *   - Repositories: Add repo, the access strip, Re-check (tab-knowledge Repos);
 *   - History: the default branch's commits, each opening its files and diff (RepoHistory);
 *   - `commit=<sha>` (G4: the old /projects/<id>/commits/<sha> page redirects here): that
 *     commit against its parent, in place, with "← History" back to the list.
 *
 * The contract T14 keeps: `export function RepoTab({ ctx }: { ctx: PxCtx })`, and a link with
 * `tab=repo&commit=<sha>` (plus `repo=` for a non-primary repository) opens that commit as
 * Compare with base = its parent.
 */
import React, { useEffect, useState } from "react";
import { useSearchParams } from "next/navigation";

import { Repos, useKnowledge } from "../tab-knowledge";
import { RepoHistory } from "../repo-history";
import { ProjectCommitBody } from "../[projectId]/commits/[sha]/project-commit-view";
import { projectHref } from "../../../lib/project-experience";
import type { PxCtx } from "../project-page";

/** `commit` and `repo` from the page's address, followed on Back/Forward. */
function readCommit(search: string): { commit: string; repo: string | null } {
  const q = new URLSearchParams(search);
  return { commit: q.get("commit")?.trim() ?? "", repo: q.get("repo")?.trim() || null };
}
function useCommitParam(): { commit: string; repo: string | null } {
  // The server's search params first (hydration draws the same view), then the window.
  const sp = useSearchParams();
  const [v, setV] = useState(() => readCommit(sp ? sp.toString() : typeof window === "undefined" ? "" : window.location.search));
  useEffect(() => {
    const on = () => setV(readCommit(window.location.search));
    on();
    window.addEventListener("popstate", on);
    return () => window.removeEventListener("popstate", on);
  }, []);
  return v;
}

export function RepoTab({ ctx }: { ctx: PxCtx }) {
  const { commit, repo } = useCommitParam();
  const read = useKnowledge(ctx.projectId);
  if (commit) {
    return (
      <div className="px-stack" data-testid="px-repo" data-view="commit">
        <ProjectCommitBody projectId={ctx.projectId} sha={commit} repo={repo} back={projectHref(ctx.projectId, { tab: "repo" })} />
      </div>
    );
  }
  const repos = read.data?.repos.length ? read.data.repos
    : ctx.overview.project.repos.map((r) => ({ ...r, binding_id: "", checked: { ...r.access }, last_push: "", via: "", deploys_to: "" }));
  return (
    <div className="px-stack" data-testid="px-repo" data-view="list">
      <Repos ctx={ctx} repos={repos} onChecked={read.refresh} />
      <RepoHistory projectId={ctx.projectId} />
    </div>
  );
}
