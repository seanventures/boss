/**
 * The Agents-at-work panels' first reads, as plain GETs through the console's /v1 proxy (review of
 * #506). They were server actions (POSTs with `Next-Action`), which lib/px-cache.ts must treat as
 * writes — so every mount of Focused agents or the Process manager ended every kept answer in the
 * console. Same routes, same answers, same words when they fail; shared while in flight.
 */
import { pxGet } from "./px-cache";

export type AutopilotRead = { ok: boolean; status?: number; data?: Record<string, unknown>; error?: string };

async function read(path: string, unavailable: (status: number, detail: string) => string,
                    unreachable: string): Promise<AutopilotRead> {
  try {
    const r = await pxGet(path);
    const body = (r.parsed && r.body && typeof r.body === "object" ? r.body : {}) as Record<string, unknown>;
    if (!r.ok) {
      const detail = typeof body.detail === "string" ? body.detail : "";
      return { ok: false, status: r.status, error: unavailable(r.status, detail) };
    }
    return { ok: true, status: r.status, data: body };
  } catch {
    return { ok: false, error: unreachable };
  }
}

export function readFocusedAgents(projectId: string): Promise<AutopilotRead> {
  return read(`/v1/focused-agents?project_id=${encodeURIComponent(projectId)}`,
              (status) => `Focused agents unavailable (HTTP ${status}).`,
              "Focused agents unavailable.");
}

export function readProcessManager(projectId: string): Promise<AutopilotRead> {
  if (!projectId.trim()) return Promise.resolve({ ok: false, error: "project_id is required." });
  return read(`/v1/process-manager?project_id=${encodeURIComponent(projectId)}`,
              (status, detail) => detail || (status === 503 ? "Process manager runtime is unavailable."
                : `Process manager unavailable (HTTP ${status}).`),
              "Process manager runtime is unavailable.");
}
