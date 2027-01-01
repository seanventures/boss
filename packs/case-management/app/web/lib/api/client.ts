/**
 * The typed client for the case-core API. Every screen talks to `CaseApi`, never to fetch:
 * `httpCaseApi` is the real one, `mockCaseApi` (./mock) the seeded stand-in for demos and tests.
 *
 * Paths follow SPEC §4 and §10 (`/v1/packs/case-mgmt/...`); the web server proxies them to the
 * pack API on its loopback port (next.config.mjs).
 */
import type {
  Alert, AlertAction, AlertFilters, CaseAction, CaseDetail, Dashboard, Decision, Disposition,
  EvidencePack, Me, Narrative, Page, ProposeDecision, QaReviewInput, QaSample, Queue, Refusal,
  SarReport, UiConfig, Verdict, VerifyResult,
} from "./types";
import { readAlert, readAlerts, readQueues } from "./wire";

export const API_BASE = "/v1/packs/case-mgmt";

export class ApiError extends Error {
  readonly status: number;
  readonly allowed?: string[];
  constructor(refusal: Refusal) {
    super(refusal.reason);
    this.status = refusal.status;
    this.allowed = refusal.allowed;
  }
}

export type TransitionInput = {
  reason_code?: string;
  note?: string;
  comment?: string;
  assignee_id?: string;
  case_id?: string;
  external_ref?: string;
  filed_at?: string;
};

export interface CaseApi {
  me(): Promise<Me>;
  config(): Promise<UiConfig>;
  queues(): Promise<Queue[]>;
  alerts(filters: AlertFilters): Promise<Page<Alert>>;
  transitionAlert(alertId: string, action: AlertAction, input?: TransitionInput): Promise<Alert>;
  getCase(caseId: string): Promise<CaseDetail>;
  transitionCase(caseId: string, action: CaseAction, input?: TransitionInput): Promise<CaseDetail>;
  unmask(caseId: string): Promise<CaseDetail>;
  screen(caseId: string, includeLinked: boolean): Promise<CaseDetail>;
  disposition(hitId: string, disposition: Disposition, reason: string): Promise<CaseDetail>;
  addNote(caseId: string, body: string, visibility: "team" | "mlro_only"): Promise<CaseDetail>;
  draftNarrative(caseId: string): Promise<Narrative>;
  saveNarrative(caseId: string, sentences: string[]): Promise<Narrative>;
  acceptNarrative(caseId: string): Promise<Narrative>;
  propose(caseId: string, input: ProposeDecision): Promise<Decision>;
  verdict(decisionId: string, verdict: Verdict, comment: string): Promise<Decision>;
  /** `null` when the viewer may not know a SAR exists: the API answers 404, never 403 (AT-16). */
  sar(caseId: string): Promise<SarReport | null>;
  saveSar(sarId: string, fields: Record<string, string>): Promise<SarReport>;
  evidencePacks(caseId: string): Promise<EvidencePack[]>;
  verifyPack(packId: string): Promise<VerifyResult>;
  dashboard(range: { from: string; to: string; queue_id?: string }): Promise<Dashboard>;
  qaSamples(): Promise<QaSample[]>;
  submitQaReview(sampleId: string, input: QaReviewInput): Promise<QaSample>;
}

type Fetch = typeof fetch;

function query(params: Record<string, string | undefined>): string {
  const q = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) if (v) q.set(k, v);
  const s = q.toString();
  return s ? `?${s}` : "";
}

/** "open" is every state an alert can still be worked in (SPEC §4.1). */
const OPEN_STATES = "new,queued,in_triage,pending_fp_approval";

