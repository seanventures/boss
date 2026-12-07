/**
 * WORKFLOWS BOSS DESIGNED, WAITING FOR A PERSON (T9, BOSSAPP-1572): the review screen's door to
 * /v1/workflow-designs, through the console's /v1 proxy (app/v1/[...path], which carries the
 * signed-in person — never an `actor` in the body; the API refuses one).
 *
 * Reads are plain fetches (the read gate in lib/identity/read-gates.ts judges them); the two
 * answers go through apiWrite, so a double press sends once. A refusal keeps the API's own
 * words: a 409 says why in a sentence, a 422 also carries `problems`, each pinned to a step,
 * which the screen shows beside that step (an edit that drops a gate the draft had).
 */
import type {
  WorkflowDesignAnswer, WorkflowDesignDetail, WorkflowDesignListResponse,
} from "@boss/api-client";

import { apiWrite } from "./api-write";
import { detailText } from "./api-error";

export type DesignProblem = { step_id: string | null; field: string | null; message: string };

export type DesignRefusal = { ok: false; status: number; error: string; problems: DesignProblem[] };
export type DesignResult<T> = { ok: true; data: T } | DesignRefusal;

const BASE = "/v1/workflow-designs";

type Obj = Record<string, unknown>;
const asObj = (v: unknown): Obj => (v && typeof v === "object" && !Array.isArray(v) ? v as Obj : {});

/** One problem as the screen shows it: the API's short `message`, else its `detail`. */
function problemOf(raw: unknown): DesignProblem {
  const p = asObj(raw);
  const words = typeof p.message === "string" && p.message.trim() ? p.message
    : typeof p.detail === "string" ? p.detail : String(raw ?? "");
  return {
    step_id: p.step_id == null || p.step_id === "" ? null : String(p.step_id),
    field: p.field == null || p.field === "" ? null : String(p.field),
    message: words,
  };
}

/** A failed response as words and problems, never a bare status when the API said why. */
function designRefusal(status: number, body: unknown): DesignRefusal {
  const b = asObj(body);
  const d = asObj(b.detail);
  const raw = Array.isArray(b.problems) ? b.problems : Array.isArray(d.problems) ? d.problems : [];
  const problems = (raw as unknown[]).map(problemOf);
  const words = (typeof b.detail === "string" && b.detail.trim()) ? b.detail
    : typeof d.message === "string" ? d.message
    : typeof b.error === "string" ? b.error
    : detailText(b.detail) || problems[0]?.message || `The API refused (${status}).`;
  return { ok: false, status, error: words, problems };
}

async function bodyOf(r: Response): Promise<unknown> {
  const raw = await r.text();
  try { return JSON.parse(raw); } catch { return { detail: raw }; }
}

async function read<T>(url: string): Promise<DesignResult<T>> {
  try {
    const r = await fetch(url, { cache: "no-store" });
    const body = await bodyOf(r);
    return r.ok ? { ok: true, data: body as T } : designRefusal(r.status, body);
  } catch (e) {
    return { ok: false, status: 0, error: String((e as Error)?.message ?? e), problems: [] };
  }
}

async function write<T>(url: string, payload: Obj, label: string, scope: string): Promise<DesignResult<T>> {
  try {
    const r = await apiWrite(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }, { press: { scope, label } });
    const body = await bodyOf(r);
    return r.ok ? { ok: true, data: body as T } : designRefusal(r.status, body);
  } catch (e) {
    return { ok: false, status: 0, error: String((e as Error)?.message ?? e), problems: [] };
  }
}

export function listDesigns(projectId: string, status?: string) {
  const q = new URLSearchParams({ project_id: projectId });
  if (status) q.set("status", status);
  return read<WorkflowDesignListResponse>(`${BASE}?${q}`);
}

export function getDesign(projectId: string, draftId: string) {
  return read<WorkflowDesignDetail>(
    `${BASE}/${encodeURIComponent(draftId)}?project_id=${encodeURIComponent(projectId)}`);
}

export function approveDesign(projectId: string, draftId: string, options: {
  spec?: Obj | null; startRun?: boolean; note?: string;
} = {}) {
  return write<WorkflowDesignAnswer>(`${BASE}/${encodeURIComponent(draftId)}/approve`, {
    project_id: projectId,
    ...(options.spec ? { spec: options.spec } : {}),
    ...(options.startRun ? { start_run: true } : {}),
    ...(options.note?.trim() ? { note: options.note.trim() } : {}),
  }, "Approve to library", `design:${draftId}`);
}

export function rejectDesign(projectId: string, draftId: string, reason: string) {
  return write<WorkflowDesignAnswer>(`${BASE}/${encodeURIComponent(draftId)}/reject`, {
    project_id: projectId, reason: reason.trim(),
  }, "Reject", `design:${draftId}`);
}

/** Money in micro-dollars as "$0.42". */
export function usd(micros: number | null | undefined): string {
  return `$${((Number(micros) || 0) / 1_000_000).toFixed(2)}`;
}
