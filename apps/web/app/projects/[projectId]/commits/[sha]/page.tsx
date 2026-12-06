import { loadIdentity } from "../../../../../lib/identity/server";
import { ProjectCommitView } from "./project-commit-view";
import { CommitRedirect } from "./commit-redirect";

export const dynamic = "force-dynamic";
export const metadata = { title: "Commit · BOSS" };

/** ONE COMMIT OF THE PROJECT'S DEFAULT BRANCH (BOSSAPP-954): its own changes in the tree and the
 *  diff; a merge shows what it brought in and links the change or PR it merged. ?repo= picks a
 *  repository other than the project's primary. G4 (BOSSAPP-1575): with the new project page on,
 *  this address opens the project's Repo tab on the commit against its parent (CommitRedirect). */
export default async function ProjectCommitPage({ params, searchParams }: {
  params: Promise<{ projectId: string; sha: string }>;
  searchParams: Promise<Record<string, string | string[] | undefined>>;
}) {
  const { projectId, sha } = await params;
  const q = await searchParams;
  const repo = Array.isArray(q.repo) ? q.repo[0] : q.repo;
  const pid = decodeURIComponent(projectId);
  const boot = await loadIdentity(pid);
  return (
    <CommitRedirect projectId={pid} sha={decodeURIComponent(sha)} repo={repo ?? null}>
      <ProjectCommitView projectId={pid} sha={decodeURIComponent(sha)} repo={repo ?? null} me={boot.me} org={boot.org} project={boot.project} />
    </CommitRedirect>
  );
}
