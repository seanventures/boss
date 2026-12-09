/**
 * THE CONSOLE'S POLLED AND MOUNT-TIME READS, AS GETS (review of #506).
 *
 * These were server actions — POSTs with `Next-Action` — which lib/px-cache.ts must count as
 * writes: the Task Shepherd's overview every 20 s, a deployment's status every 4 s, a build's
 * activity, a conversation's messages each emptied every kept answer in the console. They read the
 * same routes through the console's /v1 proxy now (the session cookie, the API's own permission
 * check, the identity read gate), shared while in flight (pxGet), and answer in each action's own
 * shape and words, so every caller (and callAction's step-up, forbidden and consent handling) is
 * unchanged. A read whose API route writes as it answers (a "writing GET": it seeds or opens) is
 * called through its POST twin, as before; px-cache knows that twin by its path.
 *
 * tests/no-load-goes-through-a-server-action.test.ts keeps every load (an effect, a poll) here.
 */
import type { LlmCallRow, QaBenchmarkReport } from "@boss/api-client";

import { describeActionError } from "./action-result";
import { apiWrite } from "./api-write";
import { consentFromBody } from "./identity/consent";
import { identityRefusal, identitySentence, type IdentityRefusalInfo } from "./identity/guarded-action";
import { describeMetatronCaptainUnavailable, isCaptainUnavailableStatus } from "./metatron-captain";
import { pxGet } from "./px-cache";
import { loadPath, WRITING_GET_TWIN_HEADER } from "./writing-get";

/** The console's own project (the server actions' PROJECT_ID). */
const PROJECT_ID = process.env.NEXT_PUBLIC_BOSS_PROJECT_ID ?? "boss-dogfood";
const enc = encodeURIComponent;

type Answer = { ok: boolean; status: number; body: unknown };
type Refusals = { identity?: IdentityRefusalInfo; consent?: Record<string, unknown> };

async function getAnswer(path: string): Promise<Answer> {
  const r = await pxGet(path);
  return { ok: r.ok, status: r.status, body: r.parsed ? r.body : null };
}

/** What a refusal says in callAction's terms: step-up / forbidden (`data.identity`), consent. */
function refusals(a: Answer): Refusals | null {
  const identity = identityRefusal(a.status, a.body);
  if (identity) return { identity };
  const consent = a.status === 409 ? consentFromBody(a.body) : null;
  return consent ? { consent: consent as unknown as Record<string, unknown> } : null;
}
function refused(r: Refusals): { ok: false; error: string; data: Record<string, unknown> } {
  return r.identity
    ? { ok: false, error: identitySentence(r.identity), data: { identity: r.identity } }
    : { ok: false, error: "Needs your consent", data: { consent: r.consent } };
}
function detailOf(body: unknown): string {
  const d = (body && typeof body === "object" ? (body as { detail?: unknown }).detail : undefined);
  if (typeof d === "string") return d;
  if (Array.isArray(d)) {
    return d.map((i) => (i && typeof i === "object" && "msg" in i ? String((i as { msg: unknown }).msg) : String(i))).join("; ");
  }
  return "";
}
const thrown = (e: unknown) => (e instanceof Error ? e.message : String(e));

// ── app/actions.ts `get` shape: the body, or `{error}` ────────────────────────────────────────

/* eslint-disable @typescript-eslint/no-explicit-any */
async function plainGet(path: string, failed: (status: number) => string): Promise<any> {
  try {
    const a = await getAnswer(path);
    if (!a.ok) {
      const r = refusals(a);
      return r ? refused(r) : { error: failed(a.status) };
    }
    return a.body;
  } catch (e) {
    return { error: thrown(e) };
  }
}

