/**
 * The typed client. Every view talks to `RegApi`, never to fetch: `httpRegApi` is the real one,
 * `mockRegApi` (./mock) the seeded stand-in for demos and tests.
 */
import type { ControlDetail, Filters, Inbox, Me, Gap, Outcome, Refusal, Register, Report, Attestation } from "./types";

export const API_BASE = "/v1/packs/reg-change";

export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  constructor(r: Refusal) {
    super(r.reason);
    this.status = r.status;
    this.code = r.code;
  }
}

export interface RegApi {
  me(): Promise<Me>;
  register(filters: Filters): Promise<Register>;
  control(id: string): Promise<ControlDetail>;
  assignOwner(controlId: string, ownerId: string): Promise<{ control_id: string; owner_id: string }>;
  inbox(): Promise<Inbox>;
  submit(attestationId: string, statement: string, evidenceLinks: string[], outcome?: Outcome): Promise<Attestation>;
  /** Close an exception with the fix's evidence (a checker or the lead who did not raise it). */
  closeException(attestationId: string, note: string, evidenceLinks: string[]): Promise<Attestation>;
  review(attestationId: string, approve: boolean, note: string): Promise<Attestation>;
  gaps(): Promise<{ items: Gap[] }>;
  report(filters: Filters): Promise<Report>;
  /** A download URL for the export (the browser follows it; the API audits it). */
  exportUrl(kind: "json" | "pdf" | "csv", filters: Filters): string;
}

export function query(filters: Filters, extra: Record<string, string> = {}): string {
  const q = new URLSearchParams();
  for (const [k, v] of Object.entries({ ...filters, ...extra })) if (v) q.set(k, String(v));
  const s = q.toString();
  return s ? `?${s}` : "";
}

async function call<T>(method: string, path: string, body?: unknown): Promise<T> {
  const res = await fetch(API_BASE + path, {
    method,
    credentials: "same-origin",
    headers: body === undefined ? undefined : { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!res.ok) {
    let detail: { code?: string; reason?: string } = {};
    try { detail = ((await res.json()) as { detail?: typeof detail }).detail ?? {}; } catch { /* not JSON */ }
    throw new ApiError({ status: res.status, code: detail.code ?? "error", reason: detail.reason ?? `Request failed (${res.status})` });
  }
  return (await res.json()) as T;
}

export function exportPath(kind: "json" | "pdf" | "csv", f: Filters): string {
  return API_BASE + (kind === "json" ? "/report" + query(f, { download: "1" }) : `/report.${kind}` + query(f));
}

export const httpRegApi: RegApi = {
  me: () => call("GET", "/me"),
  register: (f) => call("GET", "/obligations" + query(f)),
  control: (id) => call("GET", `/controls/${encodeURIComponent(id)}`),
  assignOwner: (cid, owner) => call("PUT", `/controls/${encodeURIComponent(cid)}/owner`, { owner_id: owner }),
  inbox: () => call("GET", "/attestations/inbox"),
  submit: (id, statement, links, outcome = "effective") => call("POST", `/attestations/${encodeURIComponent(id)}/submit`, { statement, evidence_links: links, outcome }),
  closeException: (id, note, links) => call("POST", `/attestations/${encodeURIComponent(id)}/close`, { note, evidence_links: links }),
  review: (id, approve, note) => call("POST", `/attestations/${encodeURIComponent(id)}/review`, { approve, note }),
  gaps: () => call("GET", "/gaps"),
  report: (f) => call("GET", "/report" + query(f)),
  exportUrl: (kind, f) => exportPath(kind, f),
};