export function httpCaseApi(opts: {
  baseUrl?: string;
  fetch?: Fetch;
  /** A bearer token for the pack API, when the web server does not attach one itself. */
  token?: () => string | null;
} = {}): CaseApi {
  const base = (opts.baseUrl ?? "") + API_BASE;
  const f: Fetch = opts.fetch ?? ((...a) => fetch(...a));

  function headers(json: boolean): Record<string, string> {
    const h: Record<string, string> = {};
    if (json) h["Content-Type"] = "application/json";
    const t = opts.token?.();
    if (t) h.Authorization = `Bearer ${t}`;
    return h;
  }

  async function call<T>(method: string, path: string, body?: unknown, allow404 = false): Promise<T> {
    let res: Response;
    try {
      res = await f(base + path, {
        method,
        headers: headers(body !== undefined),
        body: body === undefined ? undefined : JSON.stringify(body),
        credentials: "same-origin",
      });
    } catch {
      throw new ApiError({ status: 0, reason: "The case service is not answering. Try again shortly." });
    }
    if (allow404 && res.status === 404) return null as T;
    const text = await res.text();
    let data: unknown = null;
    try { data = text ? JSON.parse(text) : null; } catch { data = null; }
    if (!res.ok) {
      const d = (data ?? {}) as { reason?: string; detail?: string; allowed?: string[] };
      throw new ApiError({
        status: res.status,
        reason: d.reason ?? d.detail ?? `The case service answered ${res.status}.`,
        allowed: d.allowed,
      });
    }
    return data as T;
  }

  return {
    me: () => call("GET", "/me"),
    config: () => call("GET", "/config/ui"),
    queues: async () => readQueues(await call("GET", "/queues")),
    alerts: async (fl) => readAlerts(await call("GET", `/alerts${query({
      ...fl, state: fl.state === "open" ? OPEN_STATES : fl.state })}`)),
    transitionAlert: async (id, action, input) =>
      readAlert(await call("POST", `/alerts/${encodeURIComponent(id)}/transition`, { action, ...input })),
    getCase: (id) => call("GET", `/cases/${encodeURIComponent(id)}`),
    transitionCase: (id, action, input) =>
      call("POST", `/cases/${encodeURIComponent(id)}/transition`, { action, ...input }),
    unmask: (id) => call("POST", `/cases/${encodeURIComponent(id)}/unmask`, {}),
    screen: (id, includeLinked) =>
      call("POST", `/cases/${encodeURIComponent(id)}/screening`, { include_linked: includeLinked }),
    disposition: (hitId, disposition, reason) =>
      call("POST", `/screening/hits/${encodeURIComponent(hitId)}/disposition`, { disposition, reason }),
    addNote: (id, body, visibility) =>
      call("POST", `/cases/${encodeURIComponent(id)}/notes`, { body, visibility }),
    draftNarrative: (id) => call("POST", `/cases/${encodeURIComponent(id)}/narrative/draft`, {}),
    saveNarrative: (id, sentences) =>
      call("PUT", `/cases/${encodeURIComponent(id)}/narrative`, { sentences }),
    acceptNarrative: (id) => call("POST", `/cases/${encodeURIComponent(id)}/narrative/accept`, {}),
    propose: (id, input) => call("POST", `/cases/${encodeURIComponent(id)}/decisions`, input),
    verdict: (decisionId, verdict, comment) =>
      call("POST", `/decisions/${encodeURIComponent(decisionId)}/verdict`, { verdict, comment }),
    sar: (id) => call("GET", `/cases/${encodeURIComponent(id)}/sar`, undefined, true),
    saveSar: (sarId, fields) => call("PUT", `/sar/${encodeURIComponent(sarId)}`, { fields }),
    evidencePacks: (id) => call("GET", `/cases/${encodeURIComponent(id)}/evidence-packs`),
    verifyPack: (packId) => call("POST", `/evidence-packs/${encodeURIComponent(packId)}/verify`, {}),
    dashboard: (r) => call("GET", `/dashboard${query(r)}`),
    qaSamples: () => call("GET", "/qa/samples"),
    submitQaReview: (sampleId, input) =>
      call("POST", `/qa/samples/${encodeURIComponent(sampleId)}/reviews`, input),
  };
}
