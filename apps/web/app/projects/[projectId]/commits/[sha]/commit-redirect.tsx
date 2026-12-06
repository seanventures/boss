"use client";

/**
 * G4 (BOSSAPP-1575): the old commit page's address keeps working. With the new project page on
 * (BOSS_PROJECT_PAGE_V2, asked of the project's runs read with `limit=0`), it opens the
 * project's Repo tab on that commit compared with its parent (`tab=repo&commit=<sha>`); with it
 * off, or when BOSS cannot say, the commit page shows as it always did.
 */
import React, { useEffect, useState } from "react";

import { projectHref } from "../../../../../lib/project-experience";

export function repoCommitHref(projectId: string, sha: string, repo: string | null): string {
  return `/${projectHref(projectId, { tab: "repo", commit: sha, ...(repo ? { repo } : {}) })}`.replace(/^\/\//, "/");
}

export function CommitRedirect({ projectId, sha, repo, children, onGo = (href) => window.location.replace(href) }: {
  projectId: string; sha: string; repo: string | null; children: React.ReactNode;
  /** Where the redirect goes (the browser's location; a test's spy). */
  onGo?: (href: string) => void;
}) {
  const [stay, setStay] = useState(false);
  useEffect(() => {
    let alive = true;
    fetch(`/v1/projects/${encodeURIComponent(projectId)}/runs?limit=0`, { cache: "no-store", headers: { Accept: "application/json" } })
      .then((r) => (r.ok ? r.json() : null))
      .then((body: { enabled?: boolean } | null) => {
        if (!alive) return;
        if (body && body.enabled !== false) onGo(repoCommitHref(projectId, sha, repo));
        else setStay(true);
      })
      .catch(() => { if (alive) setStay(true); });
    return () => { alive = false; };
  }, [projectId, sha, repo]); // eslint-disable-line react-hooks/exhaustive-deps
  if (stay) return <>{children}</>;
  return <main className="cs" role="status" aria-label="Opening the commit in the project's Repo tab" data-testid="project-commit-redirect"><div className="cs-loading"><i /><i /></div></main>;
}
