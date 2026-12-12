import { BossApiError, type ProjectSummary, type ProjectType } from "@boss/api-client";

import { client, PROJECT_ID, resolveProjectId } from "./client";

export type ProjectFeedItem = {
  id: string;
  name: string;
  slug: string;
  workspaceId: string;
  workspaceName: string;
  orgId: string;
  orgName: string;
  createdAt: string;
  /** `app` builds apps; `knowledge_graph` maps an existing codebase (an older API: `app`). */
  projectType: ProjectType;
};

export type ProjectFeed = {
  activeProjectId: string;
  apiReachable: boolean;
  blockedReason?: string;
  items: ProjectFeedItem[];
};

function mapProject(payload: ProjectSummary): ProjectFeedItem {
  return {
    id: payload.id,
    name: payload.name,
    slug: payload.slug,
    workspaceId: payload.workspace_id,
    workspaceName: payload.workspace_name,
    orgId: payload.org_id,
    orgName: payload.org_name,
    createdAt: payload.created_at,
    projectType: payload.project_type === "knowledge_graph" || payload.project_type === "operations" ? payload.project_type : "app",
  };
}

/** Project types the console never offers as a project to open (bootstrap.INTERNAL_PROJECT_TYPES). */
export const INTERNAL_PROJECT_TYPES: readonly ProjectType[] = ["operations"];
export function isInternalProject(type: ProjectType | string | null | undefined): boolean {
  return (INTERNAL_PROJECT_TYPES as readonly string[]).includes(String(type ?? ""));
}

export function emptyProjectFeed(
  reason?: string,
  activeProjectId = PROJECT_ID,
): ProjectFeed {
  return {
    activeProjectId: resolveProjectId(activeProjectId),
    apiReachable: false,
    blockedReason: reason,
    items: [],
  };
}

export async function fetchProjectFeed(
  activeProjectId = PROJECT_ID,
  /** An internal project (Operations) to keep: its decisions need a person, so Approvals and a
   *  decision link may open it (re-test after #549). Every other internal project stays out. */
  keepInternal: string | null = null,
): Promise<ProjectFeed> {
  try {
    const payload = await client.listProjects();
    return {
      activeProjectId: resolveProjectId(activeProjectId),
      apiReachable: true,
      // The Operations project is internal (Operation Vigil's tasks live there): never a choice,
      // except as the queue its own decisions wait in.
      items: payload.items.map(mapProject).filter((p) => !isInternalProject(p.projectType) || p.id === keepInternal),
    };
  } catch (error) {
    if (error instanceof BossApiError) {
      return emptyProjectFeed(`API returned ${error.status}`, activeProjectId);
    }
    return emptyProjectFeed(
      error instanceof Error ? error.message : "Unknown API error",
      activeProjectId,
    );
  }
}