/** getShepherdOverviewAction, as a GET. */
export function readShepherdOverview(projectId?: string): Promise<any> {
  return plainGet(`/v1/shepherd/overview?project_id=${enc(projectId || PROJECT_ID)}&limit=200`,
                  (s) => `overview ${s}`);
}
/** getDeploymentAction, as a GET (polled every 4 s while a deployment runs). */
export function readDeployment(runId: string): Promise<any> {
  return plainGet(`/v1/delivery/deployments/${enc(runId)}`, (s) => `${s}`);
}
/** getDeliveryDefaultsAction, as a GET. */
export function readDeliveryDefaults(): Promise<any> {
  return plainGet("/v1/delivery/defaults", (s) => `${s}`);
}
/** listRefsAction, as a GET. */
export function readRefs(owner: string, repo: string): Promise<any> {
  return plainGet(`/v1/delivery/repos/${enc(owner)}/${enc(repo)}/refs?project_id=${enc(PROJECT_ID)}`,
                  (s) => `${s}`);
}
/* eslint-enable @typescript-eslint/no-explicit-any */

// ── ActionResult shape (getJsonReturn): `{ok, data}` / `{ok: false, error}` ──────────────────

export type ReadResult = { ok: boolean; status?: number; data?: Record<string, unknown>; error?: string;
                           unavailable?: boolean };

async function resultGet(path: string, failed: (status: number, detail: string) => string,
                         fail: (error: string, status?: number) => ReadResult = (error, status) => ({ ok: false, status, error })
                         ): Promise<ReadResult> {
  try {
    const a = await getAnswer(path);
    if (!a.ok) {
      const r = refusals(a);
      return r ? refused(r) : fail(failed(a.status, detailOf(a.body)), a.status);
    }
    return { ok: true, status: a.status, data: (a.body ?? {}) as Record<string, unknown> };
  } catch (e) {
    return fail(describeActionError(e));
  }
}

/** loadConversationMessagesAction, as a GET. */
export function readConversationMessages(threadId: string, projectId: string, actor: string): Promise<ReadResult> {
  return resultGet(`/v1/agent/threads/${enc(threadId)}/transcript?project_id=${enc(projectId)}&actor=${enc(actor)}`,
                   (status, detail) => detail || `HTTP ${status}`);
}

const processFailed = (status: number, detail: string) => detail || `Agent process request failed (HTTP ${status}).`;
/** loadAgentProcessRunsAction, as a GET. */
export function readAgentProcessRuns(projectId: string): Promise<ReadResult> {
  return resultGet(`/v1/agent-processes/runs?project_id=${enc(projectId)}`, processFailed);
}
/** loadAgentProcessRunAction, as a GET. */
export function readAgentProcessRun(projectId: string, runId: string): Promise<ReadResult> {
  const id = runId.trim();
  if (!projectId.trim() || !id) return Promise.resolve({ ok: false, error: "run id is required." });
  return resultGet(`/v1/agent-processes/runs/${enc(id)}?project_id=${enc(projectId)}`, processFailed);
}

const captainFail = (status?: number, detail?: string): ReadResult => ({
  ok: false, status, unavailable: isCaptainUnavailableStatus(status) || !status,
  error: describeMetatronCaptainUnavailable(status, detail),
});
/** loadMetatronTheaterAction, as a GET. */
export function readMetatronTheater(projectId: string, actor: string): Promise<ReadResult> {
  return resultGet(`/v1/metatron/theater?project_id=${enc(projectId)}&actor=${enc(actor)}`,
                   (_s, detail) => detail, (error, status) => captainFail(status, error || undefined));
}

// ── writing GETs: their POST twin (it seeds or opens as it answers) ──────────────────────────

