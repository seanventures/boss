/**
 * The pack API's shapes (app/api/reg_attest/routes.py), one to one with the Python dataclasses in
 * reg_attest/interface.py and attestation.py. Dates are ISO strings.
 */
export type ObligationStatus = "active" | "new" | "changed" | "retired";
export type RowStatus = "gap" | "exception" | "overdue" | "unowned" | "pending" | "attested";
export type AttestationStatus = "open" | "pending_review" | "returned" | "exception" | "attested";
export type Outcome = "effective" | "exception";

export type Obligation = {
  id: string; regulation: string; version: string; citation: string; title: string;
  text: string; status: ObligationStatus; effective_from: string | null;
};
export type Control = {
  id: string; name: string; description: string; owner_role: string;
  cadence: string | null; high_risk: boolean;
};
export type Implementation = { control_id: string; kind: "system" | "code" | "process"; ref: string; description: string };
export type Evidence = {
  id: string; control_id: string; kind: string; uri: string; title: string;
  captured_at: string | null; source: string | null; obligation_ids: string[];
};
export type Gap = {
  id: string; obligation_id: string; kind: "missing_control" | "impacted_control"; summary: string;
  control_id: string | null; status: "open" | "remediating" | "closed";
  remediation_build: string | null; evidence_ids: string[]; obligation?: Obligation | null;
};
export type Escalation = { level: number; at: string; recipients: string[] };
export type Attestation = {
  id: string; control_id: string; period: string; period_start: string; period_end: string;
  due: string; owner_id: string; maker_checker: boolean; status: AttestationStatus;
  statement: string; evidence_links: string[]; signer_id: string | null; signed_at: string | null;
  payload_sha256: string | null; checker_id: string | null; reviewed_at: string | null;
  review_note: string; escalation_level: number; escalations: Escalation[]; opened_at: string | null;
  outcome: Outcome; exception_raised_by: string | null; exception_closed_by: string | null;
  exception_closed_at: string | null; closure_note: string; closure_evidence: string[];
};
export type HistoryEntry = {
  id: string; period: string; status: AttestationStatus; signer_id: string | null;
  checker_id: string | null; signed_at: string | null; payload_sha256: string | null;
  outcome: Outcome; exception_closed_by: string | null;
};
export type ReportControl = {
  control: Control; owner_id: string | null; mapping: { status: string; rationale: string };
  implementations: Implementation[]; evidence: Evidence[]; attestation: Attestation | null;
  attestation_history: HistoryEntry[]; status: RowStatus;
};
export type ReportRow = { obligation: Obligation; status: RowStatus; controls: ReportControl[]; gaps: Gap[] };
export type Summary = { obligations: number; controls: number; by_status: Record<RowStatus, number> };
export type Filters = { regulation?: string; version?: string; status?: RowStatus };
export type Register = { rows: ReportRow[]; summary: Summary; regulations: { regulation: string; version: string }[] };
export type Completeness = {
  obligations_in_scope: number; obligations_listed: number; retired_excluded: number;
  unmapped_obligations: string[]; open_gaps: string[]; controls_without_owner: string[];
  controls_without_evidence: string[]; controls_with_open_exception: string[];
  controls_without_current_attestation: string[]; complete: boolean;
};
export type Report = {
  format: "boss-regchange-report/1"; as_of: string;
  filters: { regulation: string | null; version: string | null; status: RowStatus | null }; summary: Summary;
  completeness: Completeness; rows: ReportRow[]; content_sha256: string;
};
export type AuditEvent = {
  seq: number; ts: string; action: string; actor_id: string; object_type: string; object_id: string;
  details: Record<string, unknown>; prev_hash: string; hash: string;
};
export type ControlDetail = {
  control: Control; owner_id: string | null; status: RowStatus; current: Attestation | null;
  cadence: string; maker_checker: boolean;
  obligations: { obligation: Obligation; status: string; rationale: string }[];
  implementations: Implementation[]; evidence: Evidence[]; history: Attestation[]; gaps: Gap[];
  audit: AuditEvent[];
};
export type InboxItem = {
  why: "attest" | "review" | "escalated" | "close_exception"; attestation: Attestation; control: Control | null;
  evidence_options: Evidence[];
};
export type Inbox = { items: InboxItem[]; min_evidence: number };
export type Me = { id: string; roles: string[]; display_name: string; can_assign: boolean; can_review: boolean };
export type Refusal = { status: number; code: string; reason: string };