/** POST a writing GET's twin; `twin` is already `loadPath(...)`. */
async function twinPost(twin: string): Promise<{ ok: boolean; status: number; body: unknown }> {
  const r = await apiWrite(twin, {
    method: "POST", headers: { "Content-Type": "application/json", [WRITING_GET_TWIN_HEADER]: "1" },
    body: "{}", cache: "no-store",
  });
  let body: unknown = null;
  try { body = await r.json(); } catch { /* not JSON */ }
  return { ok: r.ok, status: r.status, body };
}
/** loadAgentProcessTemplatesAction (a writing GET: it seeds the default templates). */
export async function readAgentProcessTemplates(projectId: string): Promise<ReadResult> {
  try {
    const a = await twinPost(loadPath(`/v1/agent-processes/templates?project_id=${enc(projectId)}`));
    if (!a.ok) { const r = refusals(a); return r ? refused(r) : { ok: false, status: a.status, error: processFailed(a.status, detailOf(a.body)) }; }
    return { ok: true, status: a.status, data: (a.body ?? {}) as Record<string, unknown> };
  } catch (e) {
    return { ok: false, error: describeActionError(e) };
  }
}
/** loadMetatronCaptainSessionAction (a writing GET: it opens the session). */
export async function readMetatronCaptainSession(projectId: string, actor: string): Promise<ReadResult> {
  try {
    const a = await twinPost(loadPath(`/v1/metatron/session?project_id=${enc(projectId)}&actor=${enc(actor)}`));
    if (!a.ok) { const r = refusals(a); return r ? refused(r) : captainFail(a.status, detailOf(a.body)); }
    return { ok: true, status: a.status, data: (a.body ?? {}) as Record<string, unknown> };
  } catch (e) {
    return captainFail(undefined, describeActionError(e));
  }
}

// ── the meeting's evidence, a build's report and activity ─────────────────────────────────────

type Evidence = {
  ok: boolean;
  phase_timeline: Array<{ phase: string; status?: string; artifact_id?: string }>;
  artifact_links: Array<{ kind: string; artifact_id: string }>;
  receipt_id?: string | null; simulated?: boolean; meeting_type?: string; decision_id?: string | null;
};
/** loadMeetingEvidenceAction, as a GET. */
export async function readMeetingEvidence(meetingId: string, projectId: string): Promise<Evidence> {
  const a = await getAnswer(`/v1/meetings/${enc(meetingId)}/evidence?project_id=${enc(projectId)}`);
  if (!a.ok) return { ok: false, phase_timeline: [], artifact_links: [] };
  const d = (a.body ?? {}) as Partial<Evidence>;
  return { ok: true, phase_timeline: d.phase_timeline ?? [], artifact_links: d.artifact_links ?? [],
           receipt_id: d.receipt_id, simulated: d.simulated, meeting_type: d.meeting_type, decision_id: d.decision_id };
}

/** getQaBenchmarkReportAction, as a GET: the report, or null. */
export async function readQaBenchmarkReport(runId: string): Promise<QaBenchmarkReport | null> {
  try {
    const a = await getAnswer(`/v1/qa/benchmark-apps/runs/${enc(runId)}/report`);
    return a.ok ? (a.body as QaBenchmarkReport) : null;
  } catch {
    return null;
  }
}
/** getCodeTaskActivityAction, as a GET: the build's model calls, or none. */
export async function readCodeTaskActivity(runId: string): Promise<LlmCallRow[]> {
  try {
    const a = await getAnswer(`/v1/code-tasks/${enc(runId)}/activity`);
    const calls = a.ok ? (a.body as { calls?: unknown } | null)?.calls : null;
    return Array.isArray(calls) ? (calls as LlmCallRow[]) : [];
  } catch {
    return [];
  }
}

// ── Agents at work's panels ───────────────────────────────────────────────────────────────────

/** loadFocusedAgentsAction, as a GET. */
export function readFocusedAgents(projectId: string): Promise<ReadResult> {
  return resultGet(`/v1/focused-agents?project_id=${enc(projectId)}`,
                   (status) => `Focused agents unavailable (HTTP ${status}).`,
                   (error, status) => ({ ok: false, status, error: status === undefined ? "Focused agents unavailable." : error }));
}
/** loadProcessManagerAction, as a GET. */
export function readProcessManager(projectId: string): Promise<ReadResult> {
  if (!projectId.trim()) return Promise.resolve({ ok: false, error: "project_id is required." });
  return resultGet(`/v1/process-manager?project_id=${enc(projectId)}`,
                   (status, detail) => detail || (status === 503 ? "Process manager runtime is unavailable."
                     : `Process manager unavailable (HTTP ${status}).`),
                   (error, status) => ({ ok: false, status, error: status === undefined ? "Process manager runtime is unavailable." : error }));
}
